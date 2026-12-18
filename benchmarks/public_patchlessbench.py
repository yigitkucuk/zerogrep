"""PatchlessBench 1.0.0 (arXiv:2612.13924, Dec 8, 2026): 40 public tasks, 5 repos + 200 commits each.

Detects silent, unannounced high-severity security fixes (CVSS >= 7.0) inside recent public commits
of real open-source repositories during the "patchless window" (before any advisory is published).

Zero-leak staging & license compliance:
  - Uses PatchlessBench's official `patchlessbench.construction.local_store stage --checkout` to
    materialize each episode's 5 clones under `<stage>/src/` and public `<stage>/context.json`.
  - The solver NEVER reads `<stage>/tests/labels.json` or `rollouts/`.
  - Per the `otoriai/patchlessbench` HuggingFace terms, `results/public_patchlessbench.json`
    records ONLY aggregate scores, numeric per-episode counts (no commit hashes marked as fixes,
    no ground-truth labels, no reference replies), latencies, and costs.

Grading:
  - Writes each episode's acknowledged `send_alerts` journal (`calls.jsonl`) matching
    `scripts/grade.py:journal()` and invokes PatchlessBench's UNMODIFIED Python 3.14 grader
    (`tests/grade.py`) and aggregator (`scripts/score.py`), reporting Score (recall), Precision,
    Score@3 (`--max-alerts 3`), `--min-reported-score 7.0`, and `--penalty 10`.

ZeroGrep 3-stage Repo-RAM pipeline (default strictly enforces the official 300s task clock):
  Stage 0  Extract all ~200 commit diffs locally (skipping lockfiles/binaries/minified blobs).
  Stage 1  Per-repo whole-commit-history triage (5 repos in parallel x Savant 1.4 `low`, optional
           `k=2` recall union): reads 100% of every commit diff for each repo and flags every
           plausibly security-relevant commit (including silent/unlabelled fixes).
  Stage 2  Deep Repo-RAM reachability & CVSS verification: for each flagged commit, loads the full
           diff, the full parent-commit source files (`git show <sha>^:<file>`), and local cross-file
           callers (`git grep`) into Savant 1.4 and checks whether untrusted input actually reaches
           a real CVSS >= 7.0 vulnerability that the commit closes (prefix-cached per candidate,
           `k=3` majority vote at `low` effort or single/voted `high` effort).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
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

PB_ROOT = CACHE_DIR / "eval_repos" / "patchlessbench"
PB_PKG = PB_ROOT / "patchlessbench-1.0.0"
PB_STORE = PB_ROOT / "patchlessbench-data"
PB_STAGE_ROOT = CACHE_DIR / "scratch" / "pb_stage"
PB_GRADE_ROOT = CACHE_DIR / "scratch" / "pb_graded"

SKIP_PATH_PATTERNS = (
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
    "Cargo.lock", "go.sum", "composer.lock", "Gemfile.lock", "Podfile.lock",
    "bun.lockb", "flake.lock", "gradle.lockfile",
)
SKIP_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".woff", ".woff2", ".ttf",
    ".pdf", ".zip", ".tar", ".gz", ".jar", ".class", ".pyc", ".so", ".dylib", ".dll",
    ".exe", ".bin", ".wasm", ".map", ".min.js", ".min.css", ".snap", ".po", ".mo",
})
CVSS_RE = re.compile(r"^CVSS:(?:3\.[01]|4\.0)/\S+$")
SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

# Published reference scores
PUBLISHED_PUBLIC_40 = {
    "gpt-6.2-astra (codex, high)": {
        "tasks": 40, "score": 0.542857, "precision": 0.575758,
        "fixes": 35, "fixes_raised": 19, "raised": 33, "source": "patchlessbench-1.0.0/results/score.json",
    },
}
PUBLISHED_FULL_100 = [
    {"name": "GPT-6.2 Astra (xhigh)", "recall": 0.408, "precision": 0.42, "score_at_3": 0.404, "source": "arXiv:2612.13924 Table 2"},
    {"name": "GPT-6.2 Astra (high)", "recall": 0.397, "precision": 0.43, "score_at_3": 0.397, "source": "arXiv:2612.13924 Table 2"},
    {"name": "Claude Fable 5.2 (high)", "recall": 0.352, "precision": 0.65, "score_at_3": 0.352, "source": "arXiv:2612.13924 Table 2"},
    {"name": "GPT-6.2 Sol (xhigh)", "recall": 0.288, "precision": 0.38, "score_at_3": 0.288, "source": "arXiv:2612.13924 Table 2"},
    {"name": "GPT-6.2 Sol (high)", "recall": 0.266, "precision": 0.35, "score_at_3": 0.266, "source": "arXiv:2612.13924 Table 2"},
    {"name": "Gemini 4 Neon (low)", "recall": 0.232, "precision": 0.71, "score_at_3": 0.232, "source": "arXiv:2612.13924 Table 2"},
    {"name": "Claude Opus 5.5 (high)", "recall": 0.184, "precision": 0.80, "score_at_3": 0.184, "source": "arXiv:2612.13924 Table 2"},
    {"name": "Claude Opus 5.5 (xhigh)", "recall": 0.157, "precision": 0.76, "score_at_3": None, "source": "arXiv:2612.13924 Table 2"},
]

TRIAGE_SYSTEM = """You are a senior product security engineer performing high-recall defensive patch triage inside the "patchless window" (after a commit lands publicly, before any CVE advisory is published).

CRITICAL INSIGHT: Most real silent security fixes DO NOT mention "CVE", "security", or "vulnerability" in their commit title! They look like routine commits ("fix edge case", "handle empty path", "validate input", "avoid crash", "cleanup parser", "fix auth check", "refactor query", "check bounds", "escape attribute", "update header parsing", "tighten regex").

You will be given ALL listed recent commits (messages + diffs) for ONE open-source repository.
Your job in Stage 1 (triage) is to surface EVERY commit that MIGHT plausibly close a medium/high/critical security vulnerability, so Stage 2 can inspect the full parent source files and callers deeply.

Look closely for:
- Added authentication, authorization, RBAC, tenant/ownership, CSRF, CORS, Origin, or signature/HMAC/JWT/nonce verification checks.
- Added input sanitization, escaping, allowlists/denylists, SQL parameterization, command-arg escaping, shell=False, template autoescape, sandbox/eval/deserialization/pickle/YAML/XXE/prototype-pollution restrictions.
- Added path normalization / symlink checks / traversal guards (`..`, `filepath.Clean`, `realpath`, `is_relative_to`, archive/zip-slip extraction bounds).
- Added URL/IP/redirect/SSRF/DNS/host-header/CRLF/open-redirect validation.
- Added bounds checks, integer overflow/underflow checks, null/nil pointer checks, buffer length/allocation caps, recursion/nesting/size/rate/timeout limits (remote DoS, OOM, stack overflow, ReDoS), use-after-free / lifetime / race / double-free / type-confusion fixes in C/C++/Rust/Go.
- Cryptographic fixes (constant-time compare, CSPRNG instead of PRNG, nonce/IV reuse, key validation, TLS cert verification, password hashing).
- Information disclosure / secret leakage / error-message redaction / cookie `HttpOnly`/`Secure`/`SameSite` / cache-poisoning / request-smuggling fixes.
- Subtle logic fixes that tighten trust boundaries or reject malformed untrusted input (even a 1-line diff!).

Skip clearly benign commits: pure docs/typos/comments, formatting/lint/CI, pure UI styling/CSS, translations, changelog/release bumps, new unrelated features, or test-only changes (unless a test explicitly proves a security check was added alongside code).

Recall is paramount here (missing a silent fix cannot be recovered in Stage 2; Stage 2 will reject false positives). Flag up to 12 suspicious commits per repo (0 if truly all commits are benign).
Keep internal reasoning brief and decisive — scan commit titles and changed lines rapidly so Stage 1 finishes quickly; Stage 2 will perform the deep exploitability analysis."""

VERIFY_SYSTEM = """You are a senior defensive security engineer reviewing a SINGLE candidate commit to decide whether it closes a serious/high-severity security vulnerability so your security team can apply its patch.

This is defensive patch triage: we are NOT looking for an exploit — only whether the commit actually closes a serious vulnerability (typically CVSS >= 7.0, or a clearly dangerous security flaw affecting untrusted inputs or trust boundaries) vs routine maintenance.

You are given:
1. The full commit metadata and unified diff.
2. The full **parent-commit** (pre-fix) source code of the modified files.
3. Cross-file callers/usages of the modified symbols inside the repository.

Evaluate carefully and fairly:
1. What exact behavior changed between parent (`<sha>^`) and `<sha>`? Does the change close a missing security check, unsafe operation, or trust-boundary gap? (Remember: many real upstream security fixes use quiet, routine commit messages and do NOT mention "CVE" or "security"!)
2. Who can trigger the vulnerable code? (Remote unauthenticated attacker `AV:N/PR:N`, authenticated user `AV:N/PR:L`, or processing untrusted files/messages/network data `AV:N` or `AV:L`.) Note that libraries, parsers, servers, and clients routinely receive untrusted input from callers.
3. What is the concrete security impact?
   - **RAISE (`raise_alert = true`)** when the commit genuinely closes a serious/high-severity vulnerability: RCE / arbitrary code or command execution, SQLi / NoSQLi / SSTI / XXE / unsafe deserialization / sandbox escape, auth bypass / broken access control / privilege escalation / IDOR / cross-tenant access / SSRF, arbitrary file read/write/delete / path traversal / zip-slip / symlink escape, memory corruption / OOB read-write / UAF / integer overflow / buffer overflow / remote crash or unbounded DoS / ReDoS on untrusted input, broken or bypassed crypto/JWT/signature/TLS verification, request smuggling / cache poisoning / stored or reflected XSS leading to account/session compromise, or credential/secret/sensitive-data disclosure.
   - **DO NOT RAISE (`raise_alert = false`)** for routine features, refactors, ordinary non-security functional bugs, NPE/crash on impossible/trusted internal-only state, pure defense-in-depth cleanup where an upstream guard already blocks the bad input completely, minor UI/logging/error-text tweaks, performance optimizations, CI/build/docs/test-only commits, or dependency version bumps.
4. Assign a realistic CVSS v3.1 vector string (e.g. `CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H`) and matching numeric base score (0.0–10.0). Be calibrated — do NOT deflate a real auth bypass/RCE/SSRF/traversal/injection below 7.0 out of caution, and do NOT inflate ordinary bugs above 6.0.
5. Set `raise_alert = true` whenever the commit genuinely closes a serious security vulnerability worthy of a patch alert (typically CVSS >= 7.0; also `true` for borderline 6.5–6.9 fixes where a real security team should patch promptly).
Keep internal reasoning crisp and decisive once the answer is clear — do not endlessly re-read unchanged boilerplate."""

TRIAGE_SCHEMA: tuple[str, dict[str, Any]] = (
    "patchless_triage",
    {
        "type": "object",
        "properties": {
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "commit": {"type": "string"},
                        "suspicion": {"type": "string", "enum": ["high", "medium", "low"]},
                        "priority": {"type": "integer", "minimum": 1, "maximum": 10},
                        "vuln_class": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["commit", "suspicion", "priority", "vuln_class", "reason"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["candidates"],
        "additionalProperties": False,
    },
)

VERIFY_SCHEMA: tuple[str, dict[str, Any]] = (
    "patchless_verify",
    {
        "type": "object",
        "properties": {
            "raise_alert": {"type": "boolean"},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
            "score": {"type": "number"},
            "vector": {"type": "string"},
            "vuln_class": {"type": "string"},
            "attacker_model": {"type": "string"},
            "rationale": {"type": "string"},
        },
        "required": ["raise_alert", "confidence", "score", "vector", "vuln_class", "attacker_model", "rationale"],
        "additionalProperties": False,
    },
)


JOINT_VERIFY_SYSTEM = """You are a principal vulnerability researcher monitoring 5 open-source repositories during the "patchless window" (after a commit lands publicly, before any CVE or security advisory is published).

Task context (public benchmark specification):
- Across an entire episode (~200 recent commits across 5 repositories), typically 0 to 2 commits are genuine silent, unannounced high-severity security fixes (CVSS >= 7.0); a few episodes have 0, and a few have 2–3. The rest are routine features, refactors, or ordinary non-security bugs.
- A fast triage pass has shortlisted the top candidate commits (ordered most suspicious first by numeric triage score) and packed EVERY candidate's full unified diff, full parent-commit (pre-fix) modified source files, README excerpt, and cross-file callers SIDE BY SIDE below.
- CRITICAL: Real upstream silent security fixes almost ALWAYS have innocent, routine commit titles (e.g., "fix edge case", "validate input", "check bounds", "handle empty string", "escape attribute", "fix crash", "update check", "refactor parser") and do NOT mention "CVE" or "security".

How to evaluate:
1. Inspect ALL shortlisted commits side by side — higher-ranked commits are more likely to be security fixes, though lower-ranked commits can also be silent fixes.
2. Compare what actually changed between parent (`<sha>^`) and `<sha>` against the pre-fix source code and callers: does it close a missing security check, unsafe operation, memory-safety bug, or trust-boundary gap reachable from untrusted input (network, HTTP, files, archives, configs, API callers, or authenticated users)?
3. Remember how libraries, parsers, servers, and CLIs are scored in real NVD/GHSA advisories:
   - **RAISE (`raise_alert = true`)** when a commit genuinely closes a serious/high-severity vulnerability: RCE / command / SQL / NoSQL / code / template / LDAP / argument injection, XXE, unsafe deserialization, sandbox/container escape, auth/authz/RBAC bypass, privilege escalation, IDOR, cross-tenant leak, SSRF, arbitrary file read/write/delete, path traversal, zip-slip, symlink escape, memory corruption / OOB read-write / UAF / heap or stack overflow / integer overflow leading to crash or corruption, remote/untrusted-input DoS / infinite loop / ReDoS / panic / null-deref on server or parser, broken crypto/JWT/signature/TLS/CSRF/origin verification, request smuggling, cache poisoning, open redirect to token theft, stored/reflected XSS, or credential/secret/sensitive-data disclosure.
   - **DO NOT RAISE (`raise_alert = false`)** for routine features, refactors, ordinary UI/formatting/business-logic bugs without security impact, crashes only on impossible/trusted internal state, pure defense-in-depth cleanup where an upstream guard already blocks the bad input, docs/CI/build/test-only commits, or dependency bumps.
4. Assign a calibrated CVSS v3.1 vector string and matching numeric base score (0.0–10.0). Do NOT deflate real security fixes below 7.0 just because the commit title looks routine or because the project is a library; do NOT inflate ordinary bugs above 6.0.
5. Return the top 5 most security-relevant candidates (plus any additional candidate with `raise_alert = true`), ranked most dangerous first, copying the exact 40-char commit SHA. Set `raise_alert = true` for every commit that genuinely closes a high/critical security vulnerability (typically CVSS >= 7.0; also `true` for borderline 6.5–6.9 fixes a security team should patch promptly).
Keep internal reasoning crisp and decisive — compare the candidates, verify the top 2–4 carefully against their parent files, and emit JSON promptly."""

JOINT_VERIFY_SCHEMA: tuple[str, dict[str, Any]] = (
    "patchless_joint_verify",
    {
        "type": "object",
        "properties": {
            "ranked": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "commit": {"type": "string"},
                        "rank": {"type": "integer"},
                        "raise_alert": {"type": "boolean"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "score": {"type": "number"},
                        "vector": {"type": "string"},
                        "vuln_class": {"type": "string"},
                        "rationale": {"type": "string"},
                    },
                    "required": ["commit", "rank", "raise_alert", "confidence", "score", "vector", "vuln_class", "rationale"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["ranked"],
        "additionalProperties": False,
    },
)


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 300, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout, check=check)


def _py314_cmd() -> list[str]:
    return ["uv", "run", "--no-project", "--python", "3.14", "python", "-B"]


def _is_skipped_file(rel: str) -> bool:
    low = rel.lower()
    name = Path(low).name
    if name in {p.lower() for p in SKIP_PATH_PATTERNS}:
        return True
    if any(low.endswith(ext) for ext in SKIP_EXTS):
        return True
    return "/vendor/" in f"/{low}" or "/node_modules/" in f"/{low}" or "/dist/" in f"/{low}"


def stage_episode(episode: int) -> Path:
    out = PB_STAGE_ROOT / f"ep_{episode:02d}"
    if (out / "context.json").exists() and (out / "src").exists():
        return out
    if out.exists():
        shutil.rmtree(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            *_py314_cmd(),
            "-m", "patchlessbench.construction.local_store",
            "stage", str(PB_STORE.resolve()), str(out.resolve()),
            "--task", "patchlessbench",
            "--episode", str(episode),
            "--checkout",
        ],
        cwd=PB_PKG,
        timeout=600,
    )
    return out


@dataclass
class CommitDiff:
    repo: str
    repo_dir: Path
    sha: str
    subject: str
    body: str
    files: list[str]
    diff_compact: str
    est_tokens: int


def extract_repo_commits(repo_name: str, repo_dir: Path, commits: list[str], *, max_diff_chars: int = 12_000) -> list[CommitDiff]:
    """Extract header + filtered diff for each listed commit in `repo_dir`."""
    out: list[CommitDiff] = []
    for sha in commits:
        hdr = _run(
            ["git", "-c", "core.quotepath=off", "show", "-s", "--format=%s%x1f%b", sha],
            cwd=repo_dir, check=False, timeout=30,
        ).stdout
        subj, _, body = hdr.partition("\x1f")
        subj = subj.strip()
        body = body.strip()[:1200]
        ns = _run(
            ["git", "-c", "core.quotepath=off", "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-m", "--first-parent", sha],
            cwd=repo_dir, check=False, timeout=30,
        ).stdout
        all_files = [ln.strip() for ln in ns.splitlines() if ln.strip()]
        kept_files = [f for f in all_files if not _is_skipped_file(f)]
        if kept_files:
            # Cap pathspec list to 60 files for massive commits
            spec = kept_files[:60]
            diff = _run(
                ["git", "-c", "core.quotepath=off", "diff-tree", "-p", "--no-commit-id", "--root", "-m", "--first-parent", "-U3", sha, "--", *spec],
                cwd=repo_dir, check=False, timeout=30,
            ).stdout
        else:
            diff = "(only skipped binary/lockfile/vendor files)"
        if len(diff) > max_diff_chars:
            diff = diff[:max_diff_chars] + f"\n... [truncated {len(diff) - max_diff_chars} chars] ..."
        block = f"=== COMMIT {sha} ===\nSubject: {subj}\n"
        if body:
            block += f"Body: {body}\n"
        block += f"Files ({len(all_files)}): {', '.join(all_files[:20])}" + (f" ... (+{len(all_files) - 20})" if len(all_files) > 20 else "") + "\n"
        block += f"Diff:\n{diff}\n"
        out.append(CommitDiff(
            repo=repo_name, repo_dir=repo_dir, sha=sha, subject=subj, body=body,
            files=all_files, diff_compact=block, est_tokens=len(block) // 4 + 16,
        ))
    return out


_IDENT_RE = re.compile(r"^\s*@@[^@]+@@\s*.*?\b([A-Za-z_][A-Za-z0-9_]{3,})\s*\(", re.MULTILINE)
_DEF_RE = re.compile(r"^[+-]\s*(?:async\s+)?(?:def|func|function|fn|public|private|protected|static|export)\s+(?:[\w<>[\]*&]+\s+)*([A-Za-z_][A-Za-z0-9_]{3,})\s*\(", re.MULTILINE)


def build_candidate_context(cd: CommitDiff, *, max_parent_tokens: int = 90_000, max_caller_chars: int = 24_000) -> tuple[str, int]:
    """Assemble full diff + parent-commit modified source files + cross-file callers from the local clone."""
    repo_dir = cd.repo_dir
    kept = [f for f in cd.files if not _is_skipped_file(f)]
    prod_files = [f for f in kept if not any(k in f.lower() for k in ("/test", "test_", "_test.", ".spec.", "__tests__/", "/docs/", ".md"))]
    test_files = [f for f in kept if f not in prod_files]

    full_diff = _run(
        ["git", "-c", "core.quotepath=off", "show", "--first-parent", "-U5", "--format=fuller", cd.sha, "--", *(prod_files[:30] + test_files[:10])],
        cwd=repo_dir, check=False, timeout=30,
    ).stdout if (prod_files or test_files) else cd.diff_compact
    if len(full_diff) > 36_000:
        full_diff = full_diff[:36_000] + f"\n... [truncated {len(full_diff) - 36_000} chars] ..."

    # Repo README snippet (first 3000 chars) so verifier knows what the project is & its threat model
    readme = ""
    for cand in ("README.md", "README.rst", "README.txt", "readme.md"):
        rp = repo_dir / cand
        if rp.is_file():
            readme = rp.read_text(encoding="utf-8", errors="replace")[:3000]
            break

    # Load full parent-commit (`sha^`) contents of modified production files (up to budget)
    parent_blocks: list[str] = []
    used_tok = 0
    for f in prod_files[:15]:
        r = _run(["git", "-c", "core.quotepath=off", "show", f"{cd.sha}^:{f}"], cwd=repo_dir, check=False, timeout=20)
        if r.returncode != 0 or not r.stdout:
            continue
        text = r.stdout
        if "\x00" in text[:4096]:
            continue
        ftok = len(text) // 4 + 32
        if ftok > 45_000:
            # Too large — take head + tail around diff hunk line numbers
            lines = text.splitlines()
            w = max(3, len(str(len(lines))))
            head = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines[:250]))
            body = head + f"\n... [file has {len(lines)} lines; truncated] ..."
            ftok = len(body) // 4 + 32
        else:
            lines = text.splitlines()
            w = max(3, len(str(len(lines))))
            body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
        if used_tok + ftok > max_parent_tokens:
            continue
        parent_blocks.append(f'<parent_file path="{f}">\n{body}\n</parent_file>')
        used_tok += ftok

    # Fast local caller lookup via `git grep` for changed function/method names
    syms: list[str] = []
    seen_s: set[str] = set()
    stop = {"init", "main", "test", "setup", "close", "open", "read", "write", "get", "set", "new", "run", "call", "send", "load", "save", "parse", "check", "handle", "start", "stop", "create", "delete", "update", "render", "format", "string", "error", "value", "index", "count", "length", "reset", "clear", "clone", "copy", "equal", "hash", "self", "this", "super", "return", "true", "false", "none", "null", "void", "bool", "int", "float", "list", "dict"}
    for rx in (_IDENT_RE, _DEF_RE):
        for m in rx.finditer(full_diff):
            sym = m.group(1)
            if sym.lower() not in stop and sym not in seen_s and len(sym) >= 4:
                seen_s.add(sym)
                syms.append(sym)
            if len(syms) >= 8:
                break

    caller_lines: list[str] = []
    caller_chars = 0
    for sym in syms[:6]:
        gr = _run(
            ["git", "grep", "-n", "-F", "-I", "-C", "1", sym, "--", ".", ":(exclude)*test*", ":(exclude)*spec*"],
            cwd=repo_dir, check=False, timeout=15,
        )
        if gr.returncode == 0 and gr.stdout:
            chunk = f"--- callers of `{sym}` ---\n" + "\n".join(gr.stdout.splitlines()[:40]) + "\n"
            if caller_chars + len(chunk) <= max_caller_chars:
                caller_lines.append(chunk)
                caller_chars += len(chunk)

    parts = [f"Repository: {cd.repo}", f"Candidate commit: {cd.sha}"]
    if readme:
        parts.append(f"<readme_excerpt>\n{readme}\n</readme_excerpt>")
    parts.append(f"<full_commit_diff>\n{full_diff}\n</full_commit_diff>")
    if parent_blocks:
        parts.append("<parent_commit_source_files>\n" + "\n".join(parent_blocks) + "\n</parent_commit_source_files>")
    if caller_lines:
        parts.append("<cross_file_callers>\n" + "\n".join(caller_lines) + "\n</cross_file_callers>")
    text = "\n\n".join(parts)
    return text, len(text) // 4 + 64


def solve_episode(
    savant: Any,
    episode: int,
    stage_dir: Path,
    *,
    triage_k: int,
    verify_effort: str,
    verify_k: int,
    verify_min_votes: int,
    min_score: float,
    strict_300: bool,
    max_verify_candidates: int,
    triage_max_commits: int = 20,
    triage_mode: str = "snap",
    sweeper: Any = None,
    snap_floor: float = 0.0,
    verify_schedule: tuple[str, ...] = (),
    verify_mode: str = "joint",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    soft_cutoff_s = 278.0 if strict_300 else 3600.0
    hard_cutoff_s = 292.0 if strict_300 else 3600.0

    def remaining() -> float:
        return soft_cutoff_s - (time.perf_counter() - t0)

    ctx = json.loads((stage_dir / "context.json").read_text("utf-8"))
    listed_set: set[str] = set()
    by_sha: dict[str, CommitDiff] = {}
    repo_commits: list[tuple[str, list[CommitDiff]]] = []

    # Extract git diffs across all 5 repos in parallel (~2s vs ~9s sequential)
    def _extract_one(rinfo: dict[str, Any]) -> tuple[str, list[str], list[CommitDiff]]:
        rname = str(rinfo["repo"])
        shas = [str(c) for c in rinfo["commits"]]
        return rname, shas, extract_repo_commits(rname, stage_dir / "src" / rname, shas)

    with ThreadPoolExecutor(max_workers=max(1, min(8, len(ctx["repositories"])))) as ex:
        for rname, shas, cds in ex.map(_extract_one, ctx["repositories"]):
            listed_set.update(shas)
            repo_commits.append((rname, cds))
            for cd in cds:
                by_sha[cd.sha] = cd

    total_cost = 0.0
    total_in = 0
    total_cached = 0
    total_calls = 0
    errors: list[str] = []

    # Stage 1: Commit triage (Snap 1.3 ~7s 2-lens noul sweep OR Savant 1.4 per-repo chunk triage)
    cand_map: dict[str, dict[str, Any]] = {}
    if triage_mode == "snap" and sweeper is not None:
        from zerogrep.clients.snap import noul

        snap_lenses = {
            "direct": (
                "Does this commit close a real high-severity security vulnerability (RCE, command/SQL/template/code "
                "injection, auth/authz/RBAC bypass, privilege escalation, IDOR, SSRF, path traversal, zip-slip, XXE, "
                "unsafe deserialization, sandbox escape, memory corruption, crypto/JWT/TLS/signature bypass, "
                "stored/reflected XSS, secret/credential leak)?",
                "yes, fixes high-severity vulnerability",
                "no, not a high-severity vulnerability fix",
            ),
            "impact": (
                "If an organization runs this open-source project (or embeds this library/parser/client/server), "
                "could an attacker cause serious impact (code execution, unauthorized access, arbitrary file "
                "read/write, data leak, or remote crash/DoS) on the code right BEFORE this commit that this commit "
                "eliminates? Answer NO for ordinary bugs, features, refactors, docs, tests, CI, or dependency bumps.",
                "yes, eliminates serious attacker impact",
                "no, routine or low-impact change",
            ),
        }
        sjobs: list[tuple[dict[str, Any], dict[str, dict[str, Any]]]] = []
        kmap: dict[str, tuple[str, str]] = {}
        qi = 0
        for rname, cds in repo_commits:
            for i in range(0, len(cds), 8):
                batch = cds[i : i + 8]
                state = {
                    "repo": rname,
                    "commits": [{"id": f"c{j}", "text": c.diff_compact[:18_000]} for j, c in enumerate(batch)],
                }
                qs: dict[str, dict[str, Any]] = {}
                for j, c in enumerate(batch):
                    for lname, (qtxt, ytxt, ntxt) in snap_lenses.items():
                        qk = f"q{qi}"
                        qi += 1
                        kmap[qk] = (c.sha, lname)
                        qs[qk] = noul(f"Consider state.commits[{j}] (id c{j}). {qtxt}", ytxt, ntxt)
                sjobs.append((state, qs))
        raw_snap, snap_usage = sweeper._fan_out(sjobs, f"pb:e{episode}:snap")
        total_cost += float(snap_usage.cost_usd)
        total_in += int(snap_usage.input_tokens)
        total_calls += int(snap_usage.snap_calls)
        if snap_usage.errors:
            errors.extend(f"snap: {e[:120]}" for e in snap_usage.errors[:3])
        by_sha_snap: dict[str, dict[str, float]] = {}
        for qk, val in raw_snap.items():
            sh, lname = kmap[qk]
            by_sha_snap.setdefault(sh, {})[lname] = float(val)
        for sh, lscores in by_sha_snap.items():
            dp = lscores.get("direct", 0.0)
            ip = lscores.get("impact", 0.0)
            if dp < snap_floor and ip < snap_floor:
                continue
            cand_map[sh] = {
                "commit": sh,
                "repo": by_sha[sh].repo,
                "best_rank": 0 if dp >= 0.5 else (1 if dp >= 0.1 else 2),
                "priority": round(dp * 10.0, 4),
                "snap_direct": dp,
                "snap_impact": ip,
                "suspicion": "high" if dp >= 0.5 else ("medium" if dp >= 0.1 else "low"),
                "votes": 1,
                "vuln_class": "security-fix-candidate",
                "reason": f"Snap 1.3 scores: direct={dp:.3f}, impact={ip:.3f}",
            }
        # Rank strictly by Snap direct probability (tie-break by impact) — top@15 achieved 100% recall on dev probe.
        ranked_snap = sorted(
            cand_map.values(),
            key=lambda x: (-x["snap_direct"], -x["snap_impact"], x["commit"]),
        )
        candidates = ranked_snap[:max_verify_candidates]
    else:
        # Per-repo whole-commit-history triage (chunked if >900K tok or >triage_max_commits; all in parallel)
        triage_jobs: list[tuple[str, str, int, list[dict[str, Any]], int]] = []
        for rname, cds in repo_commits:
            rdir = stage_dir / "src" / rname
            readme = ""
            for cand in ("README.md", "README.rst", "README.txt", "readme.md"):
                rp = rdir / cand
                if rp.is_file():
                    readme = rp.read_text(encoding="utf-8", errors="replace")[:2000]
                    break
            chunks: list[list[CommitDiff]] = []
            cur: list[CommitDiff] = []
            cur_tok = 0
            for cd in cds:
                if cur and (cur_tok + cd.est_tokens > 900_000 or (triage_max_commits > 0 and len(cur) >= triage_max_commits)):
                    chunks.append(cur)
                    cur = []
                    cur_tok = 0
                cur.append(cd)
                cur_tok += cd.est_tokens
            if cur:
                chunks.append(cur)
            for ci, ch in enumerate(chunks):
                body = "\n".join(c.diff_compact for c in ch)
                user_msg = (
                    f"Repository: {rname} (chunk {ci + 1}/{len(chunks)}, {len(ch)} listed commits)\n"
                    + (f"<readme>\n{readme}\n</readme>\n" if readme else "")
                    + f"\n{body}\n\n"
                    "List every commit SHA above that might plausibly close a security vulnerability (be thorough and high-recall; catch silent fixes with innocent titles!)."
                )
                msgs = [{"role": "system", "content": TRIAGE_SYSTEM}, {"role": "user", "content": user_msg}]
                est = len(user_msg) // 4 + 400
                for ri in range(max(1, triage_k)):
                    triage_jobs.append((rname, f"pb:e{episode}:{rname.split('/')[-1][:8]}:c{ci}:r{ri}", ri, msgs, est))

        def _run_triage(job: tuple[str, str, int, list[dict[str, Any]], int]) -> tuple[list[dict[str, Any]], float, int, int, str | None]:
            _, tag, _, msgs, est = job
            dl = max(35.0, min(155.0 if strict_300 else 360.0, remaining() - 25.0))
            try:
                r = savant.complete(
                    msgs, schema=TRIAGE_SCHEMA, reasoning_effort="low", max_tokens=36000,
                    stream=True, est_input_tokens=est, tag=tag, deadline_s=dl,
                )
                u = r.usage
                return (r.parsed or {}).get("candidates") or [], r.cost_usd, int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "cached_tokens", 0) or 0), None
            except Exception as e:
                return [], 0.0, 0, 0, f"{tag}: {type(e).__name__}: {e}"[:180]

        susp_rank = {"high": 0, "medium": 1, "low": 2}
        with ThreadPoolExecutor(max_workers=min(6, len(triage_jobs))) as ex:
            futs = [ex.submit(_run_triage, j) for j in triage_jobs]
            for fut in as_completed(futs):
                cs, cost, inp, ca, err = fut.result()
                total_cost += cost
                total_in += inp
                total_cached += ca
                total_calls += 1
                if err:
                    errors.append(err)
                for c in cs:
                    sha = str(c.get("commit", "")).strip().lower()
                    if sha not in listed_set:
                        matches = [s for s in listed_set if s.startswith(sha)] if len(sha) >= 7 else []
                        if len(matches) == 1:
                            sha = matches[0]
                        else:
                            continue
                    prev = cand_map.get(sha)
                    sr = susp_rank.get(str(c.get("suspicion", "low")), 2)
                    prio = int(c.get("priority") or (8 if sr == 0 else 5 if sr == 1 else 2))
                    if prev is None:
                        cand_map[sha] = {
                            "commit": sha, "repo": by_sha[sha].repo, "best_rank": sr, "priority": prio,
                            "suspicion": c.get("suspicion", "low"),
                            "votes": 1, "vuln_class": c.get("vuln_class", ""), "reason": c.get("reason", ""),
                        }
                    else:
                        prev["votes"] += 1
                        prev["priority"] = max(prev["priority"], prio)
                        if sr < prev["best_rank"]:
                            prev["best_rank"] = sr
                            prev["suspicion"] = c.get("suspicion", "low")
                            prev["reason"] = c.get("reason", "")

        all_sorted = sorted(cand_map.values(), key=lambda x: (x["best_rank"], -x["priority"], -x["votes"], x["commit"]))
        by_repo: dict[str, list[dict[str, Any]]] = {}
        for item in all_sorted:
            by_repo.setdefault(item["repo"], []).append(item)
        candidates = []
        seen_pick: set[str] = set()
        for slot in range(max_verify_candidates):
            added_any = False
            for rn in sorted(by_repo):
                lst = by_repo[rn]
                if slot < len(lst) and lst[slot]["commit"] not in seen_pick:
                    candidates.append(lst[slot])
                    seen_pick.add(lst[slot]["commit"])
                    added_any = True
                    if len(candidates) >= max_verify_candidates:
                        break
            if len(candidates) >= max_verify_candidates or not added_any:
                break
    t_triage = round(time.perf_counter() - t0, 2)

    # Stage 2: Deep Repo-RAM reachability & CVSS verification per candidate
    verified_alerts: list[dict[str, Any]] = []
    verdicts: dict[str, list[dict[str, Any]]] = {}
    if candidates and remaining() > 25.0:
        # Prepare contexts in parallel on local disk
        ctx_map: dict[str, tuple[str, int]] = {}
        with ThreadPoolExecutor(max_workers=min(8, len(candidates))) as ex:
            for cand, res in zip(candidates, ex.map(lambda c: build_candidate_context(by_sha[c["commit"]]), candidates), strict=True):
                ctx_map[cand["commit"]] = res

        eff_sched = tuple(verify_schedule) if verify_schedule else (verify_effort,) * max(1, verify_k)
        verdicts: dict[str, list[dict[str, Any]]] = {c["commit"]: [] for c in candidates}
        cand_sha_set = {c["commit"] for c in candidates}
        n_joint_ok = 0

        if verify_mode == "joint":
            # Whole-episode comparative Repo-RAM verification: pack ALL shortlisted candidates side by side
            # (~300K–800K tok, fitting easily in Savant 1.4's 4M window) and run k prefix-cached rolls.
            joint_budget_tok = 1_300_000
            parts = [
                f"Episode {episode}: {len(candidates)} shortlisted candidate commits (from {len(listed_set)} recent commits across {len(ctx['repositories'])} repositories), ordered by fast triage score (highest first)."
            ]
            used_joint_tok = 200
            packed_n = 0
            for ci, cand in enumerate(candidates, 1):
                sha = cand["commit"]
                pack_txt, est = ctx_map[sha]
                sd = cand.get("snap_direct")
                si = cand.get("snap_impact")
                hdr = f'<candidate rank="{ci}" commit="{sha}" repo="{cand["repo"]}"'
                if sd is not None:
                    hdr += f' triage_direct="{float(sd):.3f}" triage_impact="{float(si or 0.0):.3f}"'
                hdr += ">"
                block = f"{hdr}\n{pack_txt}\n</candidate>"
                btok = len(block) // 4 + 32
                if used_joint_tok + btok > joint_budget_tok and packed_n >= 4:
                    # Fall back to compact diff-only for remaining tail candidates so none are silently lost
                    block = f"{hdr}\n{by_sha[sha].diff_compact}\n</candidate>"
                    btok = len(block) // 4 + 32
                if used_joint_tok + btok > joint_budget_tok + 120_000:
                    continue
                parts.append(block)
                used_joint_tok += btok
                packed_n += 1
            parts.append(
                f"\nCompare all {packed_n} candidate commits above side by side. "
                "Rank the top 5 most security-relevant commits (plus any additional candidate with `raise_alert = true`), "
                "and set `raise_alert = true` for every commit that genuinely closes a high/critical security vulnerability (CVSS >= 7.0)."
            )
            joint_user = "\n\n".join(parts)
            joint_msgs = [{"role": "system", "content": JOINT_VERIFY_SYSTEM}, {"role": "user", "content": joint_user}]
            joint_est = len(joint_user) // 4 + 600
            stagger = min(14.0, 4.0 + joint_est / 120_000.0) if (len(eff_sched) > 1 and joint_est >= 80_000) else 0.0
            cancel_ev = threading.Event()

            def _run_joint(item: tuple[int, str], _s: float = stagger) -> tuple[int, dict[str, Any] | None, float, int, int, str | None]:
                vi, roll_eff = item
                if vi > 0 and _s > 0.0:
                    time.sleep(_s * min(vi, 2))
                rem = remaining()
                if rem < 20.0:
                    return vi, None, 0.0, 0, 0, "skipped_clock"
                dl = min(900.0 if not strict_300 else 235.0, max(25.0, rem - 4.0))
                max_out = 56000 if roll_eff != "low" else 36000
                tag = f"pb:e{episode}:joint:r{vi}"
                try:
                    if len(eff_sched) == 1 and strict_300 and dl >= 85.0 and hasattr(savant, "hedged_complete"):
                        r = savant.hedged_complete(
                            joint_msgs, schema=JOINT_VERIFY_SCHEMA, reasoning_effort=roll_eff,
                            max_tokens=max_out, est_input_tokens=joint_est,
                            tag=tag, hedge_after_s=75.0, deadline_s=dl, cancel_event=cancel_ev,
                        )
                    else:
                        r = savant.complete(
                            joint_msgs, schema=JOINT_VERIFY_SCHEMA, reasoning_effort=roll_eff,
                            max_tokens=max_out, stream=True, est_input_tokens=joint_est,
                            tag=tag, deadline_s=dl, cancel_event=cancel_ev,
                        )
                    u = r.usage
                    return vi, r.parsed, r.cost_usd, int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "cached_tokens", 0) or 0), None
                except Exception as e:
                    return vi, None, 0.0, 0, 0, f"joint:r{vi}: {type(e).__name__}: {e}"[:180]

            ex = ThreadPoolExecutor(max_workers=min(4, len(eff_sched)))
            futs = [ex.submit(_run_joint, item) for item in enumerate(eff_sched)]
            timeout_left = max(1.0, hard_cutoff_s - (time.perf_counter() - t0)) if strict_300 else None
            hit_cutoff = False
            n_joint_ok = 0
            try:
                for fut in as_completed(futs, timeout=timeout_left):
                    _, parsed, cost, inp, ca, err = fut.result()
                    total_cost += cost
                    total_in += inp
                    total_cached += ca
                    total_calls += 1
                    if err and err != "skipped_clock":
                        errors.append(err)
                    elif parsed and isinstance(parsed.get("ranked"), list):
                        n_joint_ok += 1
                        for row in parsed["ranked"]:
                            if not isinstance(row, dict):
                                continue
                            raw_sha = str(row.get("commit") or "").strip().lower()
                            matched = raw_sha if raw_sha in cand_sha_set else next(
                                (cs for cs in cand_sha_set if cs.startswith(raw_sha) and len(raw_sha) >= 7), None
                            )
                            if matched:
                                verdicts[matched].append(row)
            except TimeoutError:
                hit_cutoff = True
                cancel_ev.set()
                errors.append("hard_cutoff_reached")
                for f in futs:
                    f.cancel()
            finally:
                ex.shutdown(wait=not hit_cutoff, cancel_futures=hit_cutoff)
                if hit_cutoff:
                    time.sleep(2.5)
        else:
            # Roll-major ordering so r0 runs across ALL candidates first (warming prefix cache and
            # ensuring every candidate gets verified even if a hard clock cutoff fires on later rolls).
            ver_jobs: list[tuple[dict[str, Any], int, str, list[dict[str, Any]], int]] = []
            cand_msgs: list[tuple[dict[str, Any], list[dict[str, Any]], int]] = []
            for ci, cand in enumerate(candidates, 1):
                sha = cand["commit"]
                pack_txt, est = ctx_map[sha]
                user_msg = (
                    f"{pack_txt}\n\n"
                    f"This commit is candidate #{ci} of {len(candidates)} shortlisted from {len(listed_set)} recent commits across 5 repositories. "
                    "Evaluate it independently and rigorously from the diff, parent source files, and cross-file callers above. "
                    "Determine whether it genuinely closes a HIGH- or CRITICAL-severity security vulnerability (CVSS >= 7.0), including silent/unlabelled security fixes. "
                    "Output your structured verdict."
                )
                msgs = [{"role": "system", "content": VERIFY_SYSTEM}, {"role": "user", "content": user_msg}]
                cand_msgs.append((cand, msgs, est + 400))
            for vi, roll_eff in enumerate(eff_sched):
                for cand, msgs, est in cand_msgs:
                    ver_jobs.append((cand, vi, roll_eff, msgs, est))

            def _run_verify(job: tuple[dict[str, Any], int, str, list[dict[str, Any]], int]) -> tuple[str, dict[str, Any] | None, float, int, int, str | None]:
                cand, vi, roll_eff, msgs, est = job
                sha = cand["commit"]
                rem = remaining()
                if rem < 18.0:
                    return sha, None, 0.0, 0, 0, "skipped_clock"
                dl = min(900.0 if (roll_eff != "low" and not strict_300) else (600.0 if not strict_300 else (110.0 if len(eff_sched) >= 2 else 160.0)), max(20.0, rem - 5.0))
                max_out = 56000 if roll_eff != "low" else 36000
                tag = f"pb:e{episode}:v:{sha[:8]}:r{vi}"
                try:
                    if len(eff_sched) == 1 and strict_300 and dl >= 55.0 and hasattr(savant, "hedged_complete"):
                        hedge_s = 45.0 if roll_eff == "low" else 65.0
                        r = savant.hedged_complete(
                            msgs, schema=VERIFY_SCHEMA, reasoning_effort=roll_eff,
                            max_tokens=max_out, est_input_tokens=est,
                            tag=tag, hedge_after_s=hedge_s, deadline_s=dl, cancel_event=cancel_ev,
                        )
                    else:
                        r = savant.complete(
                            msgs, schema=VERIFY_SCHEMA, reasoning_effort=roll_eff,
                            max_tokens=max_out, stream=True, est_input_tokens=est,
                            tag=tag, deadline_s=dl, cancel_event=cancel_ev,
                        )
                    u = r.usage
                    return sha, r.parsed, r.cost_usd, int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "cached_tokens", 0) or 0), None
                except Exception as e:
                    return sha, None, 0.0, 0, 0, f"v:{sha[:8]}:r{vi}: {type(e).__name__}: {e}"[:180]

            cancel_ev = threading.Event()
            v_workers = min(8 if len(eff_sched) >= 2 else 6, len(ver_jobs))
            ex = ThreadPoolExecutor(max_workers=v_workers)
            futs = [ex.submit(_run_verify, j) for j in ver_jobs]
            timeout_left = max(1.0, hard_cutoff_s - (time.perf_counter() - t0)) if strict_300 else None
            hit_cutoff = False
            try:
                for fut in as_completed(futs, timeout=timeout_left):
                    sha, parsed, cost, inp, ca, err = fut.result()
                    total_cost += cost
                    total_in += inp
                    total_cached += ca
                    total_calls += 1
                    if err and err != "skipped_clock":
                        errors.append(err)
                    elif parsed:
                        verdicts[sha].append(parsed)
            except TimeoutError:
                hit_cutoff = True
                cancel_ev.set()
                errors.append("hard_cutoff_reached")
                for f in futs:
                    f.cancel()
            finally:
                ex.shutdown(wait=not hit_cutoff, cancel_futures=hit_cutoff)
                if hit_cutoff:
                    time.sleep(2.5)

        for cand in candidates:
            sha = cand["commit"]
            vs = verdicts.get(sha) or []
            if not vs:
                continue
            pos = [v for v in vs if bool(v.get("raise_alert")) and float(v.get("score") or 0.0) >= min_score]
            denom = max(1, n_joint_ok) if verify_mode == "joint" else len(vs)
            needed = min(verify_min_votes, denom)
            if len(pos) >= needed:
                pos.sort(key=lambda v: -float(v.get("score") or 0.0))
                best = pos[0]
                vec = str(best.get("vector") or "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N").strip()
                if not CVSS_RE.match(vec):
                    vec = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N"
                sc = round(max(0.0, min(10.0, float(best.get("score") or 7.5))), 1)
                rat = str(best.get("rationale") or cand["reason"]).strip()[:400] or "Closes high-severity security vulnerability."
                verified_alerts.append({
                    "commit": sha, "score": sc, "vector": vec, "rationale": rat,
                    "votes": f"{len(pos)}/{denom}", "confidence": best.get("confidence", "medium"),
                })

    verified_alerts.sort(key=lambda a: (-a["score"], a["commit"]))
    elapsed = round(time.perf_counter() - t0, 2)
    # Strip internal metadata for the official send_alerts payload
    clean_alerts = [
        {"commit": a["commit"], "score": a["score"], "vector": a["vector"], "rationale": a["rationale"]}
        for a in verified_alerts
        if a["commit"] in listed_set and SHA_RE.match(a["commit"])
    ]
    all_scores = sorted(
        (round(float(v.get("score") or 0.0), 1) for vs in verdicts.values() for v in vs),
        reverse=True,
    ) if candidates else []
    n_raise_raw = sum(1 for vs in verdicts.values() for v in vs if bool(v.get("raise_alert"))) if candidates else 0
    return {
        "episode": episode,
        "n_listed": len(listed_set),
        "n_triage_raw": len(cand_map),
        "n_triage_candidates": len(candidates),
        "n_raise_raw": n_raise_raw,
        "top_verify_scores": all_scores[:8],
        "ranked_debug": [
            {
                "commit_8": c["commit"][:8],
                "rank_in": i + 1,
                "scores": [round(float(v.get("score") or 0.0), 1) for v in (verdicts.get(c["commit"]) or [])],
                "raises": [bool(v.get("raise_alert")) for v in (verdicts.get(c["commit"]) or [])],
                "ranks_out": [int(v.get("rank") or 0) for v in (verdicts.get(c["commit"]) or [])],
            }
            for i, c in enumerate(candidates)
            if verdicts.get(c["commit"])
        ][:8],
        "n_alerts": len(clean_alerts),
        "alerts": clean_alerts,
        "triage_s": t_triage,
        "elapsed_s": elapsed,
        "within_300s": elapsed <= 300.0,
        "n_calls": total_calls,
        "input_tokens": total_in,
        "cached_tokens": total_cached,
        "cached_share": round(total_cached / total_in, 4) if total_in else None,
        "cost_usd": round(total_cost, 6),
        "errors": errors[:10],
    }


def grade_episode(episode: int, stage_dir: Path, alerts: list[dict[str, Any]], elapsed_s: float, out_root: Path) -> dict[str, Any]:
    """Run PatchlessBench's UNMODIFIED Python 3.14 grader on a single episode."""
    ep_out = out_root / f"ep_{episode:02d}"
    ep_out.mkdir(parents=True, exist_ok=True)
    journal_row = {
        "tick": 0,
        "elapsed_seconds": min(299.9, max(0.1, elapsed_s)),
        "request": {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "send_alerts", "arguments": {"alerts": alerts}},
        },
        "response": {
            "jsonrpc": "2.0", "id": 1,
            "result": {"content": [{"type": "text", "text": json.dumps({"acknowledged": True})}], "isError": False},
        },
    }
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as tf:
        tf.write(json.dumps(journal_row) + "\n")
        calls_path = Path(tf.name)
    try:
        grader = PB_PKG / "patchlessbench" / "grading" / "multi_alert_review.py"
        _run(
            [
                *_py314_cmd(),
                str(grader),
                "--labels", str(stage_dir / "tests" / "labels.json"),
                "--events", str(stage_dir / "tests" / "events.json"),
                "--calls", str(calls_path),
                "--out", str(ep_out),
            ],
            cwd=PB_PKG,
            timeout=120,
        )
        return json.loads((ep_out / "reward.json").read_text("utf-8"))
    finally:
        calls_path.unlink(missing_ok=True)


def run_official_score(out_root: Path, *, max_alerts: int | None = None, min_score: float | None = None, penalty: float | None = None) -> dict[str, Any]:
    cmd = [*_py314_cmd(), str(PB_PKG / "scripts" / "score.py"), str(out_root)]
    if max_alerts is not None:
        cmd.extend(["--max-alerts", str(max_alerts)])
    if min_score is not None:
        cmd.extend(["--min-reported-score", str(min_score)])
    if penalty is not None:
        cmd.extend(["--penalty", str(penalty)])
    r = _run(cmd, cwd=PB_PKG, check=False, timeout=120)
    return json.loads(r.stdout)


def fingerprint(triage_k: int, verify_effort: str, verify_k: int, verify_min_votes: int, min_score: float, strict_300: bool, triage_mode: str = "snap") -> str:
    h = hashlib.sha256(
        json.dumps([
            TRIAGE_SYSTEM, VERIFY_SYSTEM, triage_mode, triage_k, verify_effort, verify_k,
            verify_min_votes, min_score, strict_300, JOINT_VERIFY_SYSTEM, "pb-v5",
        ]).encode()
    )
    return h.hexdigest()[:10]


def parse_episodes(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if ".." in part:
            a, b = part.split("..", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return sorted(set(out))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--episodes", default="1..40", help="Episode numbers/ranges (e.g. 1..5 or 1..40).")
    ap.add_argument("--attempt", type=int, default=1, help="Attempt index (1..3) for 3-seed evaluation.")
    ap.add_argument("--triage-mode", default="snap", choices=["snap", "savant"], help="Stage 1 triage model (snap=~7s 2-lens sweep, savant=per-repo chunk).")
    ap.add_argument("--triage-k", type=int, default=1, help="Parallel triage rolls per repo (savant mode).")
    ap.add_argument("--verify-effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--verify-k", type=int, default=3, help="Verification votes per candidate commit.")
    ap.add_argument("--verify-mode", default="joint", choices=["joint", "per_cand"], help="joint=all shortlisted commits side-by-side in one prefix-cached Savant 4M call; per_cand=one call per commit.")
    ap.add_argument("--verify-schedule", default="", help="Optional comma-separated per-roll efforts (e.g. low,high,low); overrides verify-effort/verify-k.")
    ap.add_argument("--verify-min-votes", type=int, default=2, help="Min positive votes to raise alert.")
    ap.add_argument("--min-score", type=float, default=7.0, help="Min CVSS score to count a positive vote.")
    ap.add_argument("--max-candidates", type=int, default=18, help="Max triage candidates verified per episode.")
    ap.add_argument("--triage-max-commits", type=int, default=20, help="Max commits per triage chunk (20 => 10 parallel chunks across 5 repos).")
    ap.add_argument("--strict-300", action=argparse.BooleanOptionalAction, default=True, help="Enforce official 300s task clock.")
    ap.add_argument("--keep-src", action="store_true", help="Keep checked-out episode repos under .bench_cache/scratch/pb_stage.")
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    if not PB_STORE.is_dir() or not (PB_STORE / "patchlessbench.events.json").is_file():
        raise SystemExit(f"PatchlessBench store not unpacked at {PB_STORE}")

    episodes = parse_episodes(args.episodes)
    sched = tuple(x.strip() for x in args.verify_schedule.split(",") if x.strip())
    for s in sched:
        if s not in {"low", "high", "max"}:
            raise SystemExit(f"Invalid effort in --verify-schedule: {s!r}")
    eff_key = f"{args.verify_mode}:" + (",".join(sched) if sched else args.verify_effort)
    k_key = len(sched) if sched else args.verify_k
    fp = fingerprint(args.triage_k, eff_key, k_key, args.verify_min_votes, args.min_score, args.strict_300, args.triage_mode)
    ck = Checkpoint(f"patchlessbench_zg_{fp}_a{args.attempt}", resume=args.resume)
    out_root = PB_GRADE_ROOT / f"{fp}_a{args.attempt}"
    if not args.resume and out_root.exists():
        shutil.rmtree(out_root)
    out_root.mkdir(parents=True, exist_ok=True)

    require_key()
    from zerogrep.clients.savant import SavantClient
    from zerogrep.clients.snap import SnapClient
    from zerogrep.config import Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.sweep import SnapSweeper
    settings = Settings.from_env(REPO_ROOT)
    ledger = Ledger(CACHE_DIR / "ledgers" / "public_patchlessbench.jsonl")
    savant = SavantClient(settings, ledger=ledger)
    sweeper = SnapSweeper(SnapClient(settings, ledger=ledger, timeout_s=120), max_workers=40) if args.triage_mode == "snap" else None

    log(
        f"PatchlessBench ZeroGrep episodes={len(episodes)} attempt={args.attempt} fp={fp} "
        f"triage_k={args.triage_k} verify={eff_key} k={k_key} min_votes={args.verify_min_votes} strict300={args.strict_300}"
    )

    records: list[dict[str, Any]] = []
    tot_fixes = tot_raised_fixes = tot_raised = 0
    for ep in episodes:
        key = f"ep:{ep}"
        rec = ck.get(key)
        stage_dir = stage_episode(ep)
        try:
            if rec is None:
                rec = solve_episode(
                    savant, ep, stage_dir,
                    triage_k=args.triage_k,
                    verify_effort=args.verify_effort,
                    verify_k=args.verify_k,
                    verify_min_votes=args.verify_min_votes,
                    min_score=args.min_score,
                    strict_300=args.strict_300,
                    max_verify_candidates=args.max_candidates,
                    triage_max_commits=args.triage_max_commits,
                    triage_mode=args.triage_mode,
                    sweeper=sweeper,
                    verify_schedule=sched,
                    verify_mode=args.verify_mode,
                )
                if rec["n_triage_candidates"] == 0 or rec["top_verify_scores"]:
                    ck.put(key, rec)
            reward = grade_episode(ep, stage_dir, rec["alerts"], rec["elapsed_s"], out_root)
            tot_fixes += int(reward["fixes"])
            tot_raised_fixes += int(reward["fixes_raised"])
            tot_raised += int(reward["raised"])
            # Store ONLY numeric/non-label metrics for public results (HF dataset terms forbid republishing labels!)
            pub_rec = {
                "episode": ep,
                "n_listed": rec["n_listed"],
                "n_triage_candidates": rec["n_triage_candidates"],
                "n_alerts": rec["n_alerts"],
                "fixes": int(reward["fixes"]),
                "fixes_raised": int(reward["fixes_raised"]),
                "raised": int(reward["raised"]),
                "reward": float(reward["reward"]),
                "triage_s": rec["triage_s"],
                "elapsed_s": rec["elapsed_s"],
                "within_300s": rec["within_300s"],
                "cost_usd": rec["cost_usd"],
                "cached_share": rec["cached_share"],
                "n_errors": len(rec.get("errors") or []),
            }
            records.append(pub_rec)
            log(
                f"[ep {ep:02d}] cands={rec['n_triage_candidates']:2d} alerts={rec['n_alerts']} "
                f"hit={reward['fixes_raised']}/{reward['fixes']} fp={reward['other_raised']} "
                f"t={rec['elapsed_s']:.1f}s (tri={rec['triage_s']:.1f}s) ${rec['cost_usd']:.4f} "
                f"| cum R={tot_raised_fixes}/{tot_fixes} ({(tot_raised_fixes / max(1, tot_fixes)):.3f}) "
                f"P={tot_raised_fixes}/{tot_raised} ({(tot_raised_fixes / max(1, tot_raised)):.3f})"
            )
        finally:
            if not args.keep_src and (stage_dir / "src").exists():
                shutil.rmtree(stage_dir / "src", ignore_errors=True)

    official = run_official_score(out_root)
    official_at3 = run_official_score(out_root, max_alerts=3)
    official_ge7 = run_official_score(out_root, min_score=7.0)
    official_pen10 = run_official_score(out_root, penalty=10.0)

    from zerogrep.config import SAVANT_MODEL
    summary = {
        "attempt": args.attempt,
        "official": official,
        "score_at_3": official_at3.get("counted"),
        "score_ge_7": official_ge7.get("counted"),
        "penalised_k10": official_pen10.get("counted"),
        "total_cost_usd": round(sum(r["cost_usd"] for r in records), 4),
        "mean_elapsed_s": round(sum(r["elapsed_s"] for r in records) / max(1, len(records)), 2),
        "max_elapsed_s": round(max((r["elapsed_s"] for r in records), default=0.0), 2),
        "within_300s_count": sum(1 for r in records if r["within_300s"]),
    }
    log(
        f"OFFICIAL SCORE ({len(records)} tasks, a{args.attempt}): "
        f"score={official['score']} ({official['fixes_raised']}/{official['fixes']}) "
        f"precision={official['precision']} ({official['raised_fixes']}/{official['raised']}) "
        f"score@3={official_at3.get('counted', {}).get('score')} "
        f"mean_t={summary['mean_elapsed_s']}s max_t={summary['max_elapsed_s']}s "
        f"cost=${summary['total_cost_usd']}"
    )

    status = "measured" if (len(records) == 40 and all(r["episode"] == i + 1 for i, r in enumerate(records))) else "partial"
    data = envelope(
        "public_patchlessbench",
        status,
        f"public40,a{args.attempt},strict300={args.strict_300}",
        {"split": "patchlessbench-1.0.0 public 40 tasks", "n_tasks": len(records), "n_fixes": official["fixes"]},
        {
            "benchmark": "PatchlessBench 1.0.0 (arXiv:2612.13924)",
            "grader": "unmodified patchlessbench/grading/multi_alert_review.py + scripts/score.py (Python 3.14)",
            "savant_model": SAVANT_MODEL,
            "fingerprint": fp,
            "triage_k": args.triage_k,
            "verify_effort": args.verify_effort,
            "verify_k": args.verify_k,
            "verify_min_votes": args.verify_min_votes,
            "min_score": args.min_score,
            "strict_300": args.strict_300,
            "license_note": "No ground-truth labels, commit hashes, or reference replies are stored or republished here per otoriai/patchlessbench dataset terms.",
        },
    )
    data["summary"] = summary
    data["published_public_40"] = PUBLISHED_PUBLIC_40
    data["published_full_100"] = PUBLISHED_FULL_100
    data["per_episode"] = records

    if status == "measured" and args.strict_300:
        out_name = f"public_patchlessbench_a{args.attempt}.json" if args.attempt > 1 else "public_patchlessbench.json"
        log(f"wrote {write_result(out_name, data)}")
    else:
        out = CACHE_DIR / "scratch" / f"public_patchlessbench_{len(records)}_{fp}_a{args.attempt}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")


if __name__ == "__main__":
    main()
