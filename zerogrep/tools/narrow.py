"""Precise mode: one long-context Savant 1.4 read classifies and ranks the best Snap candidates.

`locate` favours recall: Snap ranks every file and the cut-off keeps the leaders, so the first file is usually
right and the fourth usually is not. Snap answers one yes/no question per file and never sees two files side by
side. This stage does: SubQ Savant 1.4 reads the best-ranked candidates IN FULL, in one prompt, and says for each
whether a correct change edits it, needs it as context, or neither, ordered most central first.

It only selects from and re-orders the candidates it was shown. Any invented path is ignored, and when the read
fails or keeps nothing the Snap ranking's own answer stands.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from zerogrep.index.skeleton import outline_file
from zerogrep.packer.canonical import render_file
from zerogrep.packer.secrets import to_lines

NARROW_MAX_FILES = 10  # candidates the read sees, best first
NARROW_BUDGET_TOKENS = 100_000  # full text shown on attempt 1
NARROW_FILE_TOKENS = 30_000  # a longer file is shown head-first up to this size
NARROW_RETRY_FULL_FILES = 6  # on a deadline re-roll, show top 6 in full and the rest as outlines
NARROW_RETRY_BUDGET_TOKENS = 48_000
NARROW_DEADLINE_S = 120.0  # attempt 1 deadline (streamed to first answer token)
NARROW_RETRY_DEADLINE_S = 150.0  # attempt 2 deadline on lighter pack
NARROW_ATTEMPTS = 2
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


def build_pack(
    texts: Mapping[str, str],
    candidates: Sequence[tuple[str, float]],
    *,
    max_full_files: int | None = None,
    budget_tokens: int | None = None,
    outline_overflow: bool = False,
) -> tuple[str, list[str], list[str]]:
    """The candidates in full, best first, until the budget is spent; overflow is outlined or listed."""
    budget = NARROW_BUDGET_TOKENS if budget_tokens is None else budget_tokens
    full_cap = NARROW_MAX_FILES if max_full_files is None else max_full_files
    shown: list[str] = []
    outlined: list[str] = []
    listed: list[str] = []
    parts = ["<candidates>\n"]
    outline_parts: list[str] = []
    used = 0
    for rank, (path, score) in enumerate(candidates[:NARROW_MAX_FILES], 1):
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


def narrow(
    savant: Any,
    task: str,
    texts: Mapping[str, str],
    candidates: Sequence[tuple[str, float]],
    *,
    effort: str = "low",
    tag: str = "locate:narrow",
) -> NarrowResult:
    """One Savant read over the candidates' full text (with lighter retry on deadline cut-off). Never raises."""
    from zerogrep.clients.savant import SavantDeadlineError

    t0 = time.perf_counter()
    pack, shown, listed = build_pack(texts, candidates)
    res = NarrowResult(shown=shown, listed=listed)
    if not shown:
        res.error = "no candidate text to read"
        return res

    out = None
    active_shown = shown
    active_listed = listed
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
        query = (
            f'{cur_pack}\n<query primitive="narrow">\n<instructions>\n{NARROW_INSTRUCTIONS}\n</instructions>\n'
            f"<task>\n{task}\n</task>\n</query>"
        )
        messages = [{"role": "system", "content": NARROW_SYSTEM}, {"role": "user", "content": query}]
        try:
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

    allowed = set(active_shown)
    roles: dict[str, str] = {}
    edit_list: list[str] = []
    ctx_list: list[str] = []
    for f in (out.parsed or {}).get("files") or []:
        path = str(f.get("file", "")).strip().strip("`") if isinstance(f, dict) else ""
        if path in allowed and path not in roles:  # only candidates it was shown; first mention decides order & role
            role = "context" if f.get("role") == "context" else "edit"
            roles[path] = role
            res.why[path] = str(f.get("why", ""))[:300]
            if role == "edit":
                edit_list.append(path)
            else:
                ctx_list.append(path)
    res.edit = edit_list
    res.context = ctx_list
    u = out.usage
    res.usage = {
        "prompt_tokens": u.prompt_tokens,
        "cached_tokens": u.cached_tokens,
        "reasoning_tokens": u.reasoning_tokens,
        "completion_tokens": u.completion_tokens,
    }
    res.cost_usd = float(out.cost_usd)
    if not roles:
        res.error = "the narrow read kept no candidate"
    return res


__all__ = [
    "NARROW_ATTEMPTS",
    "NARROW_BUDGET_TOKENS",
    "NARROW_DEADLINE_S",
    "NARROW_FILE_TOKENS",
    "NARROW_INSTRUCTIONS",
    "NARROW_MAX_FILES",
    "NARROW_RETRY_DEADLINE_S",
    "NARROW_RETRY_FULL_FILES",
    "NARROW_SCHEMA",
    "NARROW_SYSTEM",
    "NarrowResult",
    "build_pack",
    "narrow",
]
