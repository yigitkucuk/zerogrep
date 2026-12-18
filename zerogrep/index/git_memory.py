"""Lightweight Git repository memory: evolutionary co-change & similar past commits.

Grounded in "Improving Code Localization with Repository Memory" (arXiv:2510.01003, ICLR):
retrieving recent commit history strictly up to `ref` (default `HEAD`, or `base_commit` on
benchmarks — zero future leakage) recovers:
  1. Co-change partners: files that historically change together with the top seed files
     (skipping bulk formatting commits touching >30 files).
  2. Similar past commits: prior bug fixes / features whose subject overlaps the task,
     surfacing which modules historically owned that subsystem.
"""

from __future__ import annotations

import subprocess
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from zerogrep.index.lexical import terms


@dataclass(frozen=True)
class CommitSummary:
    short_hash: str
    subject: str
    files: tuple[str, ...]


def load_recent_commits(
    repo_path: Path,
    ref: str = "HEAD",
    *,
    max_commits: int = 500,
    max_files_per_commit: int = 30,
) -> list[CommitSummary]:
    """Read recent non-merge commits strictly reachable from `ref` (works on bare & working repos)."""
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotepath=off", "log", "--no-merges", f"-n{max_commits}",
             "--format=%x1e%h%x1f%s", "--name-only", ref],
            cwd=repo_path, capture_output=True, text=True, errors="replace", timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0 or not out.stdout:
        return []
    commits: list[CommitSummary] = []
    for rec in out.stdout.split("\x1e"):
        rec = rec.strip()
        if not rec:
            continue
        lines = rec.splitlines()
        head = lines[0]
        if "\x1f" not in head:
            continue
        h, subj = head.split("\x1f", 1)
        files = tuple(ln.strip() for ln in lines[1:] if ln.strip())
        if 1 <= len(files) <= max_files_per_commit:
            commits.append(CommitSummary(h.strip(), subj.strip(), files))
    return commits


def cochange_neighbors(
    commits: list[CommitSummary],
    seeds: Iterable[str],
    valid_paths: set[str],
    *,
    limit: int = 8,
    min_co: int = 2,
) -> list[tuple[str, float, int]]:
    """Return `(path, lift_score, co_count)` for files frequently edited alongside `seeds`."""
    seed_set = set(seeds)
    if not commits or not seed_set:
        return []
    n = len(commits)
    freq: Counter[str] = Counter()
    co: Counter[str] = Counter()
    for c in commits:
        fset = set(c.files)
        for f in fset:
            freq[f] += 1
        hits = len(fset & seed_set)
        if hits:
            weight = hits / (len(fset) ** 0.5)
            for f in fset:
                if f not in seed_set and f in valid_paths:
                    co[f] += weight
    scored: list[tuple[str, float, int]] = []
    for f, w in co.items():
        raw_co = sum(1 for c in commits if f in c.files and (set(c.files) & seed_set))
        if raw_co < min_co:
            continue
        # Penalize noisy ubiquitous files (e.g. CHANGELOG/pyproject) via inverse sqrt freq.
        score = w * ((n / max(1, freq[f])) ** 0.35)
        scored.append((f, round(score, 3), raw_co))
    scored.sort(key=lambda x: (-x[1], x[0]))
    return scored[:limit]


def similar_commits(
    commits: list[CommitSummary],
    task: str,
    valid_paths: set[str],
    *,
    limit: int = 5,
) -> list[tuple[CommitSummary, int]]:
    """Top past commits whose subject shares the most task terms."""
    q = set(terms(task))
    if not q or not commits:
        return []
    scored: list[tuple[int, int, CommitSummary]] = []
    for idx, c in enumerate(commits):
        overlap = len(q & set(terms(c.subject)))
        if overlap >= 2:
            live = tuple(f for f in c.files if f in valid_paths)
            if live:
                scored.append((overlap, -idx, CommitSummary(c.short_hash, c.subject, live)))
    scored.sort(reverse=True)
    return [(c, ov) for ov, _, c in scored[:limit]]


def render_repo_memory(
    commits: list[CommitSummary],
    seeds: Iterable[str],
    task: str,
    valid_paths: set[str],
    *,
    max_chars: int = 2_400,
) -> tuple[str, list[str]]:
    """Build a compact `<repo_memory>` block and return `(xml_text, cochange_paths)`."""
    co = cochange_neighbors(commits, seeds, valid_paths, limit=6)
    sim = similar_commits(commits, task, valid_paths, limit=5)
    if not co and not sim:
        return "", []
    parts = ["<repo_memory>\n"]
    if co:
        parts.append("Files frequently modified together with the top candidates:\n")
        for p, _, cnt in co:
            parts.append(f"- {p} (co-changed {cnt}x)\n")
    if sim:
        parts.append("Recent related commits:\n")
        for c, _ in sim:
            flist = ", ".join(c.files[:5]) + (f" (+{len(c.files) - 5})" if len(c.files) > 5 else "")
            parts.append(f"- {c.short_hash}: {c.subject[:120]} -> [{flist}]\n")
    parts.append("</repo_memory>\n")
    text = "".join(parts)
    if len(text) > max_chars:
        text = text[:max_chars - 20].rsplit("\n", 1)[0] + "\n</repo_memory>\n"
    return text, [p for p, _, _ in co]


__all__ = ["CommitSummary", "cochange_neighbors", "load_recent_commits", "render_repo_memory", "similar_commits"]
