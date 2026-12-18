"""GitHub ReviewBench (review-bench.ai, github.com/review-bench/ReviewBench, MIT): 219 PRs (25 test).

Zero-leak staging:
  - Reads ONLY `corpus/test/test.json` (25 PRs) or `corpus/manifest.json` (219 PRs).
  - Checks out each PR's exact frozen mirror `https://github.com/review-bench/<owner>_<repo>.git`
    at `head` (falling back to upstream `repo` URL if mirror lacks it) and computes the exact
    three-dot diff `git diff base...head`.
  - NEVER reads `golden/*.json` or `corpus/test/findings.json` during review generation.

ZeroGrep Repo-RAM pipeline:
  - Regime A (`whole_repo_ram`, repo <= 1.6M tok): packs 100% of the repo at `head` (1-based line
    numbers) + PR title/body + three-dot diff.
  - Regime B (`diff_plus_context`, repo > 1.6M tok): packs PR title/body + three-dot diff + full
    `head` contents of all modified files + cross-file `git grep` callers (up to 900K tok).
  - Pass 1: `k=3` parallel prefix-cached review rolls on Savant 1.4.
  - Pass 2: prefix-cached adversarial verification & dedup pass.
  - Writes exact `AGENT_CONTRACT.md` `findings.json` per PR (`pr`, `agent`, `findings`).

Scoring (`--judge claude-haiku-4-5|claude-opus-4-5-20251101|codex-default`):
  - Uses ReviewBench's verbatim file-scoped `MATCHER_SYSTEM_PROMPT` (`scripts/eval/matcher.ts`)
    and `scorer.ts` §7.1/§7.2 formulas:
      * Grounded Precision = matched_TP / matched_all, Grounded Recall = golden_TP_covered / golden_TP
      * Strict Precision (lower bound, unmatched = FP) = matched_TP / total_candidates
      * Optional `--classify-unmatched`: classifies unmatched candidates as TP/FP (augmented P/R/F1).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    REPO_ROOT,
    Checkpoint,
    envelope,
    log,
    require_key,
    write_result,
)

RB_REPO = CACHE_DIR / "eval_repos" / "ReviewBench"
RB_MANIFEST = RB_REPO / "corpus" / "manifest.json"
RB_TEST = RB_REPO / "corpus" / "test" / "test.json"
RB_GOLDEN = RB_REPO / "golden"
RB_CLONES = CACHE_DIR / "scratch" / "rb_clones"
RB_OUT_DIR = CACHE_DIR / "scratch" / "rb_findings"

WHOLE_REPO_BUDGET = 2_600_000
CONTEXT_BUDGET = 1_600_000
MAX_FILE_BYTES = 512_000
SKIP_DIRS = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "target", "__pycache__",
    ".next", ".nuxt", ".venv", "venv", ".gradle", ".idea", "coverage", ".nyc_output",
})
SKIP_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".woff", ".woff2", ".ttf",
    ".pdf", ".zip", ".tar", ".gz", ".jar", ".class", ".pyc", ".so", ".dylib", ".dll",
    ".exe", ".bin", ".wasm", ".lock", ".min.js", ".min.css", ".map", ".sqlite", ".db",
})

REVIEWBENCH_LEADERBOARD_REF = [
    {"rank": 1, "agent": "OhMyBug", "f1": 83.0, "precision": 92.0, "recall": 75.6},
    {"rank": 2, "agent": "intent-review-agent", "f1": 82.2, "precision": 92.0, "recall": 74.4},
    {"rank": 4, "agent": "Copilot code review · Max", "f1": 75.7, "precision": 96.8, "recall": 62.2},
    {"rank": 5, "agent": "Laude RevEngine · claude-opus-5.5", "f1": 73.3, "precision": 92.8, "recall": 60.6},
    {"rank": 6, "agent": "Copilot code review · Balanced", "f1": 72.7, "precision": 96.9, "recall": 58.2},
    {"rank": 7, "agent": "Codex · GPT-5.6 Sol · Max", "f1": 70.2, "precision": 96.3, "recall": 55.3},
    {"rank": 9, "agent": "Klaussy · claude-opus-5.5", "f1": 69.3, "precision": 93.3, "recall": 55.2},
]

# Verbatim MATCHER_SYSTEM_PROMPT from github.com/review-bench/ReviewBench scripts/eval/matcher.ts
MATCHER_SYSTEM_PROMPT = """You evaluate whether two sets of code review findings are about the same underlying issues.

All findings are assumed to be correct. A finding can sometimes describe multiple issues.

In your considerations you may consider things like (for each finding):
- What specific underlying issue does the finding describe.
- What would the simplest possible fix be. Ignore any suggestions in the finding, and only consider the underlying issue.
- Where should that fix be implemented. Are there multiple equivalent potential fixes.
- Are other locations relevant to this instance of the issue.

Two findings match if fixing one would fix (or substantially address) the other. They do NOT match if they happen to be at the same location but describe different issues.

Think carefully about the findings, and whether they are about the same underlying issue or not.

Your reply MUST be a single valid JSON object with the following structure:
{
  "reasoning": "A short explanation of your analysis of the findings and whether they match.",
  "candidateFindings": [
    { "index": 0, "matchedGoldenIndices": [1] },
    { "index": 1, "matchedGoldenIndices": [] }
  ]
}

Rules:
- "candidateFindings" must have one entry per candidate finding, in order, with 0-based indices.
- "matchedGoldenIndices" lists the 0-based golden finding indices this candidate is about the same underlying issue as. Empty array means no match.
- Output ONLY the JSON object. No markdown fences, no extra text."""

CLASSIFY_PROMPT = """You are an expert senior software engineer classifying a single unmatched AI code review finding on a pull request as a genuine true positive ("tp") or false positive ("fp").

- "tp": a real, actionable bug, security vulnerability, concurrency issue, data loss/corruption, broken contract/logic, resource leak, or genuine defect introduced/exposed by this PR (not already guarded).
- "fp": incorrect claim, misreads the code, speculative/hypothetical nit, pure style/formatting/naming preference, redundant comment, or pre-existing unrelated issue.

PR: {nwo}#{pr_number} — {title}
Diff excerpt:
{diff}

Finding ({file}:{start_line}-{end_line}):
{message}

Output ONLY a single JSON object: {{"tp_fp": "tp" | "fp", "reasoning": "one sentence"}}"""

REVIEW_SYSTEM = """You are a principal software engineer reviewing a real GitHub pull request before merge.

Report EVERY genuine, actionable bug or defect introduced or exposed by this PR:
- Correctness bugs (logic errors, inverted conditions, off-by-one, wrong variable/field, null/undefined/nil/index/key dereference, missing return, swallowed error, wrong edge-case handling, broken regex/SQL/query/timezone/encoding).
- Security vulnerabilities (auth/authz bypass, injection, XSS, SSRF, path traversal, weak crypto, secret leak, unsafe deserialization/eval, missing validation).
- Concurrency & resource bugs (race condition, TOCTOU, deadlock, unsynchronized shared state, stale cache, leak, missing cleanup/timeout).
- API / contract / type / data bugs (caller/callee mismatch, broken compatibility, wrong schema/serialization, silent truncation, partial-failure corruption).
- Real performance bugs (unbounded loop/allocation/query, N+1 on hot path, blocking async I/O).
- Concrete missing/broken tests or misleading docs ONLY when they miss a real broken edge case or contradict the code.

Strict rules:
- One entry per logical issue, spanning `start_line`..`end_line` in the file at HEAD (1-based).
- `file` must be repository-relative, forward slashes, no leading `./`.
- `message` must clearly state WHAT is wrong, WHY it fails (concrete input/scenario), and reference the exact symbol/line.
- NO style nits, formatting, praise, summaries, duplicate findings, or speculative "consider doing X" comments.
- If the PR is genuinely clean, return an empty `findings` list.

# Pace
Keep internal reasoning concise and decisive. Inspect each changed file once, verify the concrete failure trigger against the code above, and emit JSON promptly — do not spend tens of thousands of tokens proving a clean PR has no bugs."""

VERIFY_PROMPT = """Review the candidate findings below (annotated with `votes` / `of_rolls` from independent passes over the EXACT SAME PR and repository above).
1. Check every finding against the exact diff and HEAD file lines above.
2. DROP false positives (wrong claim, already guarded, style nit, speculative fluff, unrelated untouched code).
3. Require stronger direct proof for solo (`votes=1`) findings; treat `votes >= 2` as strong corroboration (still drop if actually false).
4. MERGE duplicate findings pointing to the same underlying issue into one crisp, accurate finding with exact `file`, `start_line`, `end_line`.
5. Assign `confidence`: `"high"`, `"medium"`, or `"low"`.

# Pace
Verify concisely and emit JSON promptly once the verdict is clear.

Candidates JSON:
{candidates}"""

EXHAUSTIVE_SYSTEM = """You are a principal software engineer performing a thorough, line-by-line review of a real GitHub pull request before merge.

You will be given the repository at HEAD (plus the PR body and diff) and asked to inspect a SPECIFIC subset of changed files.
Report EVERY genuine, actionable issue introduced or exposed in those target files across ALL 9 review categories — including real `low`- and `medium`-severity issues, not only critical bugs:
1. `correctness`: logic errors, inverted conditions, off-by-one, wrong variable/field, null/undefined/nil/index/key dereference, missing return, wrong edge-case/empty/boundary handling, broken regex/SQL/query/timezone/encoding/parsing, state drift.
2. `reliability`: swallowed/ignored errors, missing error propagation or validation, race conditions, TOCTOU, deadlock, unsynchronized shared state, stale cache, resource/handle/listener leaks, missing cleanup/timeout/retry bounds, partial-failure corruption.
3. `security`: auth/authz bypass, injection, XSS, SSRF, path traversal, weak crypto, secret/PII leak, unsafe deserialization/eval, missing input/output sanitization or rate/size limits.
4. `api_architecture`: caller/callee signature or contract mismatch (check callers across the full repository above!), broken backwards compatibility, wrong schema/serialization/status code, inconsistent conventions/invariants, leaky abstractions.
5. `performance`: unbounded loop/allocation/query/recursion, N+1 queries, unnecessary repeated work or blocking I/O on hot paths, missing pagination/streaming.
6. `maintainability`: dead/unreachable code, duplicated logic that can drift, fragile coupling, shadowed/unused variables, magic literals duplicating constants, misleading names that contradict behavior, incomplete cleanup/refactors.
7. `testing`: missing test coverage for a new branch/error path/edge case introduced by the PR, weak/tautological assertions, flaky/order-dependent/time-dependent tests, mocks hiding the behavior under test, broken fixtures.
8. `documentation`: inaccurate/stale comments, docstrings, type annotations, README/CHANGELOG/CLI help text, or error messages that contradict the code or omit changed behavior.
9. `accessibility`: missing/wrong ARIA attributes, labels, alt text, keyboard navigation, focus management, or semantic HTML in UI changes.

Strict accuracy rules:
- Inspect EVERY hunk of each assigned target file carefully against the full HEAD repository above.
- One entry per distinct logical issue, spanning `start_line`..`end_line` in the file at HEAD (1-based).
- `file` must be repository-relative, forward slashes, no leading `./`, and should be one of the assigned target files (or a directly broken caller in the PR).
- `message` must concisely state WHAT is wrong, WHY it matters (concrete input, caller, or scenario), and reference the exact symbol/line.
- Do NOT invent code, misread the diff, report pure whitespace/formatting preferences, praise, summaries, duplicate findings, or issues already explicitly guarded/handled in the code above.
- If a target file batch is genuinely clean, return an empty `findings` list.

# Pace
Keep internal reasoning concise and methodical: walk each assigned target file hunk by hunk once, verify every candidate against the actual HEAD code above, and emit JSON promptly."""

EXHAUSTIVE_VERIFY_PROMPT = """Verify the candidate code review findings below (annotated with `votes` / `of_rolls` from focused passes over the EXACT SAME PR and repository above).
1. Check every single finding directly against the exact diff and HEAD file lines above.
2. DROP ONLY findings that are factually wrong, misread the code, are already guarded/handled in the shown code, are pure formatting/whitespace, or are about untouched unrelated code.
3. KEEP EVERY genuine, factually accurate issue — INCLUDING valid `low`- and `medium`-severity issues (correctness, reliability, security, api_architecture, performance, maintainability, testing, documentation, accessibility). Do NOT discard valid solo (`votes=1`) findings just for having 1 vote or low severity if the code directly confirms them.
4. MERGE duplicate findings describing the same underlying issue into one crisp, accurate finding with exact `file`, `start_line`, `end_line`.
5. Set `confidence`: `"high"` (100% directly proven), `"medium"` (solid real issue with minor context assumption), or `"low"` (subtle/minor but still factually grounded).

# Pace
Verify each candidate once concisely and emit JSON promptly.

Candidates JSON:
{candidates}"""

RB_SCHEMA: tuple[str, dict[str, Any]] = (
    "rb_findings",
    {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                        "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                        "category": {"type": "string"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "message": {"type": "string"},
                    },
                    "required": ["file", "start_line", "end_line", "severity", "category", "confidence", "message"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["findings"],
        "additionalProperties": False,
    },
)


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout, check=check)


def pr_key(entry: dict[str, Any]) -> str:
    nwo = str(entry["nwo"]).replace("/", "_")
    return f"{nwo}_{entry['pr_number']}-{str(entry['head'])[:8]}"


def checkout_pr(entry: dict[str, Any]) -> tuple[Path, str, list[str]]:
    """Clone/checkout frozen ReviewBench mirror at `head`, returning (repo_dir, diff_patch, changed_files)."""
    nwo = str(entry["nwo"])
    base = str(entry["base"])
    head = str(entry["head"])
    mirror_name = nwo.replace("/", "_")
    mirror_url = f"https://github.com/review-bench/{mirror_name}.git"
    upstream_url = str(entry["repo"]).rstrip("/") + ".git"
    dst = RB_CLONES / pr_key(entry)
    marker = dst / ".rb_checked_out_v1"

    if not marker.exists():
        if dst.exists():
            shutil.rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = RB_CLONES / f".tmp_{pr_key(entry)}_{os.getpid()}"
        if tmp.exists():
            shutil.rmtree(tmp)
        ok = False
        for url in (mirror_url, upstream_url):
            r = _run(["git", "clone", "--quiet", "--no-checkout", "--filter=blob:none", url, str(tmp)], check=False, timeout=600)
            if r.returncode != 0:
                if tmp.exists():
                    shutil.rmtree(tmp)
                continue
            r2 = _run(["git", "checkout", "--quiet", head], cwd=tmp, check=False, timeout=300)
            if r2.returncode != 0:
                _run(["git", "fetch", "--quiet", "--depth", "1", "origin", head], cwd=tmp, check=False, timeout=300)
                r2 = _run(["git", "checkout", "--quiet", head], cwd=tmp, check=False, timeout=300)
            if r2.returncode == 0:
                # Ensure base is reachable for three-dot diff
                if _run(["git", "cat-file", "-e", f"{base}^{{commit}}"], cwd=tmp, check=False).returncode != 0:
                    _run(["git", "fetch", "--quiet", "--depth", "1", "origin", base], cwd=tmp, check=False, timeout=300)
                ok = True
                break
            shutil.rmtree(tmp)
        if not ok:
            raise RuntimeError(f"Failed to checkout {nwo}#{entry['pr_number']} @ {head[:8]}")
        (tmp / ".rb_checked_out_v1").write_text(f"{base}\n{head}\n")
        tmp.rename(dst)

    diff = _run(["git", "-c", "core.quotepath=off", "diff", f"{base}...{head}"], cwd=dst, check=False, timeout=120).stdout
    if not diff:
        diff = _run(["git", "-c", "core.quotepath=off", "diff", base, head], cwd=dst, check=False, timeout=120).stdout
    names = _run(["git", "-c", "core.quotepath=off", "diff", "--name-only", f"{base}...{head}"], cwd=dst, check=False, timeout=60).stdout
    if not names:
        names = _run(["git", "-c", "core.quotepath=off", "diff", "--name-only", base, head], cwd=dst, check=False, timeout=60).stdout
    changed = [ln.strip() for ln in names.splitlines() if ln.strip()]
    return dst, diff, changed


def _number(rel: str, text: str) -> str:
    lines = text.splitlines()
    w = max(3, len(str(len(lines))))
    body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
    return f'<file path="{rel}" lines="{len(lines)}">\n{body}\n</file>'


_IDENT_RE = re.compile(r"^[+-]\s*(?:async\s+)?(?:def|func|function|fn|class|interface|type|export)\s+(?:[\w<>[\]*&]+\s+)*([A-Za-z_][A-Za-z0-9_]{3,})", re.MULTILINE)


def pack_pr_repo(entry: dict[str, Any], repo_dir: Path, diff: str, changed: list[str]) -> tuple[str, str, int]:
    from zerogrep.packer.canonical import DATA_EXTS, MANIFEST_NAMES
    from zerogrep.packer.secrets import decode_text, redact_secrets, skip_reason_for_path

    diff_cap = diff[:600_000] + (f"\n... [diff truncated {len(diff) - 600_000} chars]" if len(diff) > 600_000 else "")
    header = (
        f"Repository: {entry['nwo']} ({entry.get('language', '')})\n"
        f"PR #{entry['pr_number']}: {entry.get('title', '')}\n"
        f"Base: {entry['base']}  Head: {entry['head']}\n"
        f"<pr_body>\n{str(entry.get('body') or '')[:6000]}\n</pr_body>\n\n"
        f"<pr_diff>\n{diff_cap}\n</pr_diff>"
    )
    hdr_tok = len(header) // 4 + 64

    # Walk repo to decide whole_repo_ram vs diff_plus_context.
    # Don't trust GitHub's `repo_size_kb` (includes .git history & binary assets — e.g. a 628MB repo can be 940K tok of source).
    if True:
        entries: list[tuple[str, str, int]] = []
        tot_tok = 0
        for dp, dn, fn in os.walk(repo_dir):
            dn[:] = sorted(d for d in dn if d not in SKIP_DIRS and not d.startswith(".git"))
            for f in sorted(fn):
                if f == ".rb_checked_out_v1":
                    continue
                full = Path(dp) / f
                if full.is_symlink():
                    continue
                rel = full.relative_to(repo_dir).as_posix()
                low = rel.lower()
                if any(low.endswith(ext) for ext in SKIP_EXTS) or skip_reason_for_path(rel) is not None:
                    continue
                try:
                    raw = full.read_bytes()
                except OSError:
                    continue
                if not raw or len(raw) > MAX_FILE_BYTES:
                    continue
                if full.suffix.lower() in DATA_EXTS and full.name not in MANIFEST_NAMES and len(raw) > 32_768:
                    continue
                if b"\x00" in raw[:4096]:
                    continue
                text, _ = decode_text(raw)
                if not text:
                    continue
                text, _ = redact_secrets(text)
                blk = _number(rel, text)
                btok = len(blk) // 4 + 16
                entries.append((rel, blk, btok))
                tot_tok += btok
                if tot_tok > WHOLE_REPO_BUDGET - hdr_tok:
                    break
            if tot_tok > WHOLE_REPO_BUDGET - hdr_tok:
                break
        if tot_tok <= WHOLE_REPO_BUDGET - hdr_tok and entries:
            # Canonical repo prefix first for KV-cache reuse across PRs; PR body + diff at tail for recency.
            entries.sort(key=lambda x: x[0])
            body = "<repository_head mode=\"whole_repo_ram\">\n" + "\n".join(x[1] for x in entries) + "\n</repository_head>\n\n" + header
            return body, "whole_repo_ram", len(body) // 4 + 64

    # Fallback: full HEAD changed files + cross-file callers
    blocks: list[str] = []
    used = hdr_tok
    for rel in changed[:40]:
        full = repo_dir / rel
        if not full.is_file() or full.is_symlink():
            continue
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if not raw or len(raw) > MAX_FILE_BYTES or b"\x00" in raw[:4096]:
            continue
        text, _ = decode_text(raw)
        if not text:
            continue
        text, _ = redact_secrets(text)
        blk = _number(rel, text)
        btok = len(blk) // 4 + 16
        if used + btok <= CONTEXT_BUDGET:
            blocks.append(blk)
            used += btok

    syms = []
    seen: set[str] = set()
    for m in _IDENT_RE.finditer(diff_cap):
        s = m.group(1)
        if s not in seen and len(s) >= 4:
            seen.add(s)
            syms.append(s)
        if len(syms) >= 12:
            break
    caller_blocks: list[str] = []
    for sym in syms[:10]:
        gr = _run(["git", "grep", "-n", "-F", "-I", "-C", "1", sym, "--", ".", ":(exclude)*node_modules*"], cwd=repo_dir, check=False, timeout=20)
        if gr.returncode == 0 and gr.stdout:
            chunk = f"--- callers of `{sym}` ---\n" + "\n".join(gr.stdout.splitlines()[:40])
            ctok = len(chunk) // 4 + 16
            if used + ctok <= CONTEXT_BUDGET:
                caller_blocks.append(chunk)
                used += ctok

    parts = ["<changed_files_head>\n" + "\n".join(blocks) + "\n</changed_files_head>"]
    if caller_blocks:
        parts.append("<cross_file_callers>\n" + "\n".join(caller_blocks) + "\n</cross_file_callers>")
    parts.append(header)
    body = "\n\n".join(parts)
    return body, "diff_plus_context", len(body) // 4 + 64


def _make_changed_batches(
    diff: str,
    changed: list[str],
    *,
    batch_files: int = 4,
    batch_chars: int = 18_000,
    max_batches: int = 12,
) -> list[list[str]]:
    """Group changed files into focused diff-sized batches for prefix-cached exhaustive review."""
    diff_sizes: dict[str, int] = {}
    for chunk in re.split(r"(?=^diff --git )", diff, flags=re.MULTILINE):
        m = re.match(r"^diff --git a/(.+?) b/(.+?)\s*$", chunk.splitlines()[0]) if chunk.strip() else None
        if m:
            diff_sizes[m.group(2).strip()] = len(chunk)
    filtered = [
        p for p in dict.fromkeys(changed)
        if not any(p.lower().endswith(ext) for ext in SKIP_EXTS)
    ]
    if not filtered:
        return []
    # Sort code files with actual diff hunks first; keep determinism via path tie-break.
    doc_exts = (".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml")
    filtered.sort(key=lambda p: (1 if p.lower().endswith(doc_exts) else 0, -diff_sizes.get(p, 0), p))
    batches: list[list[str]] = []
    cur: list[str] = []
    cur_chars = 0
    for p in filtered:
        sz = max(500, diff_sizes.get(p, 1000))
        if cur and (len(cur) >= max(1, batch_files) or cur_chars + sz > max(2_000, batch_chars)):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(p)
        cur_chars += sz
    if cur:
        batches.append(cur)
    if max_batches > 0 and len(batches) > max_batches:
        # Never silently drop changed files on huge PRs: keep batches <= 24 files by expanding
        # the batch cap automatically when `len(filtered) > max_batches * 24`.
        eff_mb = max(max_batches, (len(filtered) + 23) // 24)
        head = batches[:eff_mb]
        for i, extra in enumerate(batches[eff_mb:]):
            head[i % eff_mb].extend(extra)
        batches = head
    return batches


def review_pr(
    savant: Any,
    entry: dict[str, Any],
    *,
    samples: int,
    effort: str,
    verify: bool,
    min_confidence: str,
    keep_clone: bool,
    exhaustive: bool = False,
    batch_files: int = 4,
    max_batches: int = 12,
    batch_workers: int = 3,
    batch_ck: Checkpoint | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    pk = pr_key(entry)
    repo_dir, diff, changed = checkout_pr(entry)
    try:
        from zerogrep.clients.savant import SavantUsage
        from zerogrep.tools.ensemble import (
            acc_usage,
            annotate_votes,
            dedup_union_findings,
            run_prefix_cached_rolls,
            verify_with_fallback,
        )

        pack, mode, est_tok = pack_pr_repo(entry, repo_dir, diff, changed)
        sys_prompt = EXHAUSTIVE_SYSTEM if exhaustive else REVIEW_SYSTEM
        ver_prompt = EXHAUSTIVE_VERIFY_PROMPT if exhaustive else VERIFY_PROMPT
        base_msgs = [{"role": "system", "content": sys_prompt}, {"role": "user", "content": pack}]
        cache_key = f"zg:rb:{'ex:' if exhaustive else ''}{hashlib.sha256(pack.encode('utf-8')).hexdigest()[:20]}"
        usage = SavantUsage()
        cost = 0.0
        errors: list[str] = []
        rolls: list[list[dict[str, Any]]] = []
        n_batches = 1

        if exhaustive:
            batches = _make_changed_batches(diff, changed, batch_files=batch_files, max_batches=max_batches)
            if not batches:
                batches = [changed] if changed else [[]]
            n_batches = len(batches)

            def _run_batch(bi_files: tuple[int, list[str]]) -> tuple[list[list[dict[str, Any]]], Any, float, list[str]]:
                bi, bfiles = bi_files
                bkey = f"{pk}:b{bi}"
                if batch_ck is not None:
                    cached = batch_ck.get(bkey)
                    if cached is not None and isinstance(cached.get("rolls"), list) and cached["rolls"]:
                        return (
                            cached["rolls"],
                            SavantUsage(
                                prompt_tokens=int(cached.get("in", 0)),
                                cached_tokens=int(cached.get("cached", 0)),
                            ),
                            float(cached.get("cost", 0.0)),
                            [],
                        )
                flist = "\n".join(f"- `{p}`" for p in bfiles)
                ask = (
                    f"Batch {bi + 1}/{n_batches}. Review ONLY these changed file(s) thoroughly against the full "
                    f"repository and PR diff above:\n{flist}\n\n"
                    "Walk every hunk of each listed file and return JSON with EVERY genuine, actionable issue "
                    "(high, medium, or low severity across all 9 categories) in these files — or an empty list if clean."
                )
                ens_b = run_prefix_cached_rolls(
                    savant, base_msgs, ask, RB_SCHEMA,
                    est_tokens=est_tok + 400, samples=max(1, samples), effort=effort,
                    tag_prefix=f"rb:{pk[:12]}:b{bi}", prompt_cache_key=cache_key,
                    target_valid=(samples - 1) if samples >= 5 else None,
                )
                brolls = [list((p or {}).get("findings") or []) for p in ens_b.parsed_rolls]
                if batch_ck is not None and brolls:
                    batch_ck.put(bkey, {
                        "rolls": brolls,
                        "in": int(getattr(ens_b.usage, "prompt_tokens", 0) or 0),
                        "cached": int(getattr(ens_b.usage, "cached_tokens", 0) or 0),
                        "cost": float(ens_b.cost_usd or 0.0),
                    })
                return brolls, ens_b.usage, ens_b.cost_usd, list(ens_b.errors)

            # Warm the repo KV prefix with batch 0 first so remaining batches hit ~99% cache.
            b0_rolls, b0_u, b0_c, b0_e = _run_batch((0, batches[0]))
            rolls.extend(b0_rolls)
            acc_usage(usage, b0_u)
            cost += b0_c
            errors.extend(b0_e)
            if n_batches > 1:
                with ThreadPoolExecutor(max_workers=max(1, min(batch_workers, n_batches - 1))) as bex:
                    for b_rolls, b_u, b_c, b_e in bex.map(_run_batch, [(i, batches[i]) for i in range(1, n_batches)]):
                        rolls.extend(b_rolls)
                        acc_usage(usage, b_u)
                        cost += b_c
                        errors.extend(b_e)
        else:
            ask = "Review the pull request above and return JSON with all genuine, actionable issues (or empty list if clean)."
            ens = run_prefix_cached_rolls(
                savant, base_msgs, ask, RB_SCHEMA,
                est_tokens=est_tok, samples=max(1, samples), effort=effort,
                tag_prefix=f"rb:{pk[:14]}", prompt_cache_key=cache_key,
                target_valid=(samples - 1) if samples >= 5 else None,
            )
            rolls = [list((p or {}).get("findings") or []) for p in ens.parsed_rolls]
            usage = ens.usage
            cost = ens.cost_usd
            errors = list(ens.errors)

        if not rolls:
            return {"pr_key": pk, "mode": mode, "est_tokens": est_tok, "findings": [], "cost_usd": round(cost, 6), "latency_s": round(time.perf_counter() - t0, 2), "error": "; ".join(errors[:2])}

        all_raw = [f for fs in rolls for f in fs]
        if verify and all_raw:
            annotated = annotate_votes(rolls, line_bucket=3)
            if exhaustive:
                annotated.sort(key=lambda r: (str(r.get("file", "")), int(r.get("start_line") or 0), -int(r.get("votes", 1))))
            # Chunk verification when exhaustive mode yields many candidates so output never truncates.
            chunk_sz = 60 if exhaustive else max(1, len(annotated))
            verified_all: list[dict[str, Any]] = []
            ver_ok = False
            for ci in range(0, len(annotated), chunk_sz):
                chunk = annotated[ci : ci + chunk_sz]
                vcontent = ver_prompt.format(candidates=json.dumps(chunk, indent=1))
                vparsed, vu, vc, ve = verify_with_fallback(
                    savant, base_msgs, vcontent, RB_SCHEMA,
                    est_tokens=est_tok, effort="high" if effort != "low" else "low",
                    tag=f"rb:{pk[:14]}:ver{ci // chunk_sz if exhaustive else ''}", prompt_cache_key=cache_key,
                )
                acc_usage(usage, vu)
                cost += vc
                errors.extend(ve)
                if vparsed is not None and isinstance(vparsed.get("findings"), list):
                    verified_all.extend(vparsed["findings"])
                    ver_ok = True
                else:
                    verified_all.extend(dedup_union_findings([chunk], line_bucket=3, min_votes=1))
            if ver_ok:
                final = verified_all
            else:
                final = dedup_union_findings(rolls, line_bucket=3, min_votes=2 if (not exhaustive and len(rolls) >= 3) else 1)
        else:
            final = dedup_union_findings(rolls, line_bucket=3, min_votes=1) if len(rolls) > 1 else rolls[0]
        in_tok = usage.prompt_tokens
        ca_tok = usage.cached_tokens

        cr = {"high": 0, "medium": 1, "low": 2}
        kept = [f for f in final if cr.get(str(f.get("confidence", "low")), 2) <= cr[min_confidence]]
        return {
            "pr_key": pk, "nwo": entry["nwo"], "pr_number": entry["pr_number"],
            "mode": mode, "exhaustive": exhaustive, "n_batches": n_batches,
            "est_tokens": est_tok, "raw_candidates": len(all_raw),
            "findings": kept, "cached_share": round(ca_tok / in_tok, 4) if in_tok else None,
            "cost_usd": round(cost, 6), "latency_s": round(time.perf_counter() - t0, 2),
            "diff_excerpt": diff[:16_000], "error": None,
        }
    finally:
        if not keep_clone and repo_dir.exists():
            shutil.rmtree(repo_dir, ignore_errors=True)


def _call_cli_json(model: str, system: str, user: str) -> dict[str, Any] | None:
    prompt = f"{system}\n\n{user}" if system else user
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    for attempt in range(3):
        try:
            if model.startswith("claude"):
                r = subprocess.run(
                    [
                        "claude", "-p", "--model", model, "--output-format", "text",
                        "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                        "--setting-sources", "", "--no-session-persistence", "--disable-slash-commands",
                        "--system-prompt", "Respond with ONLY the requested JSON object.",
                    ],
                    input=prompt, cwd="/tmp", env=env, capture_output=True, text=True, timeout=300, check=False,
                )
            else:
                cmd = ["npx", "-y", "@openai/codex", "exec", "--skip-git-repo-check"]
                if model and model != "codex-default":
                    cmd.extend(["-m", model])
                cmd.append("-")
                r = subprocess.run(cmd, input=prompt, cwd="/tmp", env=env, capture_output=True, text=True, timeout=300, check=False)
        except subprocess.TimeoutExpired:
            log(f"  [judge timeout attempt={attempt + 1} chars={len(prompt)}]")
            time.sleep(3.0)
            continue
        if r.returncode != 0:
            if attempt < 2:
                time.sleep(2.0)
                continue
            return None
        s = (r.stdout or "").strip()
        if "```" in s:
            m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, re.I)
            if m:
                s = m.group(1).strip()
        dec = json.JSONDecoder()
        for i, ch in enumerate(s):
            if ch == "{":
                try:
                    obj, _ = dec.raw_decode(s, i)
                    if isinstance(obj, dict):
                        return obj
                except ValueError:
                    continue
        if attempt == 0:
            time.sleep(1.0)
    return None


def score_reviewbench(
    judge_model: str,
    entries: list[dict[str, Any]],
    preds: dict[str, dict[str, Any]],
    *,
    workers: int,
    fp: str,
    classify_unmatched: bool,
) -> dict[str, Any]:
    safe_j = re.sub(r"[^a-zA-Z0-9._-]+", "_", judge_model)
    ck = Checkpoint(f"rb_judge_{fp}_{safe_j}", resume=True)

    # Load golden files (ONLY inside scorer, never during review)
    gold_by_key: dict[str, list[dict[str, Any]]] = {}
    for gf in RB_GOLDEN.glob("*.json"):
        d = json.loads(gf.read_text("utf-8"))
        gold_by_key[str(d["pr_key"])] = d.get("findings") or []

    # File-scoped matching jobs
    match_jobs: list[tuple[str, str, str, list[tuple[int, dict[str, Any]]], list[tuple[int, dict[str, Any]]]]] = []
    for e in entries:
        pk = pr_key(e)
        rec = preds.get(pk)
        if not rec or rec.get("error"):
            continue
        cands = rec.get("findings") or []
        golds = gold_by_key.get(pk, [])
        c_by_f: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        g_by_f: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for i, f in enumerate(cands):
            c_by_f.setdefault(str(f.get("file", "")).lstrip("./"), []).append((i, f))
        for i, g in enumerate(golds):
            g_by_f.setdefault(str(g.get("file", "")).lstrip("./"), []).append((i, g))
        for fpath, clist in c_by_f.items():
            glist = g_by_f.get(fpath)
            if not glist:
                continue
            jk = f"m:{pk}:{fpath}"
            if ck.get(jk) is None:
                match_jobs.append((jk, pk, fpath, clist, glist))

    if match_jobs:
        log(f"[rb-judge:{judge_model}] matching {len(match_jobs)} (pr, file) pairs with workers={workers}")
        def _do_m(job: tuple[str, str, str, list[tuple[int, dict[str, Any]]], list[tuple[int, dict[str, Any]]]]) -> None:
            jk, _, fpath, clist, glist = job
            ctxt = "\n".join(f"[{i}] {fpath}:{f['start_line']}-{f['end_line']}: {f['message']}" for i, (_, f) in enumerate(clist))
            gtxt = "\n".join(f"[{i}] {fpath}:{g['start_line']}-{g['end_line']}: {g['message']}" for i, (_, g) in enumerate(glist))
            user = f"## Candidate findings\n{ctxt}\n\n## Golden findings\n{gtxt}"
            res = _call_cli_json(judge_model, MATCHER_SYSTEM_PROMPT, user)
            if res is not None:
                ck.put(jk, res)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(_do_m, match_jobs))

    # Optional unmatched candidate TP/FP classification (§7.2 augmented precision/recall)
    tot_gtp = tot_gtp_cov = tot_cand = tot_m = tot_mtp = tot_utp = tot_ufp = 0
    cls_jobs: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []
    matched_maps: dict[str, dict[int, int]] = {}
    covered_maps: dict[str, set[int]] = {}
    for e in entries:
        pk = pr_key(e)
        rec = preds.get(pk)
        if not rec or rec.get("error"):
            continue
        cands = rec.get("findings") or []
        golds = gold_by_key.get(pk, [])
        c_by_f: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        g_by_f: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for i, f in enumerate(cands):
            c_by_f.setdefault(str(f.get("file", "")).lstrip("./"), []).append((i, f))
        for i, g in enumerate(golds):
            g_by_f.setdefault(str(g.get("file", "")).lstrip("./"), []).append((i, g))
        mmap: dict[int, int] = {}
        cov: set[int] = set()
        for fpath, clist in c_by_f.items():
            glist = g_by_f.get(fpath)
            if not glist:
                continue
            res = ck.get(f"m:{pk}:{fpath}") or {}
            for item in res.get("candidateFindings") or []:
                li = int(item.get("index", -1))
                gis = [int(x) for x in (item.get("matchedGoldenIndices") or []) if 0 <= int(x) < len(glist)]
                if 0 <= li < len(clist) and gis:
                    ci = clist[li][0]
                    for lg in gis:
                        cov.add(glist[lg][0])
                    mmap[ci] = glist[gis[0]][0]
        matched_maps[pk] = mmap
        covered_maps[pk] = cov
        if classify_unmatched:
            for ci, f in enumerate(cands):
                if ci in mmap:
                    continue
                ckey = f"c:{pk}:{ci}"
                if ck.get(ckey) is None:
                    cls_jobs.append((ckey, e, f, rec.get("diff_excerpt", "")))

    if cls_jobs:
        log(f"[rb-judge:{judge_model}] classifying {len(cls_jobs)} unmatched findings with workers={workers}")
        def _do_c(job: tuple[str, dict[str, Any], dict[str, Any], str]) -> None:
            ckey, e, f, diff_ex = job
            p = CLASSIFY_PROMPT.format(
                nwo=e["nwo"], pr_number=e["pr_number"], title=e.get("title", ""),
                diff=diff_ex, file=f["file"], start_line=f["start_line"], end_line=f["end_line"], message=f["message"],
            )
            res = _call_cli_json(judge_model, "", p)
            if res is not None:
                ck.put(ckey, res)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(_do_c, cls_jobs))

    for e in entries:
        pk = pr_key(e)
        rec = preds.get(pk)
        if not rec or rec.get("error"):
            continue
        cands = rec.get("findings") or []
        golds = gold_by_key.get(pk, [])
        gtp_idx = {i for i, g in enumerate(golds) if g.get("tp_fp") == "tp"}
        mmap = matched_maps[pk]
        cov = covered_maps[pk]
        tot_gtp += len(gtp_idx)
        tot_gtp_cov += sum(1 for gi in cov if gi in gtp_idx)
        tot_cand += len(cands)
        tot_m += len(mmap)
        tot_mtp += sum(1 for gi in mmap.values() if gi in gtp_idx)
        for ci in range(len(cands)):
            if ci in mmap:
                continue
            if classify_unmatched and (ck.get(f"c:{pk}:{ci}") or {}).get("tp_fp") == "tp":
                tot_utp += 1
            else:
                tot_ufp += 1

    gp = tot_mtp / tot_m if tot_m else 0.0
    gr = tot_gtp_cov / tot_gtp if tot_gtp else 0.0
    gf1 = 2 * gp * gr / (gp + gr) if (gp + gr) else 0.0
    sp = tot_mtp / tot_cand if tot_cand else 0.0
    sf1 = 2 * sp * gr / (sp + gr) if (sp + gr) else 0.0
    ap = (tot_mtp + tot_utp) / tot_cand if tot_cand else 0.0
    ar = (tot_gtp_cov + tot_utp) / (tot_gtp + tot_utp) if (tot_gtp + tot_utp) else 0.0
    af1 = 2 * ap * ar / (ap + ar) if (ap + ar) else 0.0

    # Severity-stratified grounded metrics matching ReviewBench METHODOLOGY.md §7.3 & scorer.ts
    # (the default leaderboard view ranks by grounded F1 on `high`-severity findings).
    by_severity: dict[str, dict[str, Any]] = {}
    for sname, allowed in (
        ("high", {"high"}),
        ("medium", {"medium"}),
        ("high_medium", {"high", "medium"}),
        ("low", {"low"}),
    ):
        s_gtp = s_cov = s_m = s_mtp = 0
        for e in entries:
            pk = pr_key(e)
            rec = preds.get(pk)
            if not rec or rec.get("error"):
                continue
            golds = gold_by_key.get(pk, [])
            mmap = matched_maps[pk]
            cov = covered_maps[pk]
            for gi, g in enumerate(golds):
                if str(g.get("severity", "")).lower() in allowed and g.get("tp_fp") == "tp":
                    s_gtp += 1
                    if gi in cov:
                        s_cov += 1
            for gi in mmap.values():
                if str(golds[gi].get("severity", "")).lower() in allowed:
                    s_m += 1
                    if golds[gi].get("tp_fp") == "tp":
                        s_mtp += 1
        sgp = s_mtp / s_m if s_m else 0.0
        sgr = s_cov / s_gtp if s_gtp else 0.0
        sgf1 = 2 * sgp * sgr / (sgp + sgr) if (sgp + sgr) else 0.0
        by_severity[sname] = {
            "golden_tp": s_gtp, "golden_tp_covered": s_cov,
            "matched": s_m, "matched_tp": s_mtp,
            "grounded_precision": round(sgp, 4),
            "grounded_recall": round(sgr, 4),
            "grounded_f1": round(sgf1, 4),
        }

    return {
        "golden_tp": tot_gtp, "golden_tp_covered": tot_gtp_cov,
        "candidates": tot_cand, "matched": tot_m, "matched_tp": tot_mtp,
        "unmatched_tp": tot_utp, "unmatched_fp": tot_ufp,
        "grounded_precision": round(gp, 4), "grounded_recall": round(gr, 4), "grounded_f1": round(gf1, 4),
        "strict_precision": round(sp, 4), "strict_f1": round(sf1, 4),
        "augmented_precision": round(ap, 4) if classify_unmatched else None,
        "augmented_recall": round(ar, 4) if classify_unmatched else None,
        "augmented_f1": round(af1, 4) if classify_unmatched else None,
        "by_severity": by_severity,
    }


def fingerprint(
    samples: int,
    effort: str,
    verify: bool,
    min_confidence: str,
    *,
    exhaustive: bool = False,
    batch_files: int = 4,
    max_batches: int = 12,
) -> str:
    payload: list[Any] = [REVIEW_SYSTEM, VERIFY_PROMPT, samples, effort, verify, min_confidence, "rb-v2"]
    if exhaustive:
        payload = [EXHAUSTIVE_SYSTEM, EXHAUSTIVE_VERIFY_PROMPT, samples, effort, verify, min_confidence, batch_files, max_batches, "rb-v3-exh"]
    h = hashlib.sha256(json.dumps(payload).encode())
    return h.hexdigest()[:10]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="test", choices=["test", "all"], help="test=25 PRs, all=219 PRs.")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--min-confidence", default="medium", choices=["high", "medium", "low"])
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--exhaustive", action="store_true", help="rb-v3: per-file-batch exhaustive review over cached repo prefix (all 9 categories, all severities).")
    ap.add_argument("--batch-files", type=int, default=4, help="Max changed files per batch in --exhaustive mode.")
    ap.add_argument("--max-batches", type=int, default=12, help="Max batches per PR in --exhaustive mode.")
    ap.add_argument("--batch-workers", type=int, default=3, help="Concurrent batches per PR after warming KV prefix.")
    ap.add_argument("--keep-clones", action="store_true")
    ap.add_argument("--judge", default="", help="Judge model (e.g. claude-haiku-4-5 or claude-opus-4-5-20251101 or codex-default).")
    ap.add_argument("--judge-only", action="store_true", help="Never call Savant; only judge already-checkpointed PRs.")
    ap.add_argument("--judge-workers", type=int, default=6)
    ap.add_argument("--classify-unmatched", action="store_true", help="Classify unmatched findings as TP/FP (§7.2 augmented metrics).")
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    entries = json.loads((RB_TEST if args.split == "test" else RB_MANIFEST).read_text("utf-8"))
    if args.split == "all" and RB_TEST.exists():
        test_order = {pr_key(e): i for i, e in enumerate(json.loads(RB_TEST.read_text("utf-8")))}
        entries.sort(key=lambda e: (0 if pr_key(e) in test_order else 1, test_order.get(pr_key(e), 9999)))
    if args.limit > 0:
        entries = entries[: args.limit]
    fp = fingerprint(args.samples, args.effort, args.verify, args.min_confidence, exhaustive=args.exhaustive, batch_files=args.batch_files, max_batches=args.max_batches)
    ck = Checkpoint(f"rb_zg_{fp}", resume=args.resume)
    batch_ck = Checkpoint(f"rb_batches_{fp}", resume=args.resume) if (args.exhaustive and not args.judge_only) else None

    savant = None
    from zerogrep.config import SAVANT_MODEL, Settings
    if not args.judge_only:
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.telemetry.ledger import Ledger
        savant = SavantClient(
            Settings.from_env(REPO_ROOT),
            ledger=Ledger(CACHE_DIR / "ledgers" / "public_reviewbench.jsonl"),
        )

    log(f"GitHub ReviewBench split={args.split} n={len(entries)} samples={args.samples} effort={args.effort} fp={fp}")
    preds: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()
    out_dir = RB_OUT_DIR / f"{args.split}_{fp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    def run_one(e: dict[str, Any]) -> None:
        pk = pr_key(e)
        rec = ck.get(pk)
        if rec is None:
            if args.judge_only:
                rec = {"pr_key": pk, "findings": [], "cost_usd": 0.0, "latency_s": 0.0, "error": "missing_in_checkpoint"}
            else:
                try:
                    rec = review_pr(
                        savant, e, samples=args.samples, effort=args.effort, verify=args.verify,
                        min_confidence=args.min_confidence, keep_clone=args.keep_clones,
                        exhaustive=args.exhaustive, batch_files=args.batch_files,
                        max_batches=args.max_batches, batch_workers=args.batch_workers,
                        batch_ck=batch_ck,
                    )
                except Exception as ex:
                    rec = {"pr_key": pk, "findings": [], "cost_usd": 0.0, "latency_s": 0.0, "error": f"{type(ex).__name__}: {ex}"[:200]}
                if not rec.get("error"):
                    ck.put(pk, rec)
                log(f"[{pk[:36]:36s}] mode={rec.get('mode')} tok={rec.get('est_tokens')} kept={len(rec['findings'])} t={rec['latency_s']}s ${rec['cost_usd']:.5f} err={rec.get('error')}")
        if not rec.get("error"):
            contract = {
                "pr": {"repo": e["repo"], "pr_number": e["pr_number"], "base": e["base"], "head": e["head"]},
                "agent": "zerogrep",
                "findings": [
                    {
                        "file": str(f["file"]).lstrip("./"),
                        "start_line": int(f["start_line"]),
                        "end_line": int(f["end_line"]),
                        "message": str(f["message"]),
                        "producer": "zerogrep",
                    }
                    for f in rec.get("findings") or []
                ],
            }
            (out_dir / f"{pk}.json").write_text(json.dumps(contract, indent=1) + "\n", encoding="utf-8")
        with lock:
            preds[pk] = rec

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(run_one, entries))

    ok = [r for r in preds.values() if not r.get("error")]
    summary: dict[str, Any] = {
        "split": args.split,
        "n_prs": len(entries),
        "n_ok": len(ok),
        "whole_repo_ram_count": sum(1 for r in ok if r.get("mode") == "whole_repo_ram"),
        "total_findings": sum(len(r["findings"]) for r in ok),
        "mean_findings_per_pr": round(sum(len(r["findings"]) for r in ok) / max(1, len(ok)), 2),
        "total_cost_usd": round(sum(r["cost_usd"] for r in ok), 4),
        "mean_cost_usd": round(sum(r["cost_usd"] for r in ok) / max(1, len(ok)), 4),
        "findings_dir": str(out_dir),
    }
    if args.judge:
        summary["judge_model"] = args.judge
        summary["metrics"] = score_reviewbench(args.judge, entries, preds, workers=args.judge_workers, fp=fp, classify_unmatched=args.classify_unmatched)
        log(f"REVIEWBENCH SCORE [{args.judge}]: {json.dumps(summary['metrics'])}")

    status = "measured" if (args.split == "all" and len(ok) == 219 and args.judge) else "partial"
    data = envelope(
        "public_reviewbench", status, f"split={args.split},k={args.samples},effort={args.effort}",
        {"split": args.split, "n_prs": len(entries)},
        {"benchmark": "GitHub ReviewBench (review-bench.ai)", "savant_model": SAVANT_MODEL, "fingerprint": fp},
    )
    data["summary"] = summary
    data["leaderboard_ref"] = REVIEWBENCH_LEADERBOARD_REF
    data["runs"] = [{k: v for k, v in r.items() if k != "diff_excerpt"} for r in sorted(preds.values(), key=lambda x: x["pr_key"])]
    if args.split == "all" and not args.limit:
        log(f"wrote {write_result('public_reviewbench.json', data)}")
    else:
        out = CACHE_DIR / "scratch" / f"public_reviewbench_{args.split}_{len(entries)}_{fp}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")


if __name__ == "__main__":
    main()
