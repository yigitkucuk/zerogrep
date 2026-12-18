"""Precise mode: one long-context Savant 1.4 read classifies and ranks the best Snap candidates.

`locate` favours recall: Snap ranks every file and the cut-off keeps the leaders, so the first file is usually
right and the fourth usually is not. Snap answers one yes/no question per file and never sees two files side by
side. This stage does: SubQ Savant 1.4 reads the best-ranked candidates IN FULL, in one prompt, and says for each
whether a correct change edits it, needs it as context, or neither, ordered most central first.

It only selects from and re-orders the candidates it was shown. Any invented path is ignored, and when the read
fails or keeps nothing the Snap ranking's own answer stands.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from zerogrep.index.skeleton import outline_file
from zerogrep.packer.canonical import TEST_DIRS, TEST_FILE_RE, render_file
from zerogrep.packer.secrets import to_lines

NARROW_MAX_FILES = 16  # candidates the read sees, best first (16 prevents multi-file recall truncation)
NARROW_BUDGET_TOKENS = 360_000  # full text shown on attempt 1 (avoids dropping large candidates)
NARROW_FILE_TOKENS = 80_000  # a longer file is shown head-first up to this size
NARROW_RETRY_FULL_FILES = 8  # on a deadline re-roll, show top 8 in full and the rest as outlines
NARROW_RETRY_BUDGET_TOKENS = 64_000
NARROW_DEADLINE_S = 260.0  # attempt 1 deadline (streamed to first answer token)
NARROW_HEDGE_AFTER_S = 40.0  # launch backup stream when single-sample call runs past this
NARROW_RETRY_DEADLINE_S = 240.0  # lighter-pack fallback deadline
NARROW_ATTEMPTS = 2
NARROW_SAMPLES = 7  # parallel self-consistency rolls (cancels stragglers once NARROW_TARGET_VALID finish)
NARROW_TARGET_VALID = 6  # valid non-empty rolls needed before cancelling slow tail streams
NARROW_MIN_VOTES = 2  # keep any file confirmed by >= 2 independent rolls (blocks non-repeatable solo FPs)
_CHARS_PER_TOKEN = 3.3

NARROW_SYSTEM = """You are ZeroGrep Narrow, a read-only analysis co-processor for a coding agent.
You are given a task and the full text of the repository files a ranking pass judged most likely to matter,
best first. The ranking favours recall, so some of these files do not belong. Read all of them before deciding.
Answer only from the text you are shown. Never invent paths.

# Pace
Do NOT design or write the patch — only decide which candidate files belong and their roles, ordered most
important first. Keep internal reasoning brief and decisive."""

NARROW_INSTRUCTIONS = """For the task below, decide which of the candidate files belong in the answer.
- role "edit": a correct change must modify code in this file. Keep it only if you can point to what changes.
- role "context": the change edits other files, but it cannot be written correctly without reading this file
  (it defines what the edit must call, extend or stay consistent with).
Leave out every other candidate: files that are merely related, that only call or test the changed code, or that
would be nice to update. Keep as many files as the change really needs and no more. List "edit" files first,
most important first, each with a one-line reason. Use only paths from the candidates."""

NARROW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["files"],
    "properties": {
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["file", "role", "why"],
                "properties": {
                    "file": {"type": "string", "description": "A candidate's repository-relative path."},
                    "role": {"type": "string", "enum": ["edit", "context"]},
                    "why": {"type": "string"},
                },
            },
        }
    },
}


def _est_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN) + 1


@dataclass
class NarrowResult:
    edit: list[str] = field(default_factory=list)  # candidates to edit, in Savant's priority order
    context: list[str] = field(default_factory=list)  # candidates needed as read context, in Savant's order
    why: dict[str, str] = field(default_factory=dict)
    shown: list[str] = field(default_factory=list)  # candidates shown (full text or outline)
    listed: list[str] = field(default_factory=list)  # candidates that did not fit: path only, never kept
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    latency_s: float = 0.0
    cut_off: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.edit or self.context)

    def reranked(self, candidates: Sequence[str], *, preserve_snap_top1_if_edit: bool = False) -> list[str]:
        """Return candidate paths re-ordered by Savant's judgment (`edit` -> `context` -> Snap rest)."""
        if not self.ok:
            return list(candidates)
        ordered_edit = list(self.edit)
        if preserve_snap_top1_if_edit and candidates and candidates[0] in ordered_edit:
            top1 = candidates[0]
            ordered_edit = [top1] + [p for p in ordered_edit if p != top1]
        seen: set[str] = set()
        out: list[str] = []
        for group in (ordered_edit, self.context, candidates):
            for p in group:
                if p not in seen:
                    seen.add(p)
                    out.append(p)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "edit": self.edit,
            "context": self.context,
            "why": self.why,
            "shown": self.shown,
            "listed": self.listed,
            "usage": self.usage,
            "cost_usd": round(self.cost_usd, 6),
            "latency_s": round(self.latency_s, 3),
            "cut_off": self.cut_off,
            "error": self.error,
        }


def _is_test_path(path: str) -> bool:
    parts = path.replace("\\", "/").split("/")
    return any(p.lower() in TEST_DIRS or p.lower() in ("testing", "testdata", "e2e") for p in parts[:-1]) or bool(
        TEST_FILE_RE.match(parts[-1])
    )


def build_pack(
    texts: Mapping[str, str],
    candidates: Sequence[tuple[str, float]],
    *,
    max_full_files: int | None = None,
    budget_tokens: int | None = None,
    outline_overflow: bool = False,
    max_test_files: int | None = None,
) -> tuple[str, list[str], list[str]]:
    """The candidates in full, best first, until the budget is spent; overflow is outlined or listed."""
    budget = NARROW_BUDGET_TOKENS if budget_tokens is None else budget_tokens
    full_cap = NARROW_MAX_FILES if max_full_files is None else max_full_files
    # Keep candidate list up to NARROW_MAX_FILES; when max_test_files is set, defer excess test files
    # so test-file pollution does not crowd out production files, while preserving them if slots remain.
    if max_test_files is not None and max_test_files >= 0:
        primary: list[tuple[str, float]] = []
        deferred_tests: list[tuple[str, float]] = []
        tests_kept = 0
        for item in candidates:
            if item[0] not in texts:
                continue
            if _is_test_path(item[0]):
                if tests_kept < max_test_files:
                    primary.append(item)
                    tests_kept += 1
                else:
                    deferred_tests.append(item)
            else:
                primary.append(item)
            if len(primary) >= NARROW_MAX_FILES:
                break
        selected_cands = (primary + deferred_tests)[:NARROW_MAX_FILES]
    else:
        selected_cands = list(candidates[:NARROW_MAX_FILES])
    shown: list[str] = []
    outlined: list[str] = []
    listed: list[str] = []
    parts = ["<candidates>\n"]
    outline_parts: list[str] = []
    used = 0
    for rank, (path, score) in enumerate(selected_cands, 1):
        text = texts.get(path)
        if text is None:
            continue
        if _est_tokens(text) > NARROW_FILE_TOKENS:
            lines = to_lines(text)
            keep = max(1, int(len(lines) * NARROW_FILE_TOKENS / _est_tokens(text)))
            text = "\n".join(lines[:keep]) + f"\n# … {len(lines) - keep} more lines not shown"
        cost = _est_tokens(text) + 5 * len(to_lines(text))
        if shown and (len(shown) >= full_cap or used + cost > budget):
            if outline_overflow:
                ol = outline_file(path, text)
                outline_parts.append(
                    f'<candidate_outline path="{path}" rank="{rank}" score="{score:.2f}" lines="{ol.lines}">\n'
                    f"{ol.outline}\n</candidate_outline>\n"
                )
                outlined.append(path)
            else:
                listed.append(path)
            continue
        body = render_file(path, "focus", text)
        parts.append(body.replace('tier="focus"', f'rank="{rank}" score="{score:.2f}"', 1))
        shown.append(path)
        used += cost
    parts.append("</candidates>\n")
    if outline_parts:
        parts.append("<candidate_outlines>\n" + "".join(outline_parts) + "</candidate_outlines>\n")
    if listed:
        parts.append("<not_shown>\n" + "\n".join(listed) + "\n</not_shown>\n")
    return "".join(parts), shown + outlined, listed


def _parse_narrow_output(
    out: Any, allowed: set[str]
) -> tuple[list[str], list[str], dict[str, str]]:
    roles: dict[str, str] = {}
    edit_list: list[str] = []
    ctx_list: list[str] = []
    why: dict[str, str] = {}
    for f in (out.parsed or {}).get("files") or []:
        path = str(f.get("file", "")).strip().strip("`") if isinstance(f, dict) else ""
        if path in allowed and path not in roles:  # only candidates it was shown; first mention decides order & role
            role = "context" if f.get("role") == "context" else "edit"
            roles[path] = role
            why[path] = str(f.get("why", ""))[:300]
            if role == "edit":
                edit_list.append(path)
            else:
                ctx_list.append(path)
    return edit_list, ctx_list, why


def _fuse_samples(
    samples: list[tuple[list[str], list[str], dict[str, str]]],
    *,
    min_votes: int = NARROW_MIN_VOTES,
) -> tuple[list[str], list[str], dict[str, str]]:
    """Fuse `k` narrow samples via RRF ranking + replication vote `>= min_votes` (clamped to `len(samples)`)."""
    if len(samples) == 1:
        return samples[0]
    rrf: dict[str, float] = {}
    ed_votes: dict[str, int] = {}
    any_votes: dict[str, int] = {}
    why: dict[str, str] = {}
    for ed, cx, wmap in samples:
        for i, p in enumerate(ed):
            rrf[p] = rrf.get(p, 0.0) + 1.0 / (3 + i)
            ed_votes[p] = ed_votes.get(p, 0) + 1
            any_votes[p] = any_votes.get(p, 0) + 1
            if p not in why and wmap.get(p):
                why[p] = wmap[p]
        for i, p in enumerate(cx):
            rrf[p] = rrf.get(p, 0.0) + 0.45 / (3 + i)
            any_votes[p] = any_votes.get(p, 0) + 1
            if p not in why and wmap.get(p):
                why[p] = wmap[p]
    ordered = sorted(rrf, key=lambda p: (-rrf[p], p))
    need = max(1, min(int(min_votes), len(samples)))
    edits = [p for p in ordered if ed_votes.get(p, 0) >= need]
    if not edits:
        edits = [p for p in ordered if ed_votes.get(p, 0) >= 1][:1] or ordered[:1]
    edit_set = set(edits)
    ctxs = [p for p in ordered if p not in edit_set and any_votes.get(p, 0) >= need]
    kept_why = {p: why[p] for p in (*edits, *ctxs) if p in why}
    return edits, ctxs, kept_why


def _narrow_messages(pack: str, task: str) -> list[dict[str, str]]:
    query = (
        f'{pack}\n<query primitive="narrow">\n<instructions>\n{NARROW_INSTRUCTIONS}\n</instructions>\n'
        f"<task>\n{task}\n</task>\n</query>"
    )
    return [{"role": "system", "content": NARROW_SYSTEM}, {"role": "user", "content": query}]


def _acc_usage(acc: dict[str, int], out: Any) -> float:
    u = out.usage
    acc["prompt_tokens"] += int(u.prompt_tokens)
    acc["cached_tokens"] += int(u.cached_tokens)
    acc["reasoning_tokens"] += int(u.reasoning_tokens)
    acc["completion_tokens"] += int(u.completion_tokens)
    return float(out.cost_usd)


def narrow(
    savant: Any,
    task: str,
    texts: Mapping[str, str],
    candidates: Sequence[tuple[str, float]],
    *,
    effort: str = "low",
    samples: int = NARROW_SAMPLES,
    target_valid: int | None = None,
    min_votes: int = NARROW_MIN_VOTES,
    early_exit_unanimous: bool | None = None,
    tag: str = "locate:narrow",
) -> NarrowResult:
    """Savant read over the candidates' full text (`outline_overflow=True`). Never raises.

    When `samples >= 2` (default 7), runs parallel low-effort reads sharing the exact prefix-cached
    pack, cancelling slow tail streams once `target_valid` valid rolls complete (default `min(k,
    NARROW_TARGET_VALID)` = 6), and keeps files confirmed by `>= min_votes` independent rolls
    (default 2; blocks non-repeatable solo FPs while surfacing genuine secondary files). For small
    `k <= 3`, `early_exit_unanimous` defaults to `True` (cancels the 3rd roll when the first 2 match).
    When `samples == 1`, uses `hedged_complete` (when available) with a lighter 48K retry pack.
    """
    from zerogrep.clients.savant import SavantDeadlineError

    t0 = time.perf_counter()
    task_low = task.lower()
    test_cap = 4 if any(w in task_low for w in ("pytest", "unittest", "test_", "_test", "assertion", "fixture")) else 2
    pack, shown, listed = build_pack(texts, candidates, outline_overflow=True, max_test_files=test_cap)
    res = NarrowResult(shown=shown, listed=listed)
    if not shown:
        res.error = "no candidate text to read"
        return res

    active_shown = shown
    active_listed = listed
    usage_acc = {"prompt_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0, "completion_tokens": 0}
    total_cost = 0.0
    k = max(1, int(samples))
    want_valid = min(k, NARROW_TARGET_VALID if target_valid is None else max(1, int(target_valid)))
    unanimous_ee = (k <= 3) if early_exit_unanimous is None else bool(early_exit_unanimous)

    if k >= 2:
        msgs = _narrow_messages(pack, task)
        allowed = set(shown)
        indexed_samples: list[tuple[int, list[str], list[str], dict[str, str]]] = []
        any_answered = False
        last_err: str | None = None
        used_native = False

        # Fast path: single-slot native `n=k` (1..8 choices, 1x prompt_tokens) on Savant 1.4.
        if k <= 8 and hasattr(savant, "complete_many"):
            try:
                many = savant.complete_many(
                    msgs,
                    n=k,
                    schema=("narrow", NARROW_SCHEMA),
                    reasoning_effort=effort,
                    stream=True,
                    est_input_tokens=_est_tokens(pack) + _est_tokens(task) + 400,
                    tag=f"{tag}:n{k}",
                    deadline_s=NARROW_DEADLINE_S,
                    target_valid=want_valid,
                )
                total_cost += _acc_usage(usage_acc, many)
                for idx, ch_res in enumerate(getattr(many, "results", many)):
                    if getattr(ch_res, "parsed", None) is None:
                        continue
                    any_answered = True
                    ed, cx, wmap = _parse_narrow_output(ch_res, allowed)
                    if ed or cx:
                        indexed_samples.append((idx, ed, cx, wmap))
                if any_answered:
                    used_native = True
                elif getattr(many, "errors", None):
                    last_err = "; ".join(str(e) for e in many.errors[:2])[:300]
            except SavantDeadlineError:
                res.cut_off += k
                used_native = True  # skip straight to the lighter retry pack below
            except Exception as e:
                last_err = f"narrow n={k} failed: {type(e).__name__}: {e}"[:300]

        if not used_native:
            cancel = threading.Event()
            pack_tok = _est_tokens(pack)
            stagger_s = min(6.0, 2.5 + pack_tok / 100_000.0) if (hasattr(savant, "hedged_complete") and pack_tok >= 16_000) else 0.0

            def _roll(idx: int) -> tuple[int, Any | None, bool, str | None]:
                if idx > 0 and stagger_s > 0.0 and cancel.wait(stagger_s):
                    return idx, None, True, None
                try:
                    kw: dict[str, Any] = {
                        "schema": ("narrow", NARROW_SCHEMA),
                        "reasoning_effort": effort,
                        "tag": tag,
                        "deadline_s": NARROW_DEADLINE_S,
                    }
                    if hasattr(savant, "hedged_complete"):
                        kw["stream"] = True
                        kw["cancel_event"] = cancel
                    return idx, savant.complete(msgs, **kw), False, None
                except SavantDeadlineError:
                    return idx, None, True, None
                except Exception as e:
                    return idx, None, False, f"narrow read failed: {type(e).__name__}: {e}"[:300]

            ex = ThreadPoolExecutor(max_workers=k)
            try:
                futs = [ex.submit(_roll, i) for i in range(k)]
                for fut in as_completed(futs):
                    idx, out, was_cut, err = fut.result()
                    if was_cut:
                        res.cut_off += 1
                        continue
                    if err is not None:
                        last_err = err
                        continue
                    if out is None:
                        continue
                    any_answered = True
                    total_cost += _acc_usage(usage_acc, out)
                    ed, cx, wmap = _parse_narrow_output(out, allowed)
                    if ed or cx:
                        indexed_samples.append((idx, ed, cx, wmap))
                        if len(indexed_samples) >= want_valid or (
                            unanimous_ee
                            and len(indexed_samples) == 2
                            and (set(indexed_samples[0][1]), set(indexed_samples[0][2]))
                            == (set(indexed_samples[1][1]), set(indexed_samples[1][2]))
                        ):
                            cancel.set()
                            break
            finally:
                cancel.set()
                ex.shutdown(wait=False, cancel_futures=True)
        parsed_samples = [(ed, cx, wmap) for _, ed, cx, wmap in sorted(indexed_samples, key=lambda x: x[0])]

        if not parsed_samples and not any_answered and res.cut_off > 0 and last_err is None:
            # All parallel rolls timed out: try one lighter 48K pack with outlines.
            rpack, active_shown, active_listed = build_pack(
                texts, candidates,
                max_full_files=NARROW_RETRY_FULL_FILES,
                budget_tokens=NARROW_RETRY_BUDGET_TOKENS,
                outline_overflow=True,
            )
            try:
                rout = savant.complete(
                    _narrow_messages(rpack, task),
                    schema=("narrow", NARROW_SCHEMA),
                    reasoning_effort="low",
                    tag=f"{tag}:retry",
                    deadline_s=NARROW_RETRY_DEADLINE_S,
                )
                any_answered = True
                total_cost += _acc_usage(usage_acc, rout)
                ed, cx, wmap = _parse_narrow_output(rout, set(active_shown))
                if ed or cx:
                    parsed_samples.append((ed, cx, wmap))
            except SavantDeadlineError:
                res.cut_off += 1
            except Exception as e:
                last_err = f"narrow read failed: {type(e).__name__}: {e}"[:300]

        res.shown = active_shown
        res.listed = active_listed
        res.latency_s = time.perf_counter() - t0
        res.usage = usage_acc
        res.cost_usd = total_cost
        if parsed_samples:
            res.edit, res.context, res.why = _fuse_samples(parsed_samples, min_votes=min_votes)
        elif any_answered:
            res.error = "the narrow read kept no candidate"
        else:
            res.error = last_err or f"narrow read cut off {res.cut_off}x at {NARROW_DEADLINE_S:.0f} s"
        return res

    # Single-sample path (with hedging when available + lighter retry on deadline cut-off).
    out = None
    for attempt in range(max(1, NARROW_ATTEMPTS)):
        if attempt == 0:
            cur_pack = pack
            deadline = NARROW_DEADLINE_S
        else:
            cur_pack, active_shown, active_listed = build_pack(
                texts,
                candidates,
                max_full_files=NARROW_RETRY_FULL_FILES,
                budget_tokens=NARROW_RETRY_BUDGET_TOKENS,
                outline_overflow=True,
            )
            deadline = NARROW_RETRY_DEADLINE_S
        messages = _narrow_messages(cur_pack, task)
        try:
            if attempt == 0 and hasattr(savant, "hedged_complete"):
                out = savant.hedged_complete(
                    messages,
                    hedge_after_s=NARROW_HEDGE_AFTER_S,
                    deadline_s=deadline,
                    schema=("narrow", NARROW_SCHEMA),
                    reasoning_effort=effort,
                    tag=tag,
                )
            else:
                out = savant.complete(
                    messages,
                    schema=("narrow", NARROW_SCHEMA),
                    reasoning_effort=effort,
                    tag=tag,
                    deadline_s=deadline,
                )
            break
        except SavantDeadlineError:
            res.cut_off += 1
        except Exception as e:  # the ranking's answer stands
            res.error = f"narrow read failed: {type(e).__name__}: {e}"[:300]
            break

    res.shown = active_shown
    res.listed = active_listed
    res.latency_s = time.perf_counter() - t0
    if out is None:
        res.error = res.error or f"narrow read cut off {res.cut_off}x at {NARROW_DEADLINE_S:.0f} s"
        return res

    res.edit, res.context, res.why = _parse_narrow_output(out, set(active_shown))
    res.cost_usd = _acc_usage(usage_acc, out)
    res.usage = usage_acc
    if not res.edit and not res.context:
        res.error = "the narrow read kept no candidate"
    return res


__all__ = [
    "NARROW_ATTEMPTS",
    "NARROW_BUDGET_TOKENS",
    "NARROW_DEADLINE_S",
    "NARROW_FILE_TOKENS",
    "NARROW_HEDGE_AFTER_S",
    "NARROW_INSTRUCTIONS",
    "NARROW_MAX_FILES",
    "NARROW_MIN_VOTES",
    "NARROW_RETRY_DEADLINE_S",
    "NARROW_RETRY_FULL_FILES",
    "NARROW_SAMPLES",
    "NARROW_SCHEMA",
    "NARROW_SYSTEM",
    "NARROW_TARGET_VALID",
    "NarrowResult",
    "build_pack",
    "narrow",
]
