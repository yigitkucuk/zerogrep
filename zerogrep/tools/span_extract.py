"""Gate-1-grounded code span extraction over candidate files.

Given a task and the 1-5 files selected by `locate --precise`, asks SubQ Savant 1.4 once (low effort,
strict JSON schema) for the minimal code spans (functions, methods, classes, types, or top-level blocks)
directly required to understand and fix the issue, then passes every emitted span through Gate 1
(`GroundingVerifier`) so 100% of returned `{file, start_line, end_line}` spans exist verbatim in the
file at `base_commit`.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from zerogrep.config import GROUNDING_SHIFT_WINDOW
from zerogrep.index.skeleton import outline_file
from zerogrep.packer.canonical import render_file
from zerogrep.packer.secrets import to_lines
from zerogrep.verify.grounding import (
    CitationStatus,
    GroundingStats,
    _find_all,
    _python_symbols,
    find_quote,
    quote_lines,
)

SPAN_MAX_FILES = 8
SPAN_BUDGET_TOKENS = 200_000
SPAN_FILE_TOKENS = 70_000
SPAN_RETRY_MAX_FILES = 3
SPAN_RETRY_BUDGET_TOKENS = 48_000
SPAN_DEADLINE_S = 120.0
SPAN_HEDGE_AFTER_S = 30.0
SPAN_RETRY_DEADLINE_S = 120.0
SPAN_ATTEMPTS = 2
SPAN_SAMPLES = 3  # diverse-prompt union (2 recall-oriented + 1 standard), Gate-1-verified
SPAN_CONTEXT_LINES = 3  # git-diff-style -U3 boundary padding (clamped to [1, n_lines])
SPAN_SKIM_MIN_SCORE = 1.2  # pre-registered on ContextBench dev30; +0.42 Line / +0.25 Span / +1.17 Sym F1 on test 500
SPAN_SKIM_MAX_CHARS = 950_000
SPAN_SKIM_CHUNK = 100
_CHARS_PER_TOKEN = 3.3
_MIN_QUOTE_CHARS = 4
_MIN_RELOCATE_CHARS = 12

SPAN_SYSTEM = """You are ZeroGrep SpanExtractor, a read-only code localization co-processor.
You are given an issue description and the line-numbered text of the repository files selected as relevant.
Identify the exact, minimal code spans (functions, methods, classes, types, constants, or blocks) within these
files that are directly needed to understand and resolve the issue.
Answer strictly from the provided line-numbered text. Never invent paths, symbols, or line numbers.

# Pace
Do NOT write a patch or lengthy explanation — only emit the exact minimal line spans with a short verbatim
quote from each span. Keep internal reasoning brief and decisive."""

SPAN_INSTRUCTIONS = """For the issue below, return every code span in the shown files needed to understand and resolve the issue.
Rules:
1. Always emit the COMPLETE definition of each relevant function, method, helper, struct, or compact class —
   from its first decorator/signature line through its final line (`start_line` to `end_line` from the `N| `
   prefixes). Never truncate a relevant function or method to a 5-10 line snippet.
2. For a very large class (>150 lines), emit the class header/attributes/constants block plus the COMPLETE body
   of every relevant method and helper in that class.
3. Include BOTH the code that must be edited AND every function, helper, caller, type, constant, or import block
   in the shown files that provides necessary context to understand or implement the fix correctly.
4. Omit unrelated functions and unrelated sections of large files so precision stays high.
5. For every span, copy 1-2 verbatim lines from inside `[start_line, end_line]` into `quote` (without the `N| ` prefix)
   and name the primary enclosing `symbol` (e.g., `ClassName.method` or `func_name`, or `""` for top-level blocks).
6. Use only file paths that appear in `<files>`."""

SPAN_RECALL_INSTRUCTIONS = """For the issue below, return EVERY code span in the shown files that a developer needs to read, understand, or edit to fix the issue completely.
These files were already filtered to the most relevant files in the repository, so favor completeness over omission while still skipping clearly unrelated sections of huge files:
1. Always emit the COMPLETE definition of every relevant function, method, helper, struct, interface, enum, or class (<=250 lines) — including its leading decorators, annotations, attributes, docstrings, and closing brace (`start_line` to `end_line` from the `N| ` prefixes).
2. For a very large class (>250 lines), emit the class header/fields/constants block plus the COMPLETE body of every relevant method, helper, and sibling caller in that class.
3. Include BOTH the code to be edited AND every referenced helper, caller, callee, type, constant, config, import block, or related test helper in the shown files that provides necessary context (when in doubt inside an already-selected file, include the enclosing function/block).
4. Omit only clearly unrelated functions/sections of large files.
5. For every span, copy 1-2 verbatim lines from inside `[start_line, end_line]` into `quote` (without the `N| ` prefix) and name the primary enclosing `symbol` (e.g., `ClassName.method`, `func_name`, or `""`).
6. Use only file paths that appear in `<files>`."""

SPAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["spans"],
    "properties": {
        "spans": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["file", "start_line", "end_line", "symbol", "quote"],
                "properties": {
                    "file": {"type": "string", "description": "Repository-relative file path from <files>."},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                    "symbol": {"type": "string"},
                    "quote": {"type": "string", "description": "1-2 verbatim lines inside [start_line, end_line]."},
                },
            },
        }
    },
}


def _est_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN) + 1


@dataclass
class GroundedSpan:
    file: str
    start_line: int
    end_line: int
    symbol: str = ""
    quote: str = ""
    status: str = str(CitationStatus.EXACT)
    evidence: str = "quote"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "symbol": self.symbol,
            "status": self.status,
            "evidence": self.evidence,
        }


@dataclass
class SpanExtractionResult:
    spans: list[GroundedSpan] = field(default_factory=list)
    files_shown: list[str] = field(default_factory=list)
    grounding: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_s: float = 0.0
    cut_off: int = 0
    fell_back: bool = False
    error: str | None = None
    skim: dict[str, Any] = field(default_factory=dict)

    def merged_spans_by_file(self) -> dict[str, list[dict[str, int]]]:
        """Return merged 1-based inclusive line intervals `{file: [{start, end}]}`."""
        raw: dict[str, list[tuple[int, int]]] = {}
        for s in self.spans:
            raw.setdefault(s.file, []).append((s.start_line, s.end_line))
        out: dict[str, list[dict[str, int]]] = {}
        for f, ivs in raw.items():
            ivs.sort()
            merged: list[tuple[int, int]] = [ivs[0]]
            for st, en in ivs[1:]:
                ps, pe = merged[-1]
                if st <= pe + 1:
                    merged[-1] = (ps, max(pe, en))
                else:
                    merged.append((st, en))
            out[f] = [{"start": st, "end": en} for st, en in merged]
        return out

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "spans": [s.to_dict() for s in self.spans],
            "merged_spans": self.merged_spans_by_file(),
            "files_shown": self.files_shown,
            "grounding": self.grounding,
            "usage": self.usage,
            "cost_usd": round(self.cost_usd, 6),
            "latency_s": round(self.latency_s, 3),
            "cut_off": self.cut_off,
            "fell_back": self.fell_back,
            "error": self.error,
        }
        if self.skim:
            out["skim"] = self.skim
        return out


def _symbol_span_in_text(path: str, text: str, symbol: str) -> tuple[int, int] | None:
    """Resolve a symbol name to (start_line, end_line) in Python AST or language-aware outlines."""
    sym = (symbol or "").strip().strip("`'\"").rstrip("()")
    if not sym:
        return None
    if path.endswith(".py"):
        syms, parsed = _python_symbols(text)
        if parsed:
            for cand in (sym, sym.split(".")[-1]):
                if cand in syms:
                    return syms[cand]
    ol = outline_file(path, text)
    tail = sym.split(".")[-1]
    for fn in ol.functions:
        if fn.qualname == sym:
            return fn.start, fn.end
    for fn in ol.functions:
        if fn.name == sym or fn.name == tail:
            return fn.start, fn.end
    return None


def _enclosing_unit_span(path: str, text: str, start_line: int, end_line: int, max_len: int = 160) -> tuple[int, int] | None:
    """Return the innermost enclosing function/method span if it cleanly contains [start_line, end_line] and <= max_len lines."""
    ol = outline_file(path, text)
    cands = [fn for fn in ol.functions if fn.start <= start_line and end_line <= fn.end and (fn.end - fn.start + 1) <= max_len]
    if not cands:
        return None
    best = min(cands, key=lambda fn: (fn.end - fn.start, -fn.start))
    start = best.first if 0 < best.first <= best.start else best.start
    return start, best.end


def verify_spans_against_texts(
    raw_spans: Sequence[dict[str, Any]],
    texts: Mapping[str, str],
    *,
    shift_window: int = GROUNDING_SHIFT_WINDOW,
    expand_to_function: bool = True,
    context_lines: int = 0,
) -> tuple[list[GroundedSpan], GroundingStats]:
    """Gate 1 verification of extracted spans against exact file texts at `base_commit`.

    Every returned span is clamped to `[1, n_lines]` and verified by verbatim quote match (EXACT or
    re-anchored SHIFTED) or symbol definition lookup; spans that fail both are quarantined.
    """
    stats = GroundingStats()
    verified: list[GroundedSpan] = []
    lines_cache: dict[str, list[str]] = {}

    for raw in raw_spans:
        if not isinstance(raw, dict):
            continue
        stats.total_raw += 1
        path = str(raw.get("file", "")).strip().strip("`'\"")
        if path.startswith("./"):
            path = path[2:]
        if path not in texts:
            stats.stripped += 1
            continue
        text = texts[path]
        if path not in lines_cache:
            lines_cache[path] = to_lines(text)
        lines = lines_cache[path]
        n = len(lines)
        if n == 0:
            stats.stripped += 1
            continue

        try:
            orig_s = int(raw.get("start_line") or 1)
            orig_e = int(raw.get("end_line") or orig_s)
        except (TypeError, ValueError):
            stats.stripped += 1
            continue
        if orig_e < orig_s:
            orig_s, orig_e = orig_e, orig_s
        s = max(1, min(orig_s, n))
        e = max(s, min(orig_e, n))
        sym = str(raw.get("symbol") or "").strip()[:120]
        quote = str(raw.get("quote") or "")
        qlines = quote_lines(quote)
        qlen = sum(len(x) for x in qlines)

        status: CitationStatus | None = None
        evidence = ""
        final_s, final_e = s, e

        if qlines and qlen >= _MIN_QUOTE_CHARS:
            # 1. Exact within claimed span (tolerance ±2 lines)
            hit = find_quote(lines, qlines, s - 3, e + 1)
            if hit:
                status = CitationStatus.EXACT
                evidence = "quote"
                final_s = min(s, hit[0])
                final_e = max(e, hit[1])
            else:
                # 2. Shifted within ±shift_window
                hit = find_quote(lines, qlines, s - 1 - shift_window, e - 1 + shift_window)
                if not hit and qlen >= _MIN_RELOCATE_CHARS:
                    all_hits = _find_all(lines, qlines)
                    if len(all_hits) == 1:
                        hit = all_hits[0]
                if hit:
                    status = CitationStatus.SHIFTED
                    evidence = "quote"
                    span_len = max(hit[1] - hit[0], e - s)
                    final_s = max(1, min(hit[0], n))
                    final_e = max(hit[1], min(final_s + span_len, n))

        # 3. Fallback to verified symbol definition span when quote did not anchor
        if status is None and sym:
            sym_span = _symbol_span_in_text(path, text, sym)
            if sym_span:
                ss, se = sym_span
                if ss <= e and s <= se:
                    status = CitationStatus.EXACT
                    final_s = max(1, min(min(s, ss), n))
                    final_e = max(final_s, min(max(e, se), n))
                else:
                    status = CitationStatus.SHIFTED
                    final_s = max(1, min(ss, n))
                    final_e = max(final_s, min(se, n))
                evidence = "symbol"

        if status is None:
            stats.stripped += 1
            continue

        if expand_to_function:
            enc = _enclosing_unit_span(path, text, final_s, final_e)
            if enc is not None:
                final_s = max(1, min(enc[0], final_s))
                final_e = min(n, max(enc[1], final_e))
        if context_lines > 0:
            final_s = max(1, final_s - context_lines)
            final_e = min(n, final_e + context_lines)

        if status == CitationStatus.EXACT:
            stats.exact += 1
        else:
            stats.shifted += 1
        verified.append(
            GroundedSpan(
                file=path,
                start_line=final_s,
                end_line=final_e,
                symbol=sym,
                quote=quote[:200],
                status=str(status),
                evidence=evidence,
            )
        )

    stats.finalize()
    return verified, stats


def build_span_pack(
    texts: Mapping[str, str],
    files: Sequence[str],
    *,
    budget_tokens: int = SPAN_BUDGET_TOKENS,
    max_files: int = SPAN_MAX_FILES,
    file_tokens: int = SPAN_FILE_TOKENS,
) -> tuple[str, list[str]]:
    """Build line-numbered `<files>` pack for span extraction."""
    parts = ["<files>\n"]
    shown: list[str] = []
    used = 0
    for path in files[:max_files]:
        text = texts.get(path)
        if text is None:
            continue
        lines = to_lines(text)
        if not lines:
            continue
        clipped = text
        if _est_tokens(text) > file_tokens:
            keep = max(1, int(len(lines) * file_tokens / _est_tokens(text)))
            clipped = "\n".join(lines[:keep]) + f"\n# … {len(lines) - keep} more lines not shown"
        cost = _est_tokens(clipped) + 5 * len(to_lines(clipped))
        if shown and used + cost > budget_tokens:
            # Show file outline if budget is tight
            ol = outline_file(path, text)
            parts.append(f'<file_outline path="{path}" lines="{ol.lines}">\n{ol.outline}\n</file_outline>\n')
            shown.append(path)
            used += _est_tokens(ol.outline) + 32
            continue
        parts.append(render_file(path, "focus", clipped))
        shown.append(path)
        used += cost
    parts.append("</files>\n")
    return "".join(parts), shown


def _fallback_spans(texts: Mapping[str, str], files: Sequence[str], max_lines_per_file: int = 120) -> list[GroundedSpan]:
    """Deterministic fallback when Savant times out or emits no grounded spans."""
    out: list[GroundedSpan] = []
    for path in files[:3]:
        text = texts.get(path)
        if not text:
            continue
        n = len(to_lines(text))
        if n == 0:
            continue
        out.append(
            GroundedSpan(
                file=path,
                start_line=1,
                end_line=min(n, max_lines_per_file),
                symbol="",
                status=str(CitationStatus.EXACT),
                evidence="fallback",
            )
        )
    return out


def _span_messages(pack: str, task: str, instructions: str) -> list[dict[str, str]]:
    query = (
        f'{pack}\n<query primitive="span_extract">\n<instructions>\n{instructions}\n</instructions>\n'
        f"<task>\n{task}\n</task>\n</query>"
    )
    return [{"role": "system", "content": SPAN_SYSTEM}, {"role": "user", "content": query}]


def _acc_span_usage(acc: dict[str, int], out: Any) -> float:
    u = out.usage
    acc["prompt_tokens"] += int(u.prompt_tokens)
    acc["cached_tokens"] += int(u.cached_tokens)
    acc["reasoning_tokens"] += int(u.reasoning_tokens)
    acc["completion_tokens"] += int(u.completion_tokens)
    return float(out.cost_usd)


def _merge_grounding(all_stats: list[GroundingStats]) -> dict[str, Any]:
    merged = GroundingStats()
    for st in all_stats:
        merged.total_raw += st.total_raw
        merged.exact += st.exact
        merged.shifted += st.shifted
        merged.stripped += st.stripped
    return merged.finalize().model_dump()


def skim_spans_with_snap(
    snap: Any,
    task: str,
    texts: Mapping[str, str],
    spans: Sequence[GroundedSpan],
    *,
    min_score: float = SPAN_SKIM_MIN_SCORE,
    tag: str = "locate:spans:skim",
) -> tuple[list[GroundedSpan], dict[str, Any]]:
    """SWE-Pruner-style Snap 1.3 span skimmer over Gate-1-verified spans (0 Savant calls, ~$0.001/task).

    Scores all candidate spans simultaneously against their numbered source files in one `/v1/systemone`
    call (chunked at 100 spans <= 201 questions) using a 4-tier ordinal necessity scale
    (`unrelated`..`must_edit_or_core_cause`), plus binary `noul` and `choice` for tie-breaking. Keeps
    every span with `ord_score >= min_score` (always retaining the single highest-ranked span if all
    fall below threshold). Never raises; falls back to the un-skimmed list on error.
    """
    items = list(spans)
    if snap is None or not hasattr(snap, "decide") or len(items) < 2:
        return items, {"applied": False, "before": len(items), "after": len(items), "cost_usd": 0.0}
    from zerogrep.clients.snap import NoulAnswer, ScoreAnswer, choice, noul, score

    files_needed = sorted({s.file for s in items if s.file in texts})
    blocks: list[str] = []
    budget = SPAN_SKIM_MAX_CHARS
    for fp in files_needed:
        ls = texts[fp].splitlines()
        w = max(3, len(str(len(ls))))
        body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(ls))
        blk = f'<file path="{fp}" lines="{len(ls)}">\n{body}\n</file>'
        if len(blk) > budget and blocks:
            continue
        blocks.append(blk[:budget])
        budget -= len(blk)
        if budget <= 0:
            break
    if not blocks:
        return items, {"applied": False, "before": len(items), "after": len(items), "cost_usd": 0.0}

    t0 = time.perf_counter()
    cost = 0.0
    in_tok = 0
    scored: list[tuple[GroundedSpan, float, float]] = []
    try:
        for ci in range(0, len(items), SPAN_SKIM_CHUNK):
            chunk = items[ci : ci + SPAN_SKIM_CHUNK]
            idx_lines = [
                f"[{i}] {s.file}:{s.start_line}-{s.end_line} (`{s.symbol or 'block'}`, {s.end_line - s.start_line + 1}L)"
                for i, s in enumerate(chunk)
            ]
            state = (
                f"<issue>\n{task[:16_000]}\n</issue>\n\n"
                "<candidate_spans>\n" + "\n".join(idx_lines) + "\n</candidate_spans>\n\n"
                "<files>\n" + "\n".join(blocks) + "\n</files>"
            )
            qs: dict[str, Any] = {}
            for i, s in enumerate(chunk):
                loc = f"{s.file}:{s.start_line}-{s.end_line} (`{s.symbol or 'block'}`)"
                qs[f"n{i}"] = noul(
                    f"Must a developer read or edit candidate span [{i}] {loc} to understand and fix the issue above?",
                    "Yes — this exact span must be edited, defines/implements the buggy behavior, or is directly needed context to fix the issue",
                    "No — unrelated function, boilerplate, or superfluous context not needed to solve the issue",
                )
                qs[f"s{i}"] = score(
                    f"How strictly necessary is candidate span [{i}] {loc} to solve the issue above?",
                    ["unrelated", "tangential", "supporting_context", "must_edit_or_core_cause"],
                )
            if len(chunk) >= 2:
                opts = {str(i): f"{s.file}:{s.start_line}-{s.end_line} {s.symbol}" for i, s in enumerate(chunk)}
                qs["top"] = choice(
                    "Which single candidate span is the primary edit target or core root cause of the issue?",
                    opts,
                )
            resp = snap.decide(state, qs, tag=f"{tag}:c{ci}")
            cost += float(getattr(resp, "cost_usd", 0.0) or 0.0)
            in_tok += int(getattr(resp, "input_tokens", 0) or 0)
            ans = getattr(resp, "answers", None) or {}
            for i, s in enumerate(chunk):
                na = ans.get(f"n{i}")
                sa = ans.get(f"s{i}")
                p_n = float(na.noul) if isinstance(na, NoulAnswer) else 0.0
                ord_s = float(sa.score) if isinstance(sa, ScoreAnswer) else min_score
                scored.append((s, ord_s, p_n))
    except Exception as e:
        return items, {
            "applied": False,
            "before": len(items),
            "after": len(items),
            "cost_usd": round(cost, 6),
            "error": f"{type(e).__name__}: {e}"[:200],
        }

    kept = [s for s, ord_s, _ in scored if ord_s >= min_score]
    if not kept:
        best = max(scored, key=lambda row: row[2] + 0.3 * row[1])
        kept = [best[0]]
    return kept, {
        "applied": True,
        "min_score": float(min_score),
        "before": len(items),
        "after": len(kept),
        "input_tokens": in_tok,
        "cost_usd": round(cost, 6),
        "latency_s": round(time.perf_counter() - t0, 3),
    }


def extract_spans(
    savant: Any,
    task: str,
    texts: Mapping[str, str],
    files: Sequence[str],
    *,
    effort: str = "low",
    samples: int = SPAN_SAMPLES,
    context_lines: int = SPAN_CONTEXT_LINES,
    tag: str = "locate:spans",
    snap: Any = None,
    skim: bool = False,
    skim_min_score: float = SPAN_SKIM_MIN_SCORE,
) -> SpanExtractionResult:
    """Run Savant 1.4 span extraction + Gate 1 grounding. Never raises.

    When `samples >= 2` (default 3), runs parallel diverse-prompt calls (2 recall-oriented + 1
    standard) over the exact same `<files>` prefix-cached pack and takes the union of Gate-1-verified
    spans (with `context_lines` padding, default 3 = `git diff -U3`). Falls back to a lighter 48K
    retry pack if all rolls time out, then to `_fallback_spans` if no grounded span survives.
    """
    from zerogrep.clients.savant import SavantDeadlineError

    t0 = time.perf_counter()
    pack, shown = build_span_pack(texts, files, budget_tokens=SPAN_BUDGET_TOKENS)
    res = SpanExtractionResult(files_shown=shown)
    if not shown:
        res.error = "no file text to extract spans from"
        return res

    active_shown = shown
    usage_acc = {"prompt_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0, "completion_tokens": 0}
    total_cost = 0.0
    raw_batches: list[list[dict[str, Any]]] = []
    last_err: str | None = None
    k = max(1, int(samples))

    if k >= 2:
        # Diverse prompts share the identical `<files>` prefix; standard prompt anchors non-Python precision.
        # Group identical recall prompts into a single `complete_many(n=k-1)` call when supported.
        pack_tok = len(pack) // 4
        stagger_s = min(6.0, 2.5 + pack_tok / 100_000.0) if (hasattr(savant, "hedged_complete") and pack_tok >= 16_000) else 0.0
        n_recall = k - 1
        use_grouped = n_recall >= 2 and n_recall <= 8 and hasattr(savant, "complete_many")

        if use_grouped:
            def _run_recall_group() -> tuple[list[list[dict[str, Any]]], float, Any | None, int, str | None]:
                try:
                    many = savant.complete_many(
                        _span_messages(pack, task, SPAN_RECALL_INSTRUCTIONS),
                        n=n_recall,
                        schema=("span_extract", SPAN_SCHEMA),
                        reasoning_effort=effort,
                        stream=True,
                        est_input_tokens=pack_tok + len(task) // 4 + 400,
                        tag=f"{tag}:rn{n_recall}",
                        deadline_s=SPAN_DEADLINE_S,
                    )
                    batches = [
                        list((r.parsed or {}).get("spans") or [])
                        for r in getattr(many, "results", many)
                        if getattr(r, "parsed", None) is not None
                    ]
                    return batches, float(getattr(many, "cost_usd", 0.0) or 0.0), many, 0, None
                except SavantDeadlineError:
                    return [], 0.0, None, n_recall, None
                except Exception as e:
                    return [], 0.0, None, 0, f"span recall n={n_recall} failed: {type(e).__name__}: {e}"[:300]

            def _run_std_one() -> tuple[list[list[dict[str, Any]]], float, Any | None, int, str | None]:
                if stagger_s > 0.0:
                    time.sleep(stagger_s)
                try:
                    out = savant.complete(
                        _span_messages(pack, task, SPAN_INSTRUCTIONS),
                        schema=("span_extract", SPAN_SCHEMA),
                        reasoning_effort=effort,
                        tag=f"{tag}:std",
                        deadline_s=SPAN_DEADLINE_S,
                    )
                    return [list((out.parsed or {}).get("spans") or [])], 0.0, out, 0, None
                except SavantDeadlineError:
                    return [], 0.0, None, 1, None
                except Exception as e:
                    return [], 0.0, None, 0, f"span std failed: {type(e).__name__}: {e}"[:300]

            with ThreadPoolExecutor(max_workers=2) as ex:
                for fut in as_completed([ex.submit(_run_recall_group), ex.submit(_run_std_one)]):
                    batches, _c, obj, cut_n, err = fut.result()
                    res.cut_off += cut_n
                    if err is not None:
                        last_err = err
                    if obj is not None:
                        total_cost += _acc_span_usage(usage_acc, obj)
                    raw_batches.extend(batches)
        else:
            prompts = [SPAN_INSTRUCTIONS if i == k - 1 else SPAN_RECALL_INSTRUCTIONS for i in range(k)]

            def _roll(idx_inst: tuple[int, str]) -> tuple[Any | None, bool, str | None]:
                idx, inst = idx_inst
                if idx > 0 and stagger_s > 0.0:
                    time.sleep(stagger_s)
                try:
                    out = savant.complete(
                        _span_messages(pack, task, inst),
                        schema=("span_extract", SPAN_SCHEMA),
                        reasoning_effort=effort,
                        tag=tag,
                        deadline_s=SPAN_DEADLINE_S,
                    )
                    return out, False, None
                except SavantDeadlineError:
                    return None, True, None
                except Exception as e:
                    return None, False, f"span extract failed: {type(e).__name__}: {e}"[:300]

            with ThreadPoolExecutor(max_workers=k) as ex:
                for fut in as_completed([ex.submit(_roll, item) for item in enumerate(prompts)]):
                    out, was_cut, err = fut.result()
                    if was_cut:
                        res.cut_off += 1
                        continue
                    if err is not None:
                        last_err = err
                        continue
                    if out is not None:
                        total_cost += _acc_span_usage(usage_acc, out)
                        raw_batches.append(list((out.parsed or {}).get("spans") or []))

        if not raw_batches and res.cut_off > 0 and last_err is None:
            rpack, active_shown = build_span_pack(
                texts, files, budget_tokens=SPAN_RETRY_BUDGET_TOKENS, max_files=SPAN_RETRY_MAX_FILES, file_tokens=20_000,
            )
            try:
                rout = savant.complete(
                    _span_messages(rpack, task, SPAN_RECALL_INSTRUCTIONS),
                    schema=("span_extract", SPAN_SCHEMA),
                    reasoning_effort="low",
                    tag=f"{tag}:retry",
                    deadline_s=SPAN_RETRY_DEADLINE_S,
                )
                total_cost += _acc_span_usage(usage_acc, rout)
                raw_batches.append(list((rout.parsed or {}).get("spans") or []))
            except SavantDeadlineError:
                res.cut_off += 1
            except Exception as e:
                last_err = f"span extract failed: {type(e).__name__}: {e}"[:300]
    else:
        for attempt in range(max(1, SPAN_ATTEMPTS)):
            if attempt == 0:
                cur_pack = pack
                deadline = SPAN_DEADLINE_S
            else:
                cur_pack, active_shown = build_span_pack(
                    texts, files, budget_tokens=SPAN_RETRY_BUDGET_TOKENS, max_files=SPAN_RETRY_MAX_FILES, file_tokens=20_000,
                )
                deadline = SPAN_RETRY_DEADLINE_S
            messages = _span_messages(cur_pack, task, SPAN_INSTRUCTIONS)
            try:
                if attempt == 0 and hasattr(savant, "hedged_complete"):
                    out = savant.hedged_complete(
                        messages,
                        hedge_after_s=SPAN_HEDGE_AFTER_S,
                        deadline_s=deadline,
                        schema=("span_extract", SPAN_SCHEMA),
                        reasoning_effort=effort,
                        tag=tag,
                    )
                else:
                    out = savant.complete(
                        messages,
                        schema=("span_extract", SPAN_SCHEMA),
                        reasoning_effort=effort,
                        tag=tag,
                        deadline_s=deadline,
                    )
                total_cost += _acc_span_usage(usage_acc, out)
                raw_batches.append(list((out.parsed or {}).get("spans") or []))
                break
            except SavantDeadlineError:
                res.cut_off += 1
            except Exception as e:
                last_err = f"span extract failed: {type(e).__name__}: {e}"[:300]
                break

    res.files_shown = active_shown
    res.latency_s = time.perf_counter() - t0
    res.usage = usage_acc
    res.cost_usd = total_cost
    if not raw_batches:
        res.error = last_err or f"span extract cut off {res.cut_off}x at {SPAN_DEADLINE_S:.0f} s"
        res.spans = _fallback_spans(texts, active_shown)
        res.fell_back = True
        res.grounding = GroundingStats().finalize().model_dump()
        return res

    shown_texts = {p: texts[p] for p in active_shown if p in texts}
    all_verified: list[GroundedSpan] = []
    all_stats: list[GroundingStats] = []
    seen_key: set[tuple[str, int, int]] = set()
    for raw in raw_batches:
        ver, st = verify_spans_against_texts(raw, shown_texts, context_lines=context_lines)
        all_stats.append(st)
        for sp in ver:
            key = (sp.file, sp.start_line, sp.end_line)
            if key not in seen_key:
                seen_key.add(key)
                all_verified.append(sp)

    res.grounding = _merge_grounding(all_stats)
    if all_verified:
        if skim and snap is not None and len(all_verified) >= 2:
            all_verified, skim_meta = skim_spans_with_snap(
                snap, task, shown_texts, all_verified, min_score=skim_min_score, tag=f"{tag}:skim",
            )
            res.skim = skim_meta
            res.cost_usd += float(skim_meta.get("cost_usd", 0.0) or 0.0)
            res.latency_s = time.perf_counter() - t0
        res.spans = all_verified
    else:
        res.spans = _fallback_spans(texts, active_shown)
        res.fell_back = True
        res.error = "no grounded spans survived Gate 1"
    return res
