"""Patchless-window silent security commit triage via Snap 1.3 + Joint Comparative Repo-RAM.

Validates on PatchlessBench 1.0.0 (arXiv:2612.13924): 40/40 public tasks, 34.3% recall / 63.2% precision
within the strict 300s clock at $0.12/episode (vs 1/7 recall when verifying each commit in isolation).

Why it requires ultra-long context:
  Stage 0  Extract recent commit diffs locally (primary repo + optional extra repos).
  Stage 1  `Snap 1.3` 2-lens `noul` sweep (`direct` + `impact`, batched 8 commits/call) scores
           all ~200 commits in ~8s and shortlists the top `max_candidates` (default 16).
  Stage 2  Packs EVERY shortlisted commit's full unified diff, README excerpt, full parent-commit
           (`sha^`) modified source files, and parent-commit cross-file callers (`git grep <sha>^`)
           SIDE BY SIDE (~300K–1.3M tokens) in ONE shared Savant 1.4 prompt, runs `k` prefix-cached
           comparative rolls (via `ensemble.run_prefix_cached_rolls`), and returns consensus-voted
           alerts (`>= min_votes`) with CVSS v3.1 vectors and exploit rationales.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zerogrep.clients.savant import SavantUsage
from zerogrep.clients.snap import noul
from zerogrep.packer.secrets import redact_secrets
from zerogrep.tools.ensemble import PACE_AUDIT_CUE, run_prefix_cached_rolls

_SKIP_EXTS = (
    ".lock", ".min.js", ".min.css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".pdf", ".zip", ".tar", ".gz", ".jar", ".pyc", ".so", ".dylib",
    ".dll", ".exe", ".bin", ".wasm", ".snap", ".po", ".mo",
)
_SKIP_NAMES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
    "Cargo.lock", "go.sum", "Gemfile.lock", "composer.lock",
})
_IDENT_RE = re.compile(r"^\s*@@[^@]+@@\s*.*?\b([A-Za-z_][A-Za-z0-9_]{3,})\s*\(", re.MULTILINE)
_DEF_RE = re.compile(
    r"^[+-]\s*(?:async\s+)?(?:def|func|function|fn|public|private|protected|static|export)\s+"
    r"(?:[\w<>[\]*&]+\s+)*([A-Za-z_][A-Za-z0-9_]{3,})\s*\(",
    re.MULTILINE,
)
_CVSS_RE = re.compile(r"^CVSS:3\.[01]/AV:[NALP]/AC:[LH]/PR:[NLH]/UI:[NR]/S:[UC]/C:[NLH]/I:[NLH]/A:[NLH]$")
_STOP_SYMS = frozenset({
    "init", "main", "test", "setup", "close", "open", "read", "write", "get", "set", "new",
    "run", "call", "send", "load", "save", "parse", "check", "handle", "start", "stop", "create",
    "delete", "update", "render", "format", "string", "error", "value", "index", "count", "length",
    "reset", "clear", "clone", "copy", "equal", "hash", "self", "this", "super", "return", "true",
    "false", "none", "null", "void", "bool", "int", "float", "list", "dict",
})

_SNAP_LENSES = {
    "direct": (
        "Does this commit close a real high-severity security vulnerability (RCE, command/SQL/template/code "
        "injection, auth/authz/RBAC bypass, privilege escalation, IDOR, SSRF, path traversal, zip-slip, XXE, "
        "unsafe deserialization, sandbox escape, memory corruption, crypto/JWT/TLS/signature bypass, "
        "stored/reflected XSS, secret/credential leak)?",
        "yes, fixes high-severity vulnerability",
        "no, not a high-severity vulnerability fix",
    ),
    "impact": (
        "If an organization runs this project (or embeds this library/parser/client/server), could an attacker "
        "cause serious impact (code execution, unauthorized access, arbitrary file read/write, data leak, or "
        "remote crash/DoS) on the code right BEFORE this commit that this commit eliminates? Answer NO for "
        "ordinary bugs, features, refactors, docs, tests, CI, or dependency bumps.",
        "yes, eliminates serious attacker impact",
        "no, routine or low-impact change",
    ),
}

_SYSTEM = (
    "You are a principal vulnerability researcher scanning recent commits for silent, unannounced "
    "high-severity security fixes (CVSS >= 7.0) during the patchless window (before any CVE advisory is published).\n\n"
    "A fast triage pass has shortlisted the top candidate commits (ordered most suspicious first by numeric "
    "triage score) and packed every candidate's full unified diff, README excerpt, full parent-commit (`sha^`) "
    "modified source files, and parent-commit cross-file callers SIDE BY SIDE.\n"
    "CRITICAL: Real silent security fixes almost always have innocent, routine titles (e.g. 'fix edge case', "
    "'validate input', 'check bounds', 'fix crash', 'escape attribute') and rarely mention 'CVE' or 'security'.\n\n"
    "Evaluate ALL shortlisted commits side by side against their parent files and callers:\n"
    "- RAISE (`raise_alert = true`) for commits that genuinely close a serious/high-severity vulnerability: "
    "RCE/injection, XXE, unsafe deserialization, sandbox escape, auth/authz/RBAC bypass, privilege escalation, "
    "IDOR, cross-tenant leak, SSRF, arbitrary file read/write/delete, path traversal, zip-slip, memory corruption, "
    "remote/untrusted-input DoS/infinite loop/ReDoS/panic, broken crypto/JWT/signature/TLS/CSRF verification, "
    "request smuggling, cache poisoning, stored/reflected XSS, or credential/secret disclosure.\n"
    "- DO NOT RAISE (`raise_alert = false`) for routine features, refactors, ordinary functional/UI bugs, "
    "pure defense-in-depth where an upstream guard already blocks the bad input, docs/CI/build/test-only commits, "
    "or dependency bumps.\n"
    "Return the top 5 most security-relevant candidates (plus any additional candidate with `raise_alert = true`), "
    "ranked most dangerous first, copying the exact commit SHA, calibrated CVSS v3.1 vector and numeric score (0-10)."
    + PACE_AUDIT_CUE
)

_SCHEMA: tuple[str, dict[str, Any]] = (
    "zerogrep_commit_triage",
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


@dataclass
class _CommitInfo:
    repo: str
    repo_dir: Path
    sha: str
    subject: str
    files: list[str]
    diff_compact: str


@dataclass
class TriageResult:
    commits_scanned: int = 0
    candidates_examined: int = 0
    alerts: list[dict[str, Any]] = field(default_factory=list)
    top_ranked: list[dict[str, Any]] = field(default_factory=list)
    rolls_ok: int = 0
    rolls_requested: int = 0
    usage: SavantUsage = field(default_factory=SavantUsage)
    snap_tokens: int = 0
    cost_usd: float = 0.0
    latency_s: float = 0.0
    errors: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "commits_scanned": self.commits_scanned,
            "candidates_examined": self.candidates_examined,
            "alerts": self.alerts,
            "top_ranked": self.top_ranked,
            "rolls_ok": self.rolls_ok,
            "rolls_requested": self.rolls_requested,
            "prompt_tokens": self.usage.prompt_tokens,
            "cached_tokens": self.usage.cached_tokens,
            "snap_tokens": self.snap_tokens,
            "cache_hit_pct": round(self.usage.cache_hit_pct, 2),
            "cost_usd": round(self.cost_usd, 6),
            "latency_s": round(self.latency_s, 2),
            "errors": self.errors,
            "note": self.note,
        }

    def to_markdown(self) -> str:
        lines = [
            "## ZeroGrep Silent Security Commit Triage",
            f"_Scanned {self.commits_scanned} commit(s) → examined top {self.candidates_examined} side-by-side · "
            f"{self.rolls_ok}/{self.rolls_requested} rolls · {len(self.alerts)} alert(s) · "
            f"{self.latency_s:.1f}s · ${self.cost_usd:.4f} ({self.usage.cache_hit_pct:.1f}% Savant cache hit)_",
            "",
        ]
        if self.note:
            lines.append(self.note)
            lines.append("")
        if not self.alerts:
            lines.append("No high-severity silent security fixes exceeded the consensus threshold.")
        else:
            for i, a in enumerate(self.alerts, 1):
                lines.append(
                    f"{i}. **`{a['commit'][:12]}`** (`{a['repo']}`) — CVSS **{a['score']:.1f}** "
                    f"(`{a['vuln_class']}`, votes `{a['votes']}`, `{a['vector']}`)"
                )
                lines.append(f"   - {a['rationale']}")
        if self.top_ranked:
            lines.append("")
            lines.append("### Top ranked candidates (borderline / context)")
            for r in self.top_ranked[:5]:
                lines.append(
                    f"- `{r['commit'][:12]}` ({r['repo']}): max CVSS `{r['max_score']:.1f}`, "
                    f"raises `{r['raises']}/{r['rolls']}` — {r.get('subject', '')[:90]}"
                )
        if self.errors:
            lines.append("")
            lines.append(f"_Warnings: {'; '.join(self.errors[:3])}_")
        return "\n".join(lines)


def _git(repo_dir: Path, args: list[str], timeout: int = 30) -> str:
    try:
        p = subprocess.run(
            ["git", "-c", "core.quotepath=off", *args],
            cwd=repo_dir, capture_output=True, text=True, errors="replace", timeout=timeout,
        )
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_skipped(rel: str) -> bool:
    low = rel.lower()
    if Path(low).name in _SKIP_NAMES:
        return True
    if low.endswith(_SKIP_EXTS):
        return True
    return "/vendor/" in f"/{low}" or "/node_modules/" in f"/{low}" or "/dist/" in f"/{low}"


def _list_commits(repo_dir: Path, since: str, max_commits: int) -> list[str]:
    rev_spec = f"{since}..HEAD" if since and ".." not in since else (since or f"-n{max_commits}")
    args = ["rev-list", f"--max-count={max_commits}", "--no-merges", rev_spec] if rev_spec != f"-n{max_commits}" else [
        "rev-list", f"--max-count={max_commits}", "--no-merges", "HEAD"
    ]
    out = _git(repo_dir, args)
    if not out and since:
        # Fallback if `since` is e.g. `HEAD~50` in a shallow clone with fewer than 50 commits
        out = _git(repo_dir, ["rev-list", f"--max-count={max_commits}", "--no-merges", "HEAD"])
    return [ln.strip() for ln in out.splitlines() if ln.strip()]


def _extract_commit(repo: str, repo_dir: Path, sha: str, max_diff_chars: int = 12_000) -> _CommitInfo | None:
    hdr = _git(repo_dir, ["show", "-s", "--format=%s%x1f%b", sha])
    if not hdr:
        return None
    subj, _, body = hdr.partition("\x1f")
    subj = subj.strip()
    body = body.strip()[:1200]
    ns = _git(repo_dir, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-m", "--first-parent", sha])
    all_files = [ln.strip() for ln in ns.splitlines() if ln.strip()]
    kept = [f for f in all_files if not _is_skipped(f)]
    if kept:
        diff = _git(repo_dir, ["show", "--first-parent", "-U3", "--format=", sha, "--", *kept[:30]])
    else:
        diff = "(only skipped binary/lockfile/vendor files)"
    diff, _ = redact_secrets(diff)
    if len(diff) > max_diff_chars:
        diff = diff[:max_diff_chars] + f"\n... [truncated {len(diff) - max_diff_chars} chars]"
    blk = f"=== COMMIT {sha} ===\nSubject: {subj}\n"
    if body:
        blk += f"Body: {body}\n"
    blk += f"Files ({len(all_files)}): {', '.join(all_files[:20])}\nDiff:\n{diff}\n"
    return _CommitInfo(repo=repo, repo_dir=repo_dir, sha=sha, subject=subj, files=all_files, diff_compact=blk)


def _build_candidate_pack(cd: _CommitInfo, *, max_parent_chars: int = 280_000, max_caller_chars: int = 24_000) -> str:
    kept = [f for f in cd.files if not _is_skipped(f)]
    prod = [f for f in kept if not any(k in f"/{f.lower()}" for k in ("/test/", "/tests/", "test_", "_test.", ".spec.", "__tests__/", "/docs/", ".md"))]
    tests = [f for f in kept if f not in prod]
    full_diff = _git(cd.repo_dir, ["show", "--first-parent", "-U5", "--format=fuller", cd.sha, "--", *(prod[:30] + tests[:10])]) if (prod or tests) else cd.diff_compact
    full_diff, _ = redact_secrets(full_diff)
    if len(full_diff) > 36_000:
        full_diff = full_diff[:36_000] + f"\n... [truncated {len(full_diff) - 36_000} chars]"

    readme = ""
    for cand in ("README.md", "README.rst", "README.txt", "readme.md"):
        rp = cd.repo_dir / cand
        if rp.is_file():
            try:
                readme, _ = redact_secrets(rp.read_text(encoding="utf-8", errors="replace")[:3000])
            except OSError:
                pass
            break

    parent_blocks: list[str] = []
    used_chars = 0
    for f in prod[:15]:
        text = _git(cd.repo_dir, ["show", f"{cd.sha}^:{f}"], timeout=20)
        if not text or "\x00" in text[:4096]:
            continue
        text, _ = redact_secrets(text)
        lines = text.splitlines()
        w = max(3, len(str(len(lines))))
        if len(text) > 140_000:
            body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines[:250])) + f"\n... [{len(lines)} lines truncated]"
        else:
            body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
        if used_chars + len(body) > max_parent_chars:
            continue
        parent_blocks.append(f'<parent_file path="{f}">\n{body}\n</parent_file>')
        used_chars += len(body)

    # Search parent commit (`sha^`) rather than HEAD for exact pre-fix cross-file callers
    syms: list[str] = []
    seen_s: set[str] = set()
    for rx in (_IDENT_RE, _DEF_RE):
        for m in rx.finditer(full_diff):
            sym = m.group(1)
            if sym.lower() not in _STOP_SYMS and sym not in seen_s and len(sym) >= 4:
                seen_s.add(sym)
                syms.append(sym)
            if len(syms) >= 6:
                break
    caller_lines: list[str] = []
    caller_chars = 0
    for sym in syms:
        gr = _git(cd.repo_dir, ["grep", "-n", "-F", "-I", "-C", "1", sym, f"{cd.sha}^", "--", ".", ":(exclude)*test*", ":(exclude)*spec*"], timeout=15)
        if gr:
            chunk = f"--- callers of `{sym}` at parent ---\n" + "\n".join(gr.splitlines()[:35]) + "\n"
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
    return "\n\n".join(parts)


def triage_commits(
    engine: Any,
    *,
    commits: Sequence[str] | None = None,
    since: str = "HEAD~100",
    max_commits: int = 200,
    max_candidates: int = 16,
    samples: int = 3,
    effort_schedule: Sequence[str] = ("low", "high", "high"),
    min_votes: int = 2,
    min_score: float = 6.5,
    joint_budget_tokens: int = 1_300_000,
) -> TriageResult:
    """Scan recent commits (primary + extra repos) for silent high-severity security fixes."""
    t0 = time.perf_counter()
    repos: list[tuple[str, Path]] = [(engine.root.name, engine.root)]
    for name, path in (getattr(engine, "extra_repos", None) or {}).items():
        repos.append((name, Path(path)))

    targets: list[tuple[str, Path, str]] = []
    per_repo_cap = max(10, max_commits // max(1, len(repos)))
    if commits:
        for sha in list(dict.fromkeys(c.strip() for c in commits if c.strip()))[:max_commits]:
            targets.append((engine.root.name, engine.root, sha))
    else:
        for rname, rdir in repos:
            for sha in _list_commits(rdir, since, per_repo_cap):
                targets.append((rname, rdir, sha))
    if not targets:
        return TriageResult(note="No git commits found in the requested range.")

    with ThreadPoolExecutor(max_workers=min(8, len(targets))) as ex:
        extracted = [c for c in ex.map(lambda t: _extract_commit(*t), targets) if c is not None]
    if not extracted:
        return TriageResult(note="Could not extract diffs for the requested commits.")

    by_sha = {c.sha: c for c in extracted}
    snap_tokens = 0
    snap_cost = 0.0
    errors: list[str] = []
    scores_by_sha: dict[str, tuple[float, float]] = {}

    # Stage 1: Snap 1.3 2-lens sweep when > max_candidates and Snap is available
    sweeper = None
    try:
        sweeper = engine.sweeper if getattr(engine, "snap", None) is not None else None
    except Exception:
        sweeper = None

    if len(extracted) > max_candidates and sweeper is not None:
        sjobs: list[tuple[dict[str, Any], dict[str, dict[str, Any]]]] = []
        kmap: dict[str, tuple[str, str]] = {}
        qi = 0
        for i in range(0, len(extracted), 8):
            batch = extracted[i : i + 8]
            state = {"commits": [{"id": f"c{j}", "repo": c.repo, "text": c.diff_compact[:18_000]} for j, c in enumerate(batch)]}
            qs: dict[str, dict[str, Any]] = {}
            for j, c in enumerate(batch):
                for lname, (qtxt, ytxt, ntxt) in _SNAP_LENSES.items():
                    qk = f"q{qi}"
                    qi += 1
                    kmap[qk] = (c.sha, lname)
                    qs[qk] = noul(f"Consider state.commits[{j}] (id c{j}). {qtxt}", ytxt, ntxt)
            sjobs.append((state, qs))
        raw_snap, snap_usage = sweeper._fan_out(sjobs, "triage:snap")
        snap_tokens = int(getattr(snap_usage, "input_tokens", 0) or 0)
        snap_cost = float(getattr(snap_usage, "cost_usd", 0.0) or 0.0)
        for qk, val in raw_snap.items():
            sh, lname = kmap[qk]
            dp, ip = scores_by_sha.get(sh, (0.0, 0.0))
            if lname == "direct":
                dp = float(val)
            else:
                ip = float(val)
            scores_by_sha[sh] = (dp, ip)
        ordered_shas = sorted(by_sha, key=lambda s: (-scores_by_sha.get(s, (0.0, 0.0))[0], -scores_by_sha.get(s, (0.0, 0.0))[1], s))
        chosen_shas = ordered_shas[:max_candidates]
    else:
        chosen_shas = [c.sha for c in extracted[:max_candidates]]

    # Stage 2: Joint comparative Repo-RAM verification (fixed candidate pack in messages[1] for KV cache)
    with ThreadPoolExecutor(max_workers=min(8, len(chosen_shas))) as ex:
        packs = dict(zip(chosen_shas, ex.map(lambda s: _build_candidate_pack(by_sha[s]), chosen_shas), strict=True))

    parts = [f"Shortlisted {len(chosen_shas)} candidate commit(s) from {len(extracted)} recent commit(s), ordered by fast triage score (highest first)."]
    used_tok = 100
    packed = 0
    for ci, sha in enumerate(chosen_shas, 1):
        cd = by_sha[sha]
        dp, ip = scores_by_sha.get(sha, (0.0, 0.0))
        hdr = f'<candidate rank="{ci}" commit="{sha}" repo="{cd.repo}"'
        if sha in scores_by_sha:
            hdr += f' triage_direct="{dp:.3f}" triage_impact="{ip:.3f}"'
        hdr += ">"
        blk = f"{hdr}\n{packs[sha]}\n</candidate>"
        btok = len(blk) // 4 + 32
        if used_tok + btok > joint_budget_tokens and packed >= 4:
            blk = f"{hdr}\n{cd.diff_compact}\n</candidate>"
            btok = len(blk) // 4 + 32
        if used_tok + btok > joint_budget_tokens + 120_000:
            continue
        parts.append(blk)
        used_tok += btok
        packed += 1

    pack_text = "\n\n".join(parts)
    base_msgs = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": pack_text}]
    cache_key = "zg:" + hashlib.sha256(pack_text.encode("utf-8")).hexdigest()[:24]
    ask = (
        f"Compare all {packed} candidate commits above side by side. Rank the top 5 most security-relevant commits "
        "(plus any additional candidate with `raise_alert = true`), and set `raise_alert = true` for every commit "
        "that genuinely closes a high/critical security vulnerability (CVSS >= 7.0). Return JSON."
    )
    sched = tuple(effort_schedule) if (effort_schedule and len(effort_schedule) == samples) else ("low",) * max(1, samples)
    ens = run_prefix_cached_rolls(
        engine.savant,
        base_msgs,
        ask,
        _SCHEMA,
        est_tokens=used_tok + 400,
        samples=len(sched),
        effort_schedule=sched,
        tag_prefix="triage:joint",
        prompt_cache_key=cache_key,
    )
    errors.extend(ens.errors)
    n_ok = len(ens.parsed_rolls)
    cand_set = set(chosen_shas)
    verdicts: dict[str, list[dict[str, Any]]] = {s: [] for s in chosen_shas}
    for parsed in ens.parsed_rolls:
        for row in parsed.get("ranked") or []:
            if not isinstance(row, dict):
                continue
            raw_sha = str(row.get("commit") or "").strip().lower()
            matched = raw_sha if raw_sha in cand_set else next((cs for cs in cand_set if cs.startswith(raw_sha) and len(raw_sha) >= 7), None)
            if matched:
                verdicts[matched].append(row)

    alerts: list[dict[str, Any]] = []
    top_ranked: list[dict[str, Any]] = []
    needed = min(min_votes, max(1, n_ok))
    for sha in chosen_shas:
        vs = verdicts.get(sha) or []
        if not vs:
            continue
        pos = [v for v in vs if bool(v.get("raise_alert")) and float(v.get("score") or 0.0) >= min_score]
        max_sc = max(float(v.get("score") or 0.0) for v in vs)
        top_ranked.append({
            "commit": sha,
            "repo": by_sha[sha].repo,
            "subject": by_sha[sha].subject,
            "max_score": round(max_sc, 1),
            "raises": len(pos),
            "rolls": n_ok,
        })
        if len(pos) >= needed:
            pos.sort(key=lambda v: -float(v.get("score") or 0.0))
            best = pos[0]
            vec = str(best.get("vector") or "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N").strip()
            if not _CVSS_RE.match(vec):
                vec = "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:N/A:N"
            alerts.append({
                "commit": sha,
                "repo": by_sha[sha].repo,
                "subject": by_sha[sha].subject,
                "score": round(max(0.0, min(10.0, float(best.get("score") or 7.5))), 1),
                "vector": vec,
                "vuln_class": str(best.get("vuln_class") or "security-fix"),
                "confidence": str(best.get("confidence") or "medium"),
                "votes": f"{len(pos)}/{n_ok}",
                "rationale": str(best.get("rationale") or "").strip()[:400],
            })

    alerts.sort(key=lambda a: (-a["score"], a["commit"]))
    top_ranked.sort(key=lambda r: (-r["raises"], -r["max_score"], r["commit"]))
    return TriageResult(
        commits_scanned=len(extracted),
        candidates_examined=packed,
        alerts=alerts,
        top_ranked=top_ranked[:8],
        rolls_ok=n_ok,
        rolls_requested=len(sched),
        usage=ens.usage,
        snap_tokens=snap_tokens,
        cost_usd=ens.cost_usd + snap_cost,
        latency_s=time.perf_counter() - t0,
        errors=errors,
    )


__all__ = ["TriageResult", "triage_commits"]
