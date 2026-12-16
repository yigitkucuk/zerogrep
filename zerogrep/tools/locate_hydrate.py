"""Agent-ready function-level hydration for Snap-only `locate` (zero Savant calls).

`locate` names the files a task touches. On large files (1,000-6,500 lines), bare file paths still force
a coding agent to spend 15-25 `read_file` turns scanning the file. This module adds one fast Snap pass
over ONLY the functions of the top located files, then hydrates the highest-scoring function bodies
verbatim from disk within a compact token budget plus deterministic related test IDs.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from zerogrep.index.skeleton import FileOutline, FunctionUnit
from zerogrep.packer.secrets import to_lines
from zerogrep.tools.locate import LocateResult, RepoView, _signature_at, _sym_terms
from zerogrep.tools.sweep import SnapSweeper
from zerogrep.verify.grounding import GroundingVerifier

HYDRATE_MAX_FILES = 4
HYDRATE_MAX_BODIES = 8
HYDRATE_MAX_SIGNATURES = 14
HYDRATE_BUDGET_TOKENS = 6_000
HYDRATE_MAX_FUNC_LINES = 120
HYDRATE_SNAP_LIMIT_UNITS = 180  # cap Snap questions when a file has hundreds of tiny helpers


def _lexical_unit_score(task_terms: set[str], u: FunctionUnit, lines: list[str]) -> float:
    if not task_terms:
        return 0.0
    sig = _signature_at(lines, u.start, u.end)
    body = "\n".join(lines[max(0, u.start - 1): min(len(lines), u.end, u.start + 45)])
    hits = (
        3 * len(task_terms & _sym_terms(u.qualname))
        + 2 * len(task_terms & _sym_terms(sig))
        + len(task_terms & _sym_terms(body))
    )
    return float(hits)


def _format_unit_body(lines: list[str], u: FunctionUnit, max_lines: int = HYDRATE_MAX_FUNC_LINES) -> str:
    lo = u.first if 0 < u.first <= u.start else u.start
    hi = min(len(lines), u.end)
    truncated = False
    if hi - lo + 1 > max_lines:
        hi = lo + max_lines - 1
        truncated = True
    width = len(str(hi))
    body = "\n".join(f"{i:>{width}}| {lines[i - 1]}" for i in range(lo, hi + 1))
    if truncated:
        body += f"\n# … ({u.end - hi} more lines in `{u.qualname}`, ends at L{u.end})"
    return body


def hydrate_locate_for_agent(
    sweeper: SnapSweeper,
    view: RepoView,
    res: LocateResult,
    task: str,
    root: Path,
    extra_repos: dict[str, Path] | None = None,
    *,
    max_files: int = HYDRATE_MAX_FILES,
    max_bodies: int = HYDRATE_MAX_BODIES,
    budget_tokens: int = HYDRATE_BUDGET_TOKENS,
    tag: str = "locate:hydrate",
) -> tuple[str, dict[str, Any]]:
    """Rank functions inside the top located files with Snap 1.3 and return agent-ready Markdown + stats."""
    t0 = time.perf_counter()
    top_paths = [f.path for f in res.files[:max_files] if f.path in view.files]
    qterms = _sym_terms(task)
    # Collect candidate functions across the top located files.
    sub_outlines: dict[str, FileOutline] = {}
    lex_scores: dict[str, float] = {}
    lines_map: dict[str, list[str]] = {}
    all_units: list[FunctionUnit] = []
    for p in top_paths:
        ol = view.outlines.get(p)
        if not ol or not ol.functions:
            continue
        lines = to_lines(view.files[p])
        lines_map[p] = lines
        units = list(ol.functions)
        for u in units:
            key = f"{u.file}::{u.qualname}@{u.start}"
            lex_scores[key] = _lexical_unit_score(qterms, u, lines)
        all_units.extend(units)

    # Pre-filter if the top files contain > HYDRATE_SNAP_LIMIT_UNITS functions (keeps latency ~2 s).
    selected_units = all_units
    if len(all_units) > HYDRATE_SNAP_LIMIT_UNITS:
        ranked_lex = sorted(
            all_units,
            key=lambda u: (-lex_scores.get(f"{u.file}::{u.qualname}@{u.start}", 0.0), top_paths.index(u.file), u.start),
        )
        selected_units = ranked_lex[:HYDRATE_SNAP_LIMIT_UNITS]

    by_file: dict[str, list[FunctionUnit]] = {}
    for u in selected_units:
        by_file.setdefault(u.file, []).append(u)
    for p, us in by_file.items():
        ol = view.outlines[p]
        sub_outlines[p] = FileOutline(p, ol.outline, ol.lines, sorted(us, key=lambda u: u.start), ol.language)

    snap_scores: dict[str, float] = {}
    extra_cost = 0.0
    extra_tokens = 0
    extra_calls = 0
    if sub_outlines:
        predicate = (
            "Must this function be edited, or directly read to understand the exact code path, "
            f"to resolve the task below?\n\nTask:\n{task.strip()[:3000]}"
        )
        sw = sweeper.sweep_focused(
            predicate,
            {p: view.files[p] for p in sub_outlines},
            sub_outlines,
            batch_tokens=6_000,
            batch_units=16,
            tag=tag,
        )
        extra_cost = sw.usage.cost_usd
        extra_tokens = sw.usage.input_tokens
        extra_calls = sw.usage.snap_calls
        for v in sw.verdicts:
            key = f"{v.unit.file}::{v.unit.qualname}@{v.unit.start}"
            snap_scores[key] = v.score

    file_rank = {p: i for i, p in enumerate(top_paths)}
    ranked_units = sorted(
        all_units,
        key=lambda u: (
            -round(snap_scores.get(f"{u.file}::{u.qualname}@{u.start}", 0.0), 3),
            -lex_scores.get(f"{u.file}::{u.qualname}@{u.start}", 0.0),
            file_rank.get(u.file, 99),
            u.start,
        ),
    )

    budget_chars = int(budget_tokens * 3.5)
    used_chars = 0
    hydrated: list[tuple[FunctionUnit, float, str]] = []
    signatures: list[tuple[FunctionUnit, float, str]] = []
    has_high = any(snap_scores.get(f"{u.file}::{u.qualname}@{u.start}", 0.0) >= 0.15 for u in ranked_units)
    for u in ranked_units:
        key = f"{u.file}::{u.qualname}@{u.start}"
        sc = snap_scores.get(key, 0.0)
        lines = lines_map[u.file]
        # Skip score-0.00 functions from body hydration once we already have relevant hits (keep up to 3 fallback bodies otherwise).
        want_body = len(hydrated) < max_bodies and (sc >= 0.15 or (not has_high and len(hydrated) < 3))
        if want_body:
            body = _format_unit_body(lines, u)
            if hydrated and used_chars + len(body) > budget_chars:
                if len(signatures) < HYDRATE_MAX_SIGNATURES:
                    signatures.append((u, sc, _signature_at(lines, u.start, u.end)))
                continue
            hydrated.append((u, sc, body))
            used_chars += len(body)
        elif len(signatures) < HYDRATE_MAX_SIGNATURES and (sc >= 0.05 or len(signatures) < 6):
            signatures.append((u, sc, _signature_at(lines, u.start, u.end)))

    verifier = GroundingVerifier(root, extra_repos)
    rel_tests = verifier.related_tests(
        [u.qualname for u, _, _ in hydrated] or [u.qualname for u, _, _ in signatures[:6]],
        top_paths,
        limit=10,
    )

    out: list[str] = [res.to_markdown().rstrip()]
    if hydrated:
        out.append("\n## Top matched functions (verbatim from disk — edit directly without re-reading)\n")
        for u, sc, body in hydrated:
            out.append(f"### `{u.file}:{u.start}-{u.end}` `{u.qualname}` (score {sc:.2f})")
            out.append("```\n" + body + "\n```")
    if signatures:
        out.append("\n## Next-ranked functions in located files")
        for u, sc, sig in signatures:
            sig_s = f": `{sig}`" if sig else ""
            out.append(f"- `{u.file}:{u.start}-{u.end}` `{u.qualname}` (score {sc:.2f}){sig_s}")
    if rel_tests:
        out.append("\n## Existing tests to run")
        for t in rel_tests:
            out.append(f"- `{t}`")
    if hydrated:
        out.append(
            "\n_Workflow: inspect the hydrated functions above, edit directly (avoid re-reading lines already shown), "
            "and run the listed existing tests before finishing._"
        )
    text = "\n".join(out) + "\n"
    if len(text) > 28_000:
        text = text[:27_950].rsplit("\n", 1)[0] + "\n…[truncated]\n"
    stats = {
        "hydrate_s": round(time.perf_counter() - t0, 3),
        "hydrate_cost_usd": round(extra_cost, 6),
        "hydrate_snap_tokens": extra_tokens,
        "hydrate_snap_calls": extra_calls,
        "functions_ranked": len(selected_units),
        "bodies_hydrated": len(hydrated),
        "related_tests": len(rel_tests),
    }
    return text, stats


__all__ = ["hydrate_locate_for_agent"]
