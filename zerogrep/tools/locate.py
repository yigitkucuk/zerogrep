"""Sweep-then-focus: `locate`, the fast path of ZeroGrep v0.2.

    1. Skeleton sweep  SubQ Snap 1.3 reads the outline of EVERY file and scores it for the task.
    1b. Lexical side   free and local: BM25 over file bodies, files the task names outright (paths,
                       traceback frames, dotted modules) and files that define a symbol it names. These
                       only NOMINATE candidates - what a task quotes from inside a function body never
                       shows in an outline.
    2. Lenses          the top LOCATE_TOP_K skeleton files plus the nominated ones are re-judged on their
                       full text with three differently worded questions; `select_files` keeps the
                       confident ones and the leaders.
    3. Focused read    (deep) one low-effort SubQ Savant 1.4 call over a ~60K-token focus pack - the
                       top-ranked files in full, the next-ranked as outlines, the complete directory tree -
                       runs concurrently with step 2 and its files are added. Prefill time grows with
                       context size, so this read starts answering in a few seconds where the whole-repo
                       prefix needs ~17 s.

Everything is rebuilt from the working tree on every call, so the answer always reflects the latest edits
and nothing has to be warmed. The whole-repository prefix (delta tail, prefix cache) remains the path for
history and whole-codebase questions; `ZeroGrepEngine` exposes both.
"""

from __future__ import annotations

import itertools
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from zerogrep.clients.snap import ChoiceAnswer, choice, noul
from zerogrep.index.lexical import LexicalIndex, defining_files, mentioned_files
from zerogrep.index.skeleton import FileOutline, build_skeleton, numbered
from zerogrep.packer.canonical import PackConfig, render_file, render_tree, scan_tree
from zerogrep.packer.secrets import to_lines
from zerogrep.tools.sweep import LOCATE_ASK, LOCATE_FALSE, LOCATE_TRUE, FileRank, SnapSweeper, SweepUsage

FOCUS_BUDGET_TOKENS = 60_000
FOCUS_MIN_FILES = 6
FOCUS_MAX_FILES = 16
FOCUS_OUTLINE_TAIL = 30

# --- locate: every constant below was set on the dev split only (see benchmarks/pillar4_fresh_repo.py) ---
LOCATE_TOP_K = 16  # files from the skeleton sweep that are re-judged on their full text
JUDGE_SHARD_TOKENS = 120_000  # full-text state budget per Snap call
JUDGE_FILE_TOKENS = 40_000  # a longer file is shown head-first up to this size
KEEP_SCORE = 0.20  # a file any lens scores this high is kept
LEAD_FILES = 4  # the top-ranked files are kept at a much lower bar: Snap ranks well but under-scores
LEAD_SCORE = 0.02
# hybrid candidates: how many files each local, free signal may add to the skeleton sweep's top LOCATE_TOP_K
HYBRID_MENTIONS = 4  # files the task names outright (path, traceback frame, dotted module)
HYBRID_SYMBOLS = 4  # files that define a function or class the task names
HYBRID_LEXICAL = 6  # BM25 over file bodies
READ_DEADLINE_S = 40.0  # a focused read that has not started answering by then is cut off ...
READ_ATTEMPTS = 2  # ... and re-rolled once; if that is cut off too, the Snap answer stands alone
LENSES: dict[str, tuple[str, str, str]] = {
    "must": (LOCATE_ASK, LOCATE_TRUE, LOCATE_FALSE),
    "impl": ("Is behaviour that the change request in state.task alters implemented in this file?",
             "Yes - code in this file implements behaviour the change alters", "No - the behaviour lives elsewhere"),
    "diff": ("Would the pull request that implements the change request in state.task include edits to this file?",
             "Yes - the pull request edits this file", "No - the pull request leaves this file untouched"),
}
LOCATE_INSTRUCTIONS = """Name the files that must be modified to carry out the task below. A change usually spans several files: the module that implements it and every module that has to change with it (callers, re-exports, settings, tests and docs where relevant). List every such file, most important first, each with a one-line reason. Never invent paths."""
FILES_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["files"],
    "properties": {"files": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["file", "why"],
        "properties": {"file": {"type": "string", "description": "Repository-relative path."},
                       "why": {"type": "string"}}}}}}
TREE_MAX_CHARS = 60_000
_CHARS_PER_TOKEN = 3.3

FOCUS_SYSTEM_PROMPT = """You are ZeroGrep Focus, a read-only analysis co-processor for a coding agent.

# Context layout
The user message holds one <focus_pack> followed by exactly one <query>.
1. <directory_tree> lists EVERY file in the repository (sibling repositories keep their name prefix).
2. <ranked_files> holds the FULL current text of the files a whole-repository relevance sweep ranked highest for this query, most relevant first. Every line is prefixed by its 1-based line number and "| ". The prefix is NOT part of the file.
3. <outlines> holds signatures only (no bodies) for the next-ranked files.
Files that appear only in the tree or as outlines exist, but their bodies are not shown here.

# Grounding & abstention
- Never fabricate file paths, symbols, commit hashes or line numbers. Use paths exactly as shown.
- In citations, `quote` must be one or more lines copied verbatim from a file shown in full, WITHOUT the "N| " prefix; `start_line`/`end_line` are the 1-based line numbers of the quoted lines.
- You may name a file shown only as an outline or in the tree when it must be involved; give it no quote.
- If the repository lacks sufficient evidence to answer, set `abstain: true` and explain precisely what is missing instead of guessing.
- Respond only with JSON that matches the requested schema.

# Pace
The relevance ranking is already computed and the top files are shown in full. Decide directly from what is shown; keep deliberation short."""


def _est_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN) + 1


@dataclass
class FocusPack:
    text: str
    full_files: list[str]
    outline_files: list[str]
    tokens_est: int
    rank: FileRank
    files_total: int
    scan_s: float = 0.0
    sweep_s: float = 0.0

    def info(self) -> dict[str, Any]:
        return {"files_total": self.files_total, "files_in_full": len(self.full_files),
                "files_as_outline": len(self.outline_files), "focus_tokens_est": self.tokens_est,
                "scan_s": round(self.scan_s, 3), "sweep_s": round(self.sweep_s, 3),
                "sweep": self.rank.usage.to_dict()}


@dataclass
class RepoView:
    """One scan of the working tree: file texts + skeleton. Cheap enough to rebuild per call."""

    files: dict[str, str]
    outlines: dict[str, FileOutline]
    scan_s: float = 0.0
    _lexical: LexicalIndex | None = field(default=None, repr=False)

    @classmethod
    def scan(cls, config: PackConfig) -> RepoView:
        t0 = time.perf_counter()
        files, _ = scan_tree(config)
        return cls(files, build_skeleton(files), time.perf_counter() - t0)

    @property
    def lexical(self) -> LexicalIndex:
        if self._lexical is None:
            self._lexical = LexicalIndex.build(self.files)
        return self._lexical


@dataclass
class FocusBuilder:
    config: PackConfig
    sweeper: SnapSweeper
    budget_tokens: int = FOCUS_BUDGET_TOKENS
    min_files: int = FOCUS_MIN_FILES
    max_files: int = FOCUS_MAX_FILES
    outline_tail: int = FOCUS_OUTLINE_TAIL
    _view: RepoView | None = field(default=None, repr=False)

    def view(self, refresh: bool = True) -> RepoView:
        if self._view is None or refresh:
            self._view = RepoView.scan(self.config)
        return self._view

    def select(self, view: RepoView, ranked: list[tuple[str, float]]) -> tuple[list[str], list[str]]:
        """Top-ranked files in full until the token budget is spent; the next ones as outlines."""
        full: list[str] = []
        used = 0
        rest: list[str] = []
        for path, _ in ranked:
            cost = _est_tokens(view.files[path]) + 5 * view.outlines[path].lines
            if len(full) < self.max_files and (used + cost <= self.budget_tokens or len(full) < 1):
                full.append(path)
                used += cost
            else:
                rest.append(path)
            if len(full) >= self.max_files and len(rest) >= self.outline_tail:
                break
        if len(full) < self.min_files:  # a few oversized files ate the budget: still show min_files
            for path in list(rest):
                if len(full) >= self.min_files:
                    break
                full.append(path)
                rest.remove(path)
        return full, rest[: self.outline_tail]

    def build(self, task: str, *, ask: str = LOCATE_ASK, true: str = LOCATE_TRUE, false: str = LOCATE_FALSE,
              tag: str = "sweep:files", refresh: bool = True, seed_files: list[str] | None = None,
              rank: FileRank | None = None) -> FocusPack:
        view = self.view(refresh)
        t0 = time.perf_counter()
        if rank is not None:
            pass  # the caller already swept the skeleton
        elif self.sweeper is not None and view.outlines:
            rank = self.sweeper.rank_files(task, view.outlines, ask=ask, true=true, false=false, tag=tag)
        else:
            rank = FileRank({}, SweepUsage())
        sweep_s = time.perf_counter() - t0
        scores = dict(rank.scores)
        for p in seed_files or []:  # caller-supplied files (e.g. the ones a diff touches) always lead
            if p in view.files:
                scores[p] = max(scores.get(p, 0.0), 1.0)
        ranked = sorted(((p, s) for p, s in scores.items() if p in view.files), key=lambda kv: (-kv[1], kv[0]))
        full, tail = self.select(view, ranked)
        score = dict(ranked)
        tree = render_tree(sorted(view.files))
        if len(tree) > TREE_MAX_CHARS:
            tree = tree[:TREE_MAX_CHARS].rsplit("\n", 1)[0] + "\n… (tree truncated)\n</directory_tree>\n"
        parts = [f'<focus_pack repo="{self.config.repo_name or ""}" files_total="{len(view.files)}">\n', tree,
                 "<ranked_files>\n"]
        for i, p in enumerate(full, 1):
            body = render_file(p, "focus", view.files[p])
            parts.append(body.replace('tier="focus"', f'rank="{i}" score="{score.get(p, 0.0):.2f}"', 1))
        parts.append("</ranked_files>\n<outlines>\n")
        for j, p in enumerate(tail, len(full) + 1):
            parts.append(f'<outline path="{p}" rank="{j}" score="{score.get(p, 0.0):.2f}" '
                         f'lines="{view.outlines[p].lines}">\n{view.outlines[p].outline}\n</outline>\n')
        parts.append("</outlines>\n</focus_pack>")
        text = "".join(parts)
        return FocusPack(text=text, full_files=full, outline_files=tail, tokens_est=_est_tokens(text), rank=rank,
                         files_total=len(view.files), scan_s=view.scan_s, sweep_s=sweep_s)

    @staticmethod
    def messages(pack: FocusPack, query_block: str) -> list[dict[str, str]]:
        return [{"role": "system", "content": FOCUS_SYSTEM_PROMPT},
                {"role": "user", "content": pack.text + "\n\n" + query_block}]


@dataclass
class LocatedFile:
    path: str
    score: float  # best lens score from the full-text judgment (0 when only the Savant read named it)
    skeleton_score: float
    lenses: dict[str, float]
    source: str  # "snap" | "savant" | "snap+savant"
    why: str = ""
    nominated_by: tuple[str, ...] = ()  # "skeleton" | "mention" | "symbol" | "lexical"
    symbols: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = {"file": self.path, "score": round(self.score, 4), "skeleton_score": round(self.skeleton_score, 4),
             "lenses": {k: round(v, 4) for k, v in self.lenses.items()}, "source": self.source, "why": self.why,
             "nominated_by": list(self.nominated_by)}
        if self.symbols:
            d["symbols"] = self.symbols
        return d


_TOK_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CAMEL_SPLIT = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")
_SYM_STOP = frozenset({"the", "and", "for", "with", "from", "into", "that", "this", "when", "does", "should",
                       "must", "not", "are", "was", "have", "has", "can", "will", "use", "using", "fix", "add",
                       "update", "change", "file", "files", "code", "self", "none", "true", "false", "return"})


def _sym_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for raw in _TOK_WORD.findall(text):
        low = raw.lower()
        if len(low) >= 3 and low not in _SYM_STOP:
            terms.add(low)
        for part in raw.split("_"):
            for sub in _CAMEL_SPLIT.findall(part):
                s = sub.lower()
                if len(s) >= 3 and s not in _SYM_STOP:
                    terms.add(s)
    return terms


def _signature_at(lines: list[str], start: int, end: int) -> str:
    """Compact one-line signature starting at 1-based `start`."""
    if not (1 <= start <= len(lines)):
        return ""
    parts: list[str] = []
    for idx in range(start - 1, min(len(lines), end, start + 3)):
        chunk = lines[idx].strip()
        if not chunk:
            break
        parts.append(chunk)
        if chunk.endswith((":", "{")) or (")" in chunk and idx > start - 1):
            break
    sig = re.sub(r"\s+", " ", " ".join(parts)).strip()
    return sig if len(sig) <= 120 else sig[:117] + "..."


def _rrf_fuse(lists: list[list[str]], *, k: int = 10, weights: list[float] | None = None) -> list[str]:
    ws = weights or [1.0] * len(lists)
    scores: dict[str, float] = {}
    for w, lst in zip(ws, lists, strict=True):
        for i, p in enumerate(lst, 1):
            scores[p] = scores.get(p, 0.0) + w / (k + i)
    return sorted(scores, key=lambda p: (-scores[p], p))


CHOICE_RERANK_POOL = 60
CHOICE_RERANK_WEIGHT = 0.5  # 2:1 full-text noul : outline choice (Pareto optimum on 87 dev tasks)
CHOICE_RERANK_OUTLINE_CHARS = 500
CHOICE_RERANK_MAX_STATE_CHARS = 280_000


def _choice_rerank(
    snap: Any,
    task: str,
    pool: list[str],
    outlines: dict[str, FileOutline],
    *,
    tag: str,
) -> tuple[list[str] | None, SweepUsage]:
    """Listwise, order-invariant Snap 1.3 `choice` reranker over up to `CHOICE_RERANK_POOL` outlines.

    Evaluated on ContextBench dev30 (n=30): adds +1.7s / ~$0.00034 per task (1 Snap call, ~8.6K
    input tokens) and lifts hit@1 90.0% -> 93.3%, MRR@20 0.915 -> 0.942, and recall@16 72.4% -> 76.0%
    when fused with pointwise `noul` rankings via RRF (k=10).
    """
    usage = SweepUsage()
    if len(pool) < 4 or snap is None or not hasattr(snap, "decide"):
        return None, usage
    capped = pool[:CHOICE_RERANK_POOL]
    lines: list[str] = []
    opts: dict[str, str] = {}
    for i, p in enumerate(capped):
        ol = outlines.get(p)
        ot = (ol.outline if ol else "")[:CHOICE_RERANK_OUTLINE_CHARS].replace("\n", " | ")
        lines.append(f"[{i}] {p}: {ot}")
        opts[str(i)] = p
    state = f"{task}\n\nCandidate files ({len(capped)}):\n" + "\n".join(lines)
    if len(state) > CHOICE_RERANK_MAX_STATE_CHARS:
        state = state[:CHOICE_RERANK_MAX_STATE_CHARS]
    t0 = time.perf_counter()
    try:
        resp = snap.decide(
            state,
            {
                "primary": choice(
                    "Which SINGLE candidate file is the primary file that must be edited to solve this task?",
                    opts,
                ),
                "context": choice(
                    "Which candidate file contains the most critical definition, bug root cause, or logic relevant to this task?",
                    opts,
                ),
            },
            tag=tag,
        )
    except Exception:
        return None, usage
    usage.snap_calls = int(getattr(resp, "calls", 1) or 1)
    usage.questions = 2
    usage.input_tokens = int(getattr(resp, "input_tokens", 0) or 0)
    usage.cost_usd = float(getattr(resp, "cost_usd", 0.0) or 0.0)
    usage.latency_s = time.perf_counter() - t0
    ans = getattr(resp, "answers", None) or {}
    prim, ctx = ans.get("primary"), ans.get("context")
    if not (isinstance(prim, ChoiceAnswer) and isinstance(ctx, ChoiceAnswer) and prim.probabilities and ctx.probabilities):
        return None, usage
    ranked = sorted(
        range(len(capped)),
        key=lambda i: -(prim.probabilities.get(str(i), 0.0) + ctx.probabilities.get(str(i), 0.0)),
    )
    return [capped[i] for i in ranked], usage


FULLTEXT_CHOICE_POOL = 16
FULLTEXT_CHOICE_WEIGHT = 0.75  # strict Pareto winner on 87 dev tasks (8/8 metrics >= baseline)
FULLTEXT_CHOICE_MAX_CHARS = 920_000  # ~280K tokens (comfortably inside Snap 1.3's 384K window)
FULLTEXT_CHOICE_FILE_CHARS = 90_000


def _fulltext_choice_rerank(
    snap: Any,
    task: str,
    pool: list[str],
    files: dict[str, str],
    *,
    tag: str,
) -> tuple[list[str] | None, SweepUsage]:
    """Stage 1b listwise Snap 1.3 `choice` reranker over the COMPLETE FULL TEXT of top-16 files.

    Packs up to `FULLTEXT_CHOICE_MAX_CHARS` (~280K tok) of the top candidate files side-by-side into
    ONE `/v1/systemone` call (~$0.0036/task, 0 Savant calls) with 2 order-invariant `choice` questions
    (`primary` and `context`). On 87 strictly held-out dev tasks (30 ContextBench + 57 SWE-bench Lite),
    fusing at weight 0.75 (RRF k=10) wins or ties 8/8 metrics: CB hit@1 90.0->93.3%, R@5 61.4->62.8%,
    MRR 0.925->0.940; SWE hit@1 89.5->91.2%, hit@10 96.5->98.2%, MRR 0.929->0.937.
    """
    usage = SweepUsage()
    if snap is None or not hasattr(snap, "decide"):
        return None, usage
    shown: list[str] = []
    blocks: list[str] = []
    used = 0
    for p in pool[:FULLTEXT_CHOICE_POOL]:
        txt = files.get(p)
        if txt is None:
            continue
        i = len(shown)
        trimmed = txt[:FULLTEXT_CHOICE_FILE_CHARS] + (
            f"\n... [truncated {len(txt) - FULLTEXT_CHOICE_FILE_CHARS} chars]"
            if len(txt) > FULLTEXT_CHOICE_FILE_CHARS
            else ""
        )
        blk = f'[{i}] <file path="{p}">\n{trimmed}\n</file>'
        if used + len(blk) > FULLTEXT_CHOICE_MAX_CHARS and shown:
            rem = FULLTEXT_CHOICE_MAX_CHARS - used - 200
            if rem < 8_000:
                break
            blk = f'[{i}] <file path="{p}">\n{txt[:rem]}\n... [truncated]\n</file>'
        blocks.append(blk)
        shown.append(p)
        used += len(blk)
    if len(shown) < 2:
        return None, usage
    idx_hdr = "\n".join(f"[{i}] {p}" for i, p in enumerate(shown))
    state = f"<issue>\n{task[:16_000]}\n</issue>\n\n<candidates>\n{idx_hdr}\n</candidates>\n\n" + "\n\n".join(blocks)
    opts = {str(i): p for i, p in enumerate(shown)}
    t0 = time.perf_counter()
    try:
        resp = snap.decide(
            state,
            {
                "primary": choice(
                    "Reading the FULL source code above, which SINGLE file is the primary file that must be edited to fix this issue?",
                    opts,
                ),
                "context": choice(
                    "Reading the FULL source code above, which file contains the most critical root-cause definition or logic for this issue?",
                    opts,
                ),
            },
            tag=tag,
        )
    except Exception:
        return None, usage
    usage.snap_calls = int(getattr(resp, "calls", 1) or 1)
    usage.questions = 2
    usage.input_tokens = int(getattr(resp, "input_tokens", 0) or 0)
    usage.cost_usd = float(getattr(resp, "cost_usd", 0.0) or 0.0)
    usage.latency_s = time.perf_counter() - t0
    ans = getattr(resp, "answers", None) or {}
    prim, ctx = ans.get("primary"), ans.get("context")
    if not (isinstance(prim, ChoiceAnswer) and isinstance(ctx, ChoiceAnswer) and prim.probabilities and ctx.probabilities):
        return None, usage
    ranked = sorted(
        range(len(shown)),
        key=lambda i: -(prim.probabilities.get(str(i), 0.0) + ctx.probabilities.get(str(i), 0.0)),
    )
    return [shown[i] for i in ranked], usage


def _top_file_symbols(task: str, path: str, view: RepoView, limit: int = 6) -> list[dict[str, Any]]:
    """Top matched symbol signatures + line spans for one file (zero API cost: reuses parsed Skeleton)."""
    outline = view.outlines.get(path)
    if not outline or not outline.functions:
        return []
    lines = to_lines(view.files.get(path, ""))
    qterms = _sym_terms(task)
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for u in outline.functions:
        sig = _signature_at(lines, u.start, u.end)
        body = "\n".join(lines[max(0, u.start - 1): min(len(lines), u.end, u.start + 35)])
        score = 0
        if qterms:
            score += 3 * len(qterms & _sym_terms(u.qualname))
            score += 2 * len(qterms & _sym_terms(sig))
            score += len(qterms & _sym_terms(body))
        scored.append((score, u.start, {"symbol": u.qualname, "start": u.start, "end": u.end, "signature": sig}))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


@dataclass
class LocateResult:
    task: str
    files: list[LocatedFile]
    candidates: list[tuple[str, float]]  # the re-judged files, best first
    mode: str  # "fast" (Snap only) | "deep" (Snap + focused Savant read)
    files_total: int  # files Snap was asked about
    files_in_tree: int = 0  # files in the repository, when the large-repository gate narrowed the sweep
    timings: dict[str, float] = field(default_factory=dict)
    snap: SweepUsage = field(default_factory=SweepUsage)
    savant: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_s: float = 0.0
    error: str | None = None
    hydrated_markdown: str | None = None

    @property
    def paths(self) -> list[str]:
        return [f.path for f in self.files]

    def to_dict(self) -> dict[str, Any]:
        return {"task": self.task, "mode": self.mode, "files": [f.to_dict() for f in self.files],
                "candidates": [{"file": p, "score": round(s, 4)} for p, s in self.candidates],
                "files_total": self.files_total, "files_in_tree": self.files_in_tree or self.files_total,
                "timings": {k: round(v, 3) for k, v in self.timings.items()},
                "snap": self.snap.to_dict(), "savant": self.savant, "cost_usd": round(self.cost_usd, 6),
                "latency_s": round(self.latency_s, 3), "error": self.error}

    def to_markdown(self) -> str:
        if self.hydrated_markdown:
            return self.hydrated_markdown
        swept = (f"Swept all {self.files_total} files" if self.files_in_tree <= self.files_total else
                 f"Swept the {self.files_total} likeliest of {self.files_in_tree} files (the task's own words chose "
                 f"them; the other {self.files_in_tree - self.files_total} were not read)")
        head = (f"# ZeroGrep locate ({self.mode})\n\n**Task:** {self.task.strip()[:400]}\n\n"
                f"{swept} in {self.latency_s:.1f}s for ${self.cost_usd:.4f} "
                f"({self.snap.questions} Snap questions).\n")
        if self.error and not self.files:
            return head + f"\n**No answer:** {self.error}\n"
        rows = ["\n## Files to change\n"]
        for idx, f in enumerate(self.files):
            rows.append(f"- `{f.path}` - score {f.score:.2f} ({f.source})" + (f": {f.why}" if f.why else ""))
            if idx < 3 and f.symbols:
                for sym in f.symbols:
                    sig = f": `{sym['signature']}`" if sym.get("signature") else ""
                    rows.append(f"  - `{sym['symbol']}` (L{sym['start']}-L{sym['end']}){sig}")
        chosen = set(self.paths)
        rest = [f"`{p}` {s:.2f}" for p, s in self.candidates if p not in chosen][:8]
        if rest:
            rows.append("\n## Next-ranked (not selected)\n" + ", ".join(rest))
        return head + "\n".join(rows) + "\n"


def select_files(scores: dict[str, float], *, keep: float = KEEP_SCORE, lead: int = LEAD_FILES,
                 lead_score: float = LEAD_SCORE) -> list[str]:
    """The cutoff rule: every file scored >= keep, plus the top `lead` files scored >= lead_score; never empty."""
    order = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    return [p for i, (p, v) in enumerate(order) if v >= keep or (i < lead and v >= lead_score) or i == 0]


class Locator:
    """Which files does this task touch?  skeleton sweep -> full-text lenses -> (deep) focused Savant read.

    fast  two Snap passes, no Savant call at all: every file's outline is scored, the top LOCATE_TOP_K plus
          the files the free lexical signals nominate are re-judged on their full text through three lenses,
          and `select_files` cuts the list.
    deep  additionally one low-effort Savant read of a ~60K-token focus pack built from the same ranking,
          run concurrently with the lens pass; the answer is the union of both.
    """

    def __init__(self, config: PackConfig, sweeper: SnapSweeper, savant: Any = None, *, effort: str = "low",
                 top_k: int = LOCATE_TOP_K, focus: FocusBuilder | None = None, hybrid: bool = True) -> None:
        self.config, self.sweeper, self.savant, self.effort, self.top_k = config, sweeper, savant, effort, top_k
        self.focus = focus or FocusBuilder(config, sweeper)
        self.hybrid = hybrid

    # ---------------------------------------------------------------- pass 1b: who gets judged on full text
    def candidates(self, task: str, view: RepoView, rank: FileRank, *, top_k: int | None = None) -> dict[str, tuple[str, ...]]:
        """{path: who nominated it}, skeleton leaders first. The lexical signals are local and free; they
        only add candidates for the full-text judgment, so they can raise recall but never decide."""
        lim = int(top_k) if (top_k is not None and top_k > 0) else self.top_k
        out: dict[str, list[str]] = {p: ["skeleton"] for p, _ in rank.ranked()[:lim] if p in view.files}
        if self.hybrid:
            code = {p for p, o in view.outlines.items() if o.language not in ("prose", "other")} or set(view.files)
            signals = [
                ("mention", [p for p in mentioned_files(task, view.files) if p in view.files], HYBRID_MENTIONS),
                ("symbol", defining_files(task, {p: view.outlines[p].outline for p in code}), HYBRID_SYMBOLS),
                ("lexical", [p for p, _ in view.lexical.rank(task, 4 * HYBRID_LEXICAL) if p in code], HYBRID_LEXICAL),
            ]
            # 1-hop dependency-graph neighbors of the leading seeds (recovers zero-keyword callers/bases)
            try:
                from zerogrep.index.graph import expand_graph_neighbors

                seeds = list(dict.fromkeys([*signals[0][1][:4], *signals[1][1][:4], *list(out)[:4]]))
                if seeds:
                    ol_txt = {p: o.outline for p, o in view.outlines.items()}
                    nbrs = [p for p, _, _ in expand_graph_neighbors(seeds, view.files, ol_txt, task, limit=12, top_seeds=6) if p in code]
                    if nbrs:
                        signals.append(("graph", nbrs, 6))
            except Exception:
                pass
            # Evolutionary co-change neighbors when running inside a git repository
            try:
                if self.config.root and (self.config.root / ".git").exists():
                    from zerogrep.index.git_memory import cochange_neighbors, load_recent_commits

                    commits = load_recent_commits(self.config.root, max_commits=300)
                    if commits:
                        co = [p for p, _, _ in cochange_neighbors(commits, list(out)[:6], code, limit=6, min_co=2)]
                        if co:
                            signals.append(("cochange", co, 4))
            except Exception:
                pass
            for name, paths, cap in signals:
                added = 0
                for p in paths:
                    if p in out:
                        out[p].append(name)  # already a candidate: record the agreement, spend no slot
                    elif added < cap:
                        out[p] = [name]
                        added += 1
        return {p: tuple(v) for p, v in out.items()}

    # ---------------------------------------------------------------- pass 2: lenses over full text
    def judge(self, task: str, view: RepoView, paths: list[str], tag: str = "locate:lenses", *,
              lenses: dict[str, tuple[str, str, str]] | None = None,
              ) -> tuple[dict[str, dict[str, float]], SweepUsage]:
        shards: list[list[str]] = []
        cur: list[str] = []
        cur_tok = 0
        texts: dict[str, str] = {}
        for p in paths:
            text = view.files[p]
            if _est_tokens(text) > JUDGE_FILE_TOKENS:
                lines = to_lines(text)
                keep = max(1, int(len(lines) * JUDGE_FILE_TOKENS / _est_tokens(text)))
                text = "\n".join(lines[:keep]) + f"\n# … {len(lines) - keep} more lines not shown"
            texts[p] = text
            t = _est_tokens(text) + 5 * len(to_lines(text))
            if cur and cur_tok + t > JUDGE_SHARD_TOKENS:
                shards.append(cur)
                cur, cur_tok = [], 0
            cur.append(p)
            cur_tok += t
        if cur:
            shards.append(cur)
        keys: dict[str, tuple[str, str]] = {}  # short question ids (Snap caps keys at 100 plain characters)
        keys_lock = threading.Lock()
        seq = itertools.count()

        def make_job(shard: list[str]) -> tuple[Any, dict[str, dict[str, Any]]]:
            state = {"task": task, "files": [{"id": f"f{i}", "path": p, "source": numbered(texts[p])}
                                             for i, p in enumerate(shard)]}
            qs = {}
            active_lenses = lenses or LENSES
            with keys_lock:
                for i, p in enumerate(shard):
                    for lens, (q, yes, no) in active_lenses.items():
                        key = f"q{next(seq)}"
                        keys[key] = (lens, p)
                        qs[key] = noul(f"Consider state.files[{i}] (id f{i}, path {p}). {q}", yes, no)
            return state, qs

        def split(job: tuple[Any, dict[str, dict[str, Any]]]) -> list[Any] | None:
            shard = [f["path"] for f in job[0]["files"]]
            if len(shard) < 2:
                return None
            mid = len(shard) // 2
            return [make_job(shard[:mid]), make_job(shard[mid:])]

        jobs = [make_job(s) for s in shards]
        raw, usage = self.sweeper._fan_out(jobs, tag, split)
        out: dict[str, dict[str, float]] = {p: {} for p in paths}
        for key, v in raw.items():
            lens, p = keys[key]
            out[p][lens] = v
        return out, usage

    # ---------------------------------------------------------------- deep: focused Savant read
    def read(self, task: str, pack: FocusPack, *, instructions: str = LOCATE_INSTRUCTIONS,
             schema: dict[str, Any] | None = None, tag: str = "locate:read") -> tuple[Any, int]:
        """One focused Savant read. Returns (result or None, number of attempts cut off at the deadline)."""
        q = (f'<query primitive="localize">\n<instructions>\n{instructions}\n</instructions>\n'
             f"<task>\n{task}\n</task>\n</query>")
        # Savant's reasoning volume varies 50x between identical calls: bound it and re-roll
        from zerogrep.clients.savant import SavantDeadlineError

        msgs = FocusBuilder.messages(pack, q)
        if READ_ATTEMPTS >= 2 and hasattr(self.savant, "hedged_complete"):
            try:
                return self.savant.hedged_complete(
                    msgs,
                    schema=("localization", schema or FILES_SCHEMA),
                    reasoning_effort=self.effort,
                    tag=tag,
                    hedge_after_s=READ_DEADLINE_S * 0.65,
                    deadline_s=READ_DEADLINE_S * 1.5,
                ), 0
            except SavantDeadlineError:
                return None, 1
        cut_off = 0
        for _ in range(READ_ATTEMPTS):
            try:
                return self.savant.complete(msgs,
                                            schema=("localization", schema or FILES_SCHEMA),
                                            reasoning_effort=self.effort, tag=tag, deadline_s=READ_DEADLINE_S), cut_off
            except SavantDeadlineError:
                cut_off += 1
        return None, cut_off

    def locate(self, task: str, *, deep: bool = False, instructions: str = LOCATE_INSTRUCTIONS,
               schema: dict[str, Any] | None = None, refresh: bool = True, tag: str = "locate",
               top_k: int | None = None, ask: str = LOCATE_ASK, true: str = LOCATE_TRUE,
               false: str = LOCATE_FALSE, lenses: dict[str, tuple[str, str, str]] | None = None,
               choice_rerank: bool = True, fulltext_rerank: bool = True) -> LocateResult:
        t0 = time.perf_counter()
        view = self.focus.view(refresh)
        deep = deep and self.savant is not None
        res = LocateResult(task=task, files=[], candidates=[], mode="deep" if deep else "fast",
                           files_total=len(view.files), timings={"scan_s": view.scan_s})
        t1 = time.perf_counter()
        rank = self.sweeper.rank_files(task, view.outlines, ask=ask, true=true, false=false, tag=f"{tag}:skeleton")
        res.timings["skeleton_sweep_s"] = time.perf_counter() - t1
        res.snap.add(rank.usage)
        t1 = time.perf_counter()
        nominated = self.candidates(task, view, rank, top_k=top_k)
        res.timings["lexical_s"] = time.perf_counter() - t1
        top = list(nominated)
        if not top:
            res.error = "; ".join(rank.usage.errors[:2]) or "the skeleton sweep returned no files"
            res.latency_s = time.perf_counter() - t0
            return res

        def lens_pass() -> tuple[dict[str, dict[str, float]], SweepUsage, float]:
            t = time.perf_counter()
            lens, usage = self.judge(task, view, top, tag=f"{tag}:lenses", lenses=lenses)
            return lens, usage, time.perf_counter() - t

        def savant_pass() -> tuple[Any, int, float]:
            t = time.perf_counter()
            # Ensure hybrid-nominated mention/symbol files (e.g. traceback paths) lead the focus pack.
            seeds = [p for p, sigs in nominated.items() if "mention" in sigs or "symbol" in sigs][:8]
            pack = self.focus.build(task, refresh=False, rank=rank, seed_files=seeds)
            out, cut = self.read(task, pack, instructions=instructions, schema=schema, tag=f"{tag}:read")
            return out, cut, time.perf_counter() - t

        read_res, cut_off = None, 0
        if deep:
            with ThreadPoolExecutor(max_workers=2) as ex:
                f_lens, f_read = ex.submit(lens_pass), ex.submit(savant_pass)
                lens, usage, res.timings["lens_s"] = f_lens.result()
                try:
                    read_res, cut_off, res.timings["read_s"] = f_read.result()
                    if read_res is None:  # the Snap answer still stands
                        res.error = f"focused read cut off {cut_off}x at {READ_DEADLINE_S:.0f} s; Snap-only answer"
                except Exception as e:
                    res.error = f"focused read failed: {type(e).__name__}: {e}"[:300]
        else:
            lens, usage, res.timings["lens_s"] = lens_pass()
        res.snap.add(usage)
        scores = {p: max(v.values()) for p, v in lens.items() if v}
        if not scores:  # the lens pass failed: fall back to the skeleton scores
            scores = {p: rank.scores.get(p, 0.0) for p in top}

        def order(p: str) -> tuple[float, float, float, str]:
            # best lens first; ties (Snap saturates near 1.0) by the mean lens, then by the skeleton score
            v = lens.get(p) or {}
            return (-scores.get(p, 0.0), -(sum(v.values()) / len(v) if v else 0.0), -rank.scores.get(p, 0.0), p)

        ordered = sorted(scores, key=order)
        if choice_rerank and len(ordered) >= 4:
            # Expand the outline pool up to CHOICE_RERANK_POOL using skeleton leaders so global softmax
            # can promote relevant files that sat just outside the full-text lens cutoff.
            seen_pool = set(ordered)
            skel_extra = [p for p, _ in sorted(rank.scores.items(), key=lambda kv: (-kv[1], kv[0]))
                          if p not in seen_pool and p in view.files]
            pool = (ordered + skel_extra)[:CHOICE_RERANK_POOL]
            c_ranked, c_usage = _choice_rerank(
                getattr(self.sweeper, "snap", None), task, pool, view.outlines, tag=f"{tag}:choice"
            )
            res.snap.add(c_usage)
            if c_usage.latency_s:
                res.timings["choice_rerank_s"] = c_usage.latency_s
            if c_ranked:
                fused_head = _rrf_fuse([pool, c_ranked], k=10, weights=[1.0, CHOICE_RERANK_WEIGHT])
                fused_set = set(fused_head)
                ordered = fused_head + [p for p in ordered if p not in fused_set]
                for p in fused_head:
                    if p not in scores:
                        scores[p] = rank.scores.get(p, 0.0)
        if fulltext_rerank and len(ordered) >= 2:
            ft_ranked, ft_usage = _fulltext_choice_rerank(
                getattr(self.sweeper, "snap", None), task, ordered, view.files, tag=f"{tag}:ft_choice"
            )
            res.snap.add(ft_usage)
            if ft_usage.latency_s:
                res.timings["fulltext_rerank_s"] = ft_usage.latency_s
            if ft_ranked:
                ft_set = set(ft_ranked)
                base_head = [p for p in ordered if p in ft_set]
                fused_ft = _rrf_fuse([base_head, ft_ranked], k=10, weights=[1.0, FULLTEXT_CHOICE_WEIGHT])
                ordered = fused_ft + [p for p in ordered if p not in ft_set]
        res.candidates = [(p, scores[p]) for p in ordered]
        chosen = {p: "snap" for p in select_files(scores)}
        if ordered and ordered[0] not in chosen and ordered[0] in scores:
            chosen[ordered[0]] = "snap"
        why: dict[str, str] = {}
        if read_res is not None:
            for f in (read_res.parsed or {}).get("files") or []:
                path = str(f.get("file", "")).strip().strip("`") if isinstance(f, dict) else ""
                if path in view.files:
                    chosen[path] = "snap+savant" if path in chosen else "savant"
                    why[path] = str(f.get("why", ""))[:300]
            u = read_res.usage
            res.savant = {"prompt_tokens": u.prompt_tokens, "cached_tokens": u.cached_tokens,
                          "reasoning_tokens": u.reasoning_tokens, "completion_tokens": u.completion_tokens,
                          "cost_usd": round(read_res.cost_usd, 6)}
        if deep:  # reads cut off at the deadline: their usage is not reported by the API
            res.savant["cut_off"] = cut_off
        rank_pos = {p: i for i, p in enumerate(ordered)}
        res.files = sorted((LocatedFile(p, scores.get(p, 0.0), rank.scores.get(p, 0.0), lens.get(p, {}), src,
                                        why.get(p, ""), nominated.get(p, ())) for p, src in chosen.items()),
                           key=lambda f: (0 if f.source == "snap+savant" else 1,
                                          rank_pos.get(f.path, len(ordered)),
                                          -(f.score if f.score > 0 else (0.55 if f.source == "savant" else 0.0)),
                                          order(f.path)[1], order(f.path)[2], f.path))
        for f in res.files[:3]:
            f.symbols = _top_file_symbols(task, f.path, view)
        res.cost_usd = res.snap.cost_usd + (read_res.cost_usd if read_res is not None else 0.0)
        res.latency_s = time.perf_counter() - t0
        return res


__all__ = ["FILES_SCHEMA", "FOCUS_SYSTEM_PROMPT", "LENSES", "LOCATE_INSTRUCTIONS", "FocusBuilder", "FocusPack",
           "LocateResult", "LocatedFile", "Locator", "RepoView", "select_files"]
