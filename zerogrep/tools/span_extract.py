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

SPAN_MAX_FILES = 6
SPAN_BUDGET_TOKENS = 95_000
SPAN_FILE_TOKENS = 35_000
SPAN_RETRY_BUDGET_TOKENS = 50_000
SPAN_DEADLINE_S = 90.0
SPAN_RETRY_DEADLINE_S = 120.0
SPAN_ATTEMPTS = 2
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
        return {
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
        if fn.qualname == sym or fn.name == sym or fn.name == tail:
            return fn.start, fn.end
    return None


def _enclosing_unit_span(path: str, text: str, start_line: int, end_line: int, max_len: int = 160) -> tuple[int, int] | None:
    """Return the innermost enclosing function/method span if it cleanly contains [start_line, end_line] and <= max_len lines."""
    ol = outline_file(path, text)
    cands = [fn for fn in ol.functions if fn.start <= start_line and end_line <= fn.end and (fn.end - fn.start + 1) <= max_len]
    if not cands:
        return None
    best = min(cands, key=lambda fn: (fn.end - fn.start, -fn.start))
    return best.start, best.end


def verify_spans_against_texts(
    raw_spans: Sequence[dict[str, Any]],
    texts: Mapping[str, str],
    *,
    shift_window: int = GROUNDING_SHIFT_WINDOW,
    expand_to_function: bool = True,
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
) -> tuple[str, list[str]]:
    """Build line-numbered `<files>` pack for span extraction."""
    parts = ["<files>\n"]
    shown: list[str] = []
    used = 0
    for path in files[:SPAN_MAX_FILES]:
        text = texts.get(path)
        if text is None:
            continue
        lines = to_lines(text)
        if not lines:
            continue
        clipped = text
        if _est_tokens(text) > SPAN_FILE_TOKENS:
            keep = max(1, int(len(lines) * SPAN_FILE_TOKENS / _est_tokens(text)))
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


def extract_spans(
    savant: Any,
    task: str,
    texts: Mapping[str, str],
    files: Sequence[str],
    *,
    effort: str = "low",
    tag: str = "locate:spans",
) -> SpanExtractionResult:
    """Run one compact Savant 1.4 span-extraction call + Gate 1 grounding. Never raises."""
    from zerogrep.clients.savant import SavantDeadlineError

    t0 = time.perf_counter()
    pack, shown = build_span_pack(texts, files, budget_tokens=SPAN_BUDGET_TOKENS)
    res = SpanExtractionResult(files_shown=shown)
    if not shown:
        res.error = "no file text to extract spans from"
        return res

    out = None
    active_shown = shown
    for attempt in range(max(1, SPAN_ATTEMPTS)):
        if attempt == 0:
            cur_pack = pack
            deadline = SPAN_DEADLINE_S
        else:
            cur_pack, active_shown = build_span_pack(texts, files, budget_tokens=SPAN_RETRY_BUDGET_TOKENS)
            deadline = SPAN_RETRY_DEADLINE_S
        query = (
            f'{cur_pack}\n<query primitive="span_extract">\n<instructions>\n{SPAN_INSTRUCTIONS}\n</instructions>\n'
            f"<task>\n{task}\n</task>\n</query>"
        )
        messages = [{"role": "system", "content": SPAN_SYSTEM}, {"role": "user", "content": query}]
        try:
            out = savant.complete(
                messages,
                schema=("span_extract", SPAN_SCHEMA),
                reasoning_effort=effort,
                tag=tag,
                deadline_s=deadline,
            )
            break
        except SavantDeadlineError:
            res.cut_off += 1
        except Exception as e:
            res.error = f"span extract failed: {type(e).__name__}: {e}"[:300]
            break

    res.files_shown = active_shown
    res.latency_s = time.perf_counter() - t0
    if out is None:
        res.error = res.error or f"span extract cut off {res.cut_off}x at {SPAN_DEADLINE_S:.0f} s"
        res.spans = _fallback_spans(texts, active_shown)
        res.fell_back = True
        res.grounding = GroundingStats().finalize().model_dump()
        return res

    res.usage = {
        "prompt_tokens": out.usage.prompt_tokens,
        "cached_tokens": out.usage.cached_tokens,
        "reasoning_tokens": out.usage.reasoning_tokens,
        "completion_tokens": out.usage.completion_tokens,
    }
    res.cost_usd = out.cost_usd
    raw_spans = (out.parsed or {}).get("spans") or []
    verified, stats = verify_spans_against_texts(raw_spans, {p: texts[p] for p in active_shown if p in texts})
    res.grounding = stats.model_dump()
    if verified:
        res.spans = verified
    else:
        res.spans = _fallback_spans(texts, active_shown)
        res.fell_back = True
        res.error = "no grounded spans survived Gate 1"
    return res
