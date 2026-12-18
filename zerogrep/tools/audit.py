"""Whole-repo multi-roll auditing primitives built on SubQ Savant 1.4 prefix caching.

Exposes the exact Repo-RAM pipelines validated in ZeroGrep's public benchmarks:
  * `review_pr`          - whole-repo / dependency-aware PR & working-tree diff review
                           (prefix-cache-stable: `<repository>` FIRST, `<pr_diff>` TAIL;
                           reuses `engine.session` when already warm; supports Bugbot-style
                           diff shuffling + `n=k` native multi-sample + vote-annotated verify).
  * `audit_security`     - attacker-reachable source-to-sink vulnerability audit over the full
                           repository (or `under` subtree), using `build_two_regime_pack`
                           (Snap security lenses + 1-hop graph expansion) on >2.6M-token repos.
  * `extract_repo_spans` - exact line-span & symbol extraction over located or explicit files,
                           returning structured dicts + symbol/quote markdown.

All three run 100% on SubQ (Savant 1.4 + optional Snap 1.3) and run Gate 1 disk line-number
grounding against the live repository.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zerogrep.clients.savant import SavantUsage
from zerogrep.packer.canonical import DATA_EXTS, MANIFEST_NAMES, T3, classify
from zerogrep.packer.secrets import decode_text, read_text_file, redact_secrets, skip_reason_for_path
from zerogrep.tokens import TokenCounter
from zerogrep.tools.ensemble import (
    PACE_AUDIT_CUE,
    PACE_VERIFY_CUE,
    acc_usage,
    annotate_votes,
    build_two_regime_pack,
    dedup_union_findings,
    read_working_diff,
    run_prefix_cached_rolls,
    shuffle_unified_diff,
    verify_with_fallback,
)

MAX_WHOLE_REPO_TOKENS = 2_600_000
MAX_FILE_BYTES = 512_000
MAX_DATA_BYTES = 32_768
MAX_DIFF_CHARS = 600_000

_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "vendor", "dist", "build",
    "target", "out", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".next", ".nuxt", ".turbo", ".bench_cache", ".zerogrep", "coverage", ".tox",
})
_SKIP_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".svg",
    ".woff", ".woff2", ".ttf", ".eot", ".otf", ".mp4", ".mp3", ".wav",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".pdf",
    ".lock", ".min.js", ".min.css", ".map", ".sqlite", ".db", ".jar",
    ".class", ".pyc", ".so", ".dylib", ".dll", ".exe", ".bin", ".wasm",
})
_DIFF_FILE_RE = re.compile(r'^diff --git (?:"a/(.+?)"|a/(.+?)) (?:"b/(.+?)"|b/(.+?))$', re.M)
_TYPE_ALIASES = {
    "regex-dos": "redos",
    "ssti": "template-injection",
    "sqli": "sql-injection",
    "cmdi": "command-injection",
    "cross-site-scripting": "xss",
    "directory-traversal": "path-traversal",
}

PR_REVIEW_INSTRUCTIONS = (
    "You are a principal staff software engineer reviewing a production pull request or working-tree diff.\n\n"
    "Catch EVERY real, actionable defect introduced or exposed by the diff (also check any repository convention "
    "files such as `AGENTS.md`, `CLAUDE.md`, `.cursorrules`, or `CONTRIBUTING.md` if present in the repository):\n"
    "- `bug`: wrong variable/field/operator, inverted condition, off-by-one, missing return, null/nil dereference, "
    "wrong edge-case handling, swallowed errors, broken fallback/default, bad regex/SQL/filter/pagination/timezone logic.\n"
    "- `security`: missing auth/authz/tenant/ownership check, SQLi/XSS/SSRF/path traversal/injection, weak/broken crypto "
    "or comparison, secret/PII leakage, unsafe deserialization/eval, open redirect, bypassable validation.\n"
    "- `concurrency`: race conditions, TOCTOU, shared mutable state without locking, deadlock, stale cache invalidation, "
    "non-atomic multi-step updates, resource/connection/timer/goroutine leaks, missing transaction boundaries.\n"
    "- `data`: broken schema/migration hazards, truncated/corrupted data, unhandled partial failure, encoding/serialization bugs.\n"
    "- `api`: broken backwards compatibility, mismatched caller/callee signature or return type (check the supplied repository context!), "
    "missing/dropped kwargs or required fields.\n"
    "- `perf`: unbounded loops/allocations/queries, N+1 queries on hot paths, missing timeouts/limits, O(n^2) on large inputs, blocking I/O in async path.\n"
    "- `test_gap`: ONLY when a new/changed non-trivial behavior or critical bug fix has a clearly broken, misleading, or completely missing test for an edge case that can regress.\n"
    "- `doc_defect`: ONLY when user-facing docs, docstrings, CLI help, or type annotations directly contradict the changed code (not phrasing/typo nits).\n\n"
    "Strict discipline:\n"
    "- Skip style nits, naming preferences, formatting, unused imports, 'consider adding logging', or generic refactoring advice.\n"
    "- Do NOT report speculative issues without concrete evidence in the diff or surrounding repository code.\n"
    "- Do NOT duplicate the same underlying bug across multiple findings.\n"
    "- Ground every finding in exact project-relative file paths, symbols, 1-based line numbers, and a concrete failure trigger."
    + PACE_AUDIT_CUE
)

PR_VERIFY_INSTRUCTIONS = (
    "You are the final review editor deciding which candidate PR review findings to post.\n"
    "Each candidate below carries `votes` / `of_rolls` (how many independent passes flagged the same issue) "
    "over the EXACT SAME repository and diff above:\n"
    "1. Verify each claim against the actual diff and surrounding numbered source lines above.\n"
    "2. DROP any finding that misreads the code (already guarded or fixed elsewhere), is a style nit/speculative "
    "suggestion, or is a pre-existing issue untouched by the diff.\n"
    "3. Require stronger, direct code-level proof for solo (`votes=1`) findings; treat `votes >= 2` as strong corroboration "
    "(still drop if actually false on close reading).\n"
    "4. MERGE duplicates pointing to the same root cause into ONE crisp, self-contained finding stating exact file path, "
    "1-based line number, symbol, concrete failure trigger, and minimal fix.\n"
    "5. Set `confidence`: `high` (certain real defect with concrete trigger), `medium` (solid real defect), or `low` (weak/speculative)."
    + PACE_VERIFY_CUE
)

SEC_AUDIT_INSTRUCTIONS = (
    "You are a principal security researcher performing a source-code reachability audit.\n"
    "Identify ALL security vulnerabilities genuinely reachable through the application's production source code.\n"
    "Trace attacker-controlled input from entry (`source`) through every key intermediate assignment, call, route dispatch, "
    "or render hop (`intermediate`) to the dangerous operation (`sink`).\n\n"
    "Rules:\n"
    "- Report ONE distinct (source, sink) vulnerability flow per finding. NEVER merge two separate endpoints/flows/occurrences "
    "into one finding, and NEVER duplicate the same flow as separate wrapper and inner-callee findings.\n"
    "- Use exact project-relative paths and 1-based line numbers matching the line-number prefixes shown.\n"
    "- Skip configuration-only nits, test-only code, dead code, properly sanitized/parameterized paths, and speculative findings "
    "with no reachable attacker-controlled input.\n"
    "- Use canonical types: sql-injection, xss, path-traversal, command-injection, code-injection, ssrf, csrf, open-redirect, "
    "hardcoded-credentials, prototype-pollution, improper-type-validation, mass-assignment, template-injection (not xss for "
    "server-side templates), insecure-deserialization, idor, xxe, redos, nosql-injection, log-injection, header-injection, "
    "origin-validation-error, information-exposure, insecure-cryptography, insecure-transport, broken-access-control, "
    "broken-authentication, zip-slip."
    + PACE_AUDIT_CUE
)

SEC_VERIFY_INSTRUCTIONS = (
    "You are the final security triage reviewer verifying candidate findings (annotated with `votes` / `of_rolls` "
    "from independent passes over the EXACT SAME codebase above):\n"
    "1. Check exact lines in the numbered files above.\n"
    "2. KEEP ONLY findings where attacker-controlled input genuinely reaches the sink in production code without effective sanitization/validation/auth.\n"
    "3. DROP false positives (missing sink, parameterized/sanitized, dead code, static values, test-only, speculative/config-only nits).\n"
    "4. MERGE duplicate findings describing the same (source, sink) flow (including wrapper vs inner-helper dupes or synonyms like regex-dos/redos). "
    "SPLIT any entry that lumped two distinct endpoints/sinks into one.\n"
    "5. Set `confidence`: `high` (proven end-to-end), `medium` (strong reachable flow), or `low` (uncertain/partial)."
    + PACE_VERIFY_CUE
)

# Backwards-compatible aliases
PR_REVIEW_SYSTEM = PR_REVIEW_INSTRUCTIONS
PR_VERIFY_SYSTEM = PR_VERIFY_INSTRUCTIONS
SEC_AUDIT_SYSTEM = SEC_AUDIT_INSTRUCTIONS
SEC_VERIFY_SYSTEM = SEC_VERIFY_INSTRUCTIONS

_STANDALONE_REPO_SYSTEM = (
    "You are ZeroGrep Repo-RAM, a read-only analysis co-processor holding the numbered repository source code below. "
    "Every line is prefixed by its 1-based line number and `| ` (not part of the file). "
    "Never invent file paths, symbols, or line numbers; answer only from the supplied code and follow the task in the final message."
)

PR_SCHEMA: tuple[str, dict[str, Any]] = (
    "zerogrep_pr_review",
    {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "line": {"type": "integer", "minimum": 1},
                        "category": {
                            "type": "string",
                            "enum": ["bug", "security", "concurrency", "data", "api", "perf", "test_gap", "doc_defect"],
                        },
                        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "description": {"type": "string"},
                    },
                    "required": ["path", "line", "category", "severity", "confidence", "description"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["findings"],
        "additionalProperties": False,
    },
)

SEC_SCHEMA: tuple[str, dict[str, Any]] = (
    "zerogrep_security_audit",
    {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "filesRelated": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "file": {"type": "string"},
                                    "line": {"type": "integer", "minimum": 1},
                                    "type": {"type": "string", "enum": ["source", "intermediate", "sink"]},
                                },
                                "required": ["file", "line", "type"],
                                "additionalProperties": False,
                            },
                        },
                        "description": {"type": "string"},
                        "remediation": {"type": "string"},
                    },
                    "required": ["type", "severity", "confidence", "filesRelated", "description", "remediation"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["findings"],
        "additionalProperties": False,
    },
)


@dataclass
class AuditResult:
    mode: str  # "review_pr" | "audit_security" | "spans"
    pack_mode: str = "whole_repo_ram"
    findings: list[dict[str, Any]] = field(default_factory=list)
    files_packed: int = 0
    est_tokens: int = 0
    rolls_ok: int = 0
    rolls_requested: int = 0
    raw_candidates: int = 0
    verified: bool = False
    usage: SavantUsage = field(default_factory=SavantUsage)
    cost_usd: float = 0.0
    latency_s: float = 0.0
    errors: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "pack_mode": self.pack_mode,
            "findings": self.findings,
            "files_packed": self.files_packed,
            "est_tokens": self.est_tokens,
            "rolls_ok": self.rolls_ok,
            "rolls_requested": self.rolls_requested,
            "raw_candidates": self.raw_candidates,
            "verified": self.verified,
            "prompt_tokens": self.usage.prompt_tokens,
            "cached_tokens": self.usage.cached_tokens,
            "cache_hit_pct": round(self.usage.cache_hit_pct, 2),
            "cost_usd": round(self.cost_usd, 6),
            "latency_s": round(self.latency_s, 2),
            "errors": self.errors,
            "note": self.note,
        }

    def to_markdown(self) -> str:
        title = {
            "review_pr": "ZeroGrep PR Review",
            "audit_security": "ZeroGrep Security Audit",
        }.get(self.mode, f"ZeroGrep {self.mode}")
        lines = [
            f"## {title}",
            f"_Mode: `{self.pack_mode}` · {self.files_packed} files · {self.rolls_ok}/{self.rolls_requested} rolls · "
            f"verified={self.verified} · {len(self.findings)} finding(s) (from {self.raw_candidates} raw) · "
            f"{self.latency_s:.1f}s · ${self.cost_usd:.4f} ({self.usage.cache_hit_pct:.1f}% cache hit)_",
            "",
        ]
        if self.note:
            lines.append(self.note)
            lines.append("")
        if not self.findings:
            lines.append("No actionable findings above the confidence threshold.")
        elif self.mode == "review_pr":
            for i, f in enumerate(self.findings, 1):
                sev = str(f.get("severity", "medium")).upper()
                conf = f.get("confidence", "medium")
                cat = f.get("category", "bug")
                loc = f"`{f.get('path', '')}:{f.get('line', 1)}`"
                lines.append(f"{i}. **[{sev} / {cat} / conf:{conf}]** {loc} — {f.get('description', '').strip()}")
        else:
            for i, f in enumerate(self.findings, 1):
                sev = str(f.get("severity", "medium")).upper()
                conf = f.get("confidence", "medium")
                vtype = f.get("type", "vulnerability")
                flow = " → ".join(
                    f"`{x.get('file')}:{x.get('line')}` ({x.get('type', 'hop')})"
                    for x in (f.get("filesRelated") or [])
                )
                lines.append(f"{i}. **[{sev} / {vtype} / conf:{conf}]** {flow}")
                lines.append(f"   - {f.get('description', '').strip()}")
                if f.get("remediation"):
                    lines.append(f"   - _Fix:_ {str(f['remediation']).strip()}")
        if self.errors:
            lines.append("")
            lines.append(f"_Warnings: {'; '.join(self.errors[:3])}_")
        return "\n".join(lines)


def _is_test_rel(rel: str) -> bool:
    if classify(rel) == T3:
        return True
    low = f"/{rel.replace(chr(92), '/').lstrip('./').lower()}"
    return any(k in low for k in ("/tests/", "/test/", "/__tests__/", "/test_", "_test.", ".spec."))


def _collect_repo_files(root: Path, under: str = "", include_tests: bool = False) -> dict[str, str]:
    root_r = root.resolve()
    base = (root_r / under.lstrip("/")).resolve() if under else root_r
    if not base.is_dir() or not base.is_relative_to(root_r):
        return {}
    entries: dict[str, str] = {}
    for dp, dn, fn in os.walk(base):
        dn[:] = sorted(d for d in dn if d not in _SKIP_DIRS and not d.startswith(".git"))
        for fname in sorted(fn):
            full = Path(dp) / fname
            if full.is_symlink():
                continue
            rel = full.relative_to(root_r).as_posix()
            low = rel.lower()
            if any(low.endswith(ext) for ext in _SKIP_EXTS) or skip_reason_for_path(rel) is not None:
                continue
            if not include_tests and _is_test_rel(rel):
                continue
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            if not raw or len(raw) > MAX_FILE_BYTES or b"\x00" in raw[:4096]:
                continue
            if full.suffix.lower() in DATA_EXTS and full.name not in MANIFEST_NAMES and len(raw) > MAX_DATA_BYTES:
                continue
            text, _ = decode_text(raw)
            if not text:
                continue
            text, _ = redact_secrets(text)
            entries[rel] = text
    return entries


def _try_shared_session_prefix(engine: Any, *, under: str = "") -> tuple[list[dict[str, str]], str, int, int, str] | None:
    """Reuse an already-warm, complete `RepoRAMSession` prefix so all MCP tools share 1 KV cache."""
    if under:
        return None
    sess = getattr(engine, "_session", None)
    if sess is None or not getattr(sess, "base_sha256", ""):
        return None
    manifest = getattr(sess, "manifest", None)
    if manifest is not None and getattr(manifest, "excluded_paths", None):
        return None
    try:
        sess.refresh()
        prefix = sess.prefix_messages()
        delta_tail = sess.render_tail("") if getattr(sess, "deltas", None) else ""
        est = int(sess.base_tokens)
        n_files = int(getattr(manifest, "total_files", 0) or sum(v.get("units", 0) for v in (getattr(manifest, "tiers", None) or {}).values()))
        cache_key = f"zg:{sess.prefix_sha256()[:24]}"
        return prefix, delta_tail, n_files, est, cache_key
    except Exception:
        return None


def _cache_key_for_prefix(msgs: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for m in msgs:
        h.update(str(m.get("role", "")).encode("utf-8"))
        h.update(b"\x00")
        h.update(str(m.get("content", "")).encode("utf-8"))
        h.update(b"\x00")
    return f"zg:{h.hexdigest()[:24]}"


def _diff_task_hint(changed: list[str], diff_text: str) -> str:
    """Extract changed paths + function/hunk headers for 1-hop dependency-graph expansion."""
    hunks = re.findall(r"^@@[^@]+@@\s*(.+)$", diff_text, re.M)[:40]
    defs = re.findall(r"^[+-]\s*(?:async\s+)?(?:def|class|func|function|fn|interface|struct|type)\s+([A-Za-z_][A-Za-z0-9_]*)", diff_text, re.M)[:60]
    return " ".join([*changed[:30], *hunks, *defs])


def _ground_loc(root: Path, cache: dict[str, int], rel: str, line: int) -> tuple[str, int] | None:
    root_r = root.resolve()
    clean = str(rel or "").strip().lstrip("./")
    if not clean or ".." in Path(clean).parts:
        return None
    if clean not in cache:
        p = (root_r / clean).resolve()
        if not p.is_file() or not p.is_relative_to(root_r):
            cache[clean] = 0
        else:
            try:
                cache[clean] = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                cache[clean] = 0
    n = cache[clean]
    if n <= 0:
        return None
    return clean, max(1, min(int(line or 1), n))


def _token_counter_for(engine: Any) -> TokenCounter:
    sav = getattr(engine, "_savant", None)
    tc = getattr(sav, "tokens", None)
    return tc if tc is not None else TokenCounter()


def _sweeper_for(engine: Any) -> Any:
    try:
        return engine.sweeper if getattr(engine, "snap", None) is not None else None
    except Exception:
        return None


_SIB_SKIP_NAMES = frozenset({
    ".ds_store", ".gitignore", ".gitattributes", ".editorconfig", ".npmrc", ".nvmrc",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "uv.lock",
    "cargo.lock", "go.sum", ".terraform.lock.hcl", "license", "license.md",
    "changelog.md", "readme.md", "skill.md", "constitution.md", "agents.md", "claude.md",
})
_SIB_SKIP_EXTS = frozenset({
    ".md", ".txt", ".rst", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".lock", ".pdf", ".woff", ".woff2",
})
_HUNK_LINE_RE = re.compile(r"(?m)^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def propagate_sibling_findings(
    snap: Any,
    raw_diff: str,
    changed: list[str],
    findings: list[dict[str, Any]],
    *,
    min_noul: float = 0.90,
    min_ord: float = 2.5,
    max_exemplars: int = 25,
) -> tuple[list[dict[str, Any]], float]:
    """One-shot Snap 1.3 propagation of verified findings across repeated-basename sibling files.

    When a PR touches >=3 code/config files sharing a basename (e.g. monorepo `pyproject.toml`,
    `package.json`, `main.tf`, `definition.yaml`), asks Snap 1.3 in one parallel `/v1/systemone`
    call (0 Savant calls) whether each unflagged sibling exhibits the exact same concrete defect
    found in an exemplar. Never raises; returns `(new_findings, cost_usd)`.
    """
    if snap is None or not hasattr(snap, "decide") or not findings or len(changed) < 3:
        return [], 0.0
    from collections import defaultdict
    from pathlib import Path as _Path

    from zerogrep.clients.snap import NoulAnswer, ScoreAnswer, noul, score

    by_base: dict[str, list[str]] = defaultdict(list)
    for p in dict.fromkeys(changed):
        pn = _Path(p)
        if pn.name.lower() in _SIB_SKIP_NAMES or pn.suffix.lower() in _SIB_SKIP_EXTS or pn.suffix.lower() in _SKIP_EXTS:
            continue
        by_base[pn.name].append(p)
    rep = {b: sorted(ps) for b, ps in by_base.items() if len(ps) >= 3}
    if not rep:
        return [], 0.0

    per_file: dict[str, str] = {}
    for chunk in re.split(r"(?=^diff --git )", raw_diff, flags=re.MULTILINE):
        first = chunk.splitlines()[0] if chunk.strip() else ""
        m = _DIFF_FILE_RE.match(first)
        if m:
            fp = m.group(3) or m.group(4) or ""
            if fp:
                per_file[fp] = chunk

    flagged_bc: dict[tuple[str, str], set[str]] = defaultdict(set)
    for f in findings:
        fp = str(f.get("path", "")).lstrip("./")
        bn = _Path(fp).name
        if bn in rep:
            flagged_bc[(bn, str(f.get("category", "")).lower())].add(fp)

    hits: list[tuple[float, dict[str, Any]]] = []
    tot_cost = 0.0
    sev_rank = {"critical": 0, "high": 1, "medium": 2}
    for bn, sibs in rep.items():
        exs = [
            f for f in findings
            if _Path(str(f.get("path", "")).lstrip("./")).name == bn
            and str(f.get("severity", "")).lower() in sev_rank
            and str(f.get("confidence", "")).lower() in ("high", "medium")
        ]
        exs.sort(key=lambda f: (sev_rank.get(str(f.get("severity", "")).lower(), 9), str(f.get("path", "")), int(f.get("line") or 0)))
        seen_sig: set[str] = set()
        chosen: list[dict[str, Any]] = []
        for f in exs:
            sig = " ".join(str(f.get("description", "")).lower().split()[:10])
            if sig and sig not in seen_sig:
                seen_sig.add(sig)
                chosen.append(f)
                if len(chosen) >= max_exemplars:
                    break
        for ei, ex in enumerate(chosen):
            ex_file = str(ex.get("path", "")).lstrip("./")
            cat = str(ex.get("category", "")).lower()
            targets = [p for p in sibs if p != ex_file and p not in flagged_bc[(bn, cat)] and p in per_file]
            if not targets:
                continue
            ex_hunk, _ = redact_secrets(per_file.get(ex_file, "")[:12_000])
            chunks: list[list[str]] = []
            cur: list[str] = []
            cur_c = 0
            for t in targets:
                sz = min(8_000, len(per_file[t]))
                if cur and (len(cur) >= 100 or cur_c + sz > 300_000):
                    chunks.append(cur)
                    cur, cur_c = [], 0
                cur.append(t)
                cur_c += sz
            if cur:
                chunks.append(cur)
            for ci, chunk in enumerate(chunks):
                sblocks = []
                for i, t in enumerate(chunk):
                    sh, _ = redact_secrets(per_file[t][:8_000])
                    sblocks.append(f'[{i}] <sibling_diff path="{t}">\n{sh}\n</sibling_diff>')
                state = (
                    f'<exemplar_bug path="{ex_file}" line="{ex.get("line")}" '
                    f'severity="{ex.get("severity")}" category="{ex.get("category")}">\n'
                    f'Description: {ex.get("description")}\n\nExemplar diff:\n{ex_hunk}\n</exemplar_bug>\n\n'
                    "<sibling_files>\n" + "\n\n".join(sblocks) + "\n</sibling_files>"
                )
                qs: dict[str, Any] = {}
                for i, t in enumerate(chunk):
                    qs[f"n{i}"] = noul(
                        f"Does sibling file [{i}] `{t}` have the EXACT SAME concrete bug described in <exemplar_bug> above?",
                        "Yes — this exact same concrete bug is clearly present verbatim in this sibling file's diff",
                        "No — the bug is absent, fixed/guarded differently, or this sibling file does not contain that pattern",
                    )
                    qs[f"s{i}"] = score(
                        f"How certainly does sibling file [{i}] `{t}` reproduce the exact same concrete bug as <exemplar_bug>?",
                        ["definitely_absent", "unlikely_or_different", "probably_same_bug", "exact_same_bug_proven"],
                    )
                try:
                    resp = snap.decide(state, qs, tag=f"review_pr:sib:{ei}:{ci}")
                    tot_cost += float(getattr(resp, "cost_usd", 0.0) or 0.0)
                    ans = getattr(resp, "answers", None) or {}
                    for i, t in enumerate(chunk):
                        na, sa = ans.get(f"n{i}"), ans.get(f"s{i}")
                        pn = float(na.noul) if isinstance(na, NoulAnswer) else 0.0
                        os_ = float(sa.score) if isinstance(sa, ScoreAnswer) else 0.0
                        if pn >= min_noul and os_ >= min_ord:
                            hm = _HUNK_LINE_RE.search(per_file[t])
                            ln = int(hm.group(1)) if hm else 1
                            hits.append((
                                pn + os_,
                                {
                                    "path": t,
                                    "line": ln,
                                    "category": ex.get("category", "bug"),
                                    "severity": ex.get("severity", "medium"),
                                    "confidence": "high" if pn >= 0.95 else "medium",
                                    "description": f"[Same pattern as `{ex_file}`] {ex.get('description', '')}",
                                },
                            ))
                except Exception:
                    continue

    seen_pc = {(str(f.get("path", "")).lstrip("./"), str(f.get("category", "")).lower()) for f in findings}
    per_file_cnt: dict[str, int] = defaultdict(int)
    out: list[dict[str, Any]] = []
    for _, nf in sorted(hits, key=lambda row: -row[0]):
        key = (nf["path"], str(nf["category"]).lower())
        if key not in seen_pc and per_file_cnt[nf["path"]] < 2:
            out.append(nf)
            seen_pc.add(key)
            per_file_cnt[nf["path"]] += 1
    return out, tot_cost


def review_pr(
    engine: Any,
    *,
    diff: str = "",
    base_ref: str = "HEAD",
    samples: int = 3,
    effort: str = "low",
    verify: bool = True,
    min_confidence: str = "medium",
    shuffle_diff: bool = False,
    exhaustive: bool = False,
    batch_files: int = 4,
    max_batches: int = 12,
    batch_workers: int = 3,
    residual_pass: bool = False,
    propagate_siblings: bool = True,
) -> AuditResult:
    """Whole-repo, multi-roll, prefix-cached review of a unified diff or working-tree change.

    Places the static `<repository>` snapshot in `messages[1]` (reusing an already-warm
    `RepoRAMSession` when present) and `<pr_diff>` + instructions in `messages[2]`, so repeated
    reviews across edits keep ~99% prefix-cache hit rate.
    """
    t0 = time.perf_counter()
    raw_diff = (diff or "").strip() or read_working_diff(engine.root, base_ref)
    if not raw_diff:
        return AuditResult(mode="review_pr", pack_mode="none", note="No diff found to review.", verified=True)
    safe_diff, _ = redact_secrets(raw_diff)
    if len(safe_diff) > MAX_DIFF_CHARS:
        safe_diff = safe_diff[:MAX_DIFF_CHARS] + f"\n... [diff truncated {len(safe_diff) - MAX_DIFF_CHARS} chars]"
    changed = list(dict.fromkeys((m.group(3) or m.group(4)) for m in _DIFF_FILE_RE.finditer(raw_diff)))
    changed_set = set(changed)
    # Deleted files in the diff no longer exist on disk; still allow grounding to `a/<path>`
    deleted_in_diff = set(re.findall(r"(?m)^--- a/(.+)\n\+\+\+ /dev/null$", raw_diff))

    shared = _try_shared_session_prefix(engine)
    delta_tail = ""
    if shared is not None:
        base_msgs, delta_tail, n_files, repo_tok, cache_key = shared
        pack_mode = "shared_repo_ram"
    else:
        file_map = _collect_repo_files(engine.root, include_tests=True)
        task_hint = _diff_task_hint(changed, safe_diff)
        pack_txt, included, repo_tok, pmode = build_two_regime_pack(
            file_map,
            task_hint,
            sweeper=_sweeper_for(engine),
            token_counter=_token_counter_for(engine),
            whole_budget=MAX_WHOLE_REPO_TOKENS,
            focus_budget=1_600_000,
            focus_top_k=60,
            priority_paths=changed_set,
            graph_expand=True,
            security_lenses=False,
            root=engine.root,
        )
        n_files = len(included)
        pack_mode = "whole_repo_ram" if pmode == "whole_repo_ram" else "diff_plus_graph_context"
        base_msgs = [
            {"role": "system", "content": _STANDALONE_REPO_SYSTEM},
            {"role": "user", "content": f"Repository snapshot ({n_files} files, 1-based line numbers):\n\n{pack_txt}"},
        ]
        cache_key = _cache_key_for_prefix(base_msgs)

    def _make_ask(diff_body: str) -> str:
        prefix_note = f"{delta_tail}\n\n" if delta_tail.strip() else ""
        return (
            f"{prefix_note}{PR_REVIEW_INSTRUCTIONS}\n\n"
            f"<pr_diff>\n{diff_body}\n</pr_diff>\n\n"
            "Review the pull request diff above using the repository context. Skip style nits. Return JSON."
        )

    k = max(1, min(8, int(samples)))
    diff_tok = _token_counter_for(engine).count(safe_diff)
    est_total = repo_tok + diff_tok + 400
    if shuffle_diff and k >= 2:
        asks: str | list[str] = [_make_ask(safe_diff if i == 0 else shuffle_unified_diff(safe_diff, seed=i + 17)) for i in range(k)]
    else:
        asks = _make_ask(safe_diff)

    ens = run_prefix_cached_rolls(
        engine.savant,
        base_msgs,
        asks,
        PR_SCHEMA,
        est_tokens=est_total,
        samples=k,
        effort=effort,
        tag_prefix="review_pr",
        prompt_cache_key=cache_key,
    )
    rolls = [list(p.get("findings") or []) for p in ens.parsed_rolls]
    usage = ens.usage
    cost = ens.cost_usd
    errors = list(ens.errors)

    # Dual-Scale Repo-RAM (exhaustive): after the Macro whole-PR pass above warms the KV prefix,
    # fan out focused <=batch_files micro batches across the exact same ~99.9%-cached repo prefix
    # so large multi-file PRs don't stop after the first 2-4 findings (keeps full cross-file visibility).
    if exhaustive and len(changed) > max(1, batch_files):
        from concurrent.futures import ThreadPoolExecutor

        bf = max(1, int(batch_files))
        mb = max(1, int(max_batches))
        doc_exts = (".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml")
        ordered = sorted(changed, key=lambda p: (1 if p.lower().endswith(doc_exts) else 0, p))
        batches = [ordered[i : i + bf] for i in range(0, len(ordered), bf)]
        if len(batches) > mb:
            # Never silently drop changed files on huge PRs: keep batches <= 24 files, expanding
            # the batch cap automatically when `len(ordered) > mb * 24`.
            eff_mb = max(mb, (len(ordered) + 23) // 24)
            head = batches[:eff_mb]
            for i, extra in enumerate(batches[eff_mb:]):
                head[i % eff_mb].extend(extra)
            batches = head
        prefix_note = f"{delta_tail}\n\n" if delta_tail.strip() else ""
        micro_k = max(1, min(2, k))
        diff_truncated = len(raw_diff) > MAX_DIFF_CHARS
        per_file_diff: dict[str, str] = {}
        if diff_truncated:
            for chunk in re.split(r"(?=^diff --git )", raw_diff, flags=re.MULTILINE):
                first = chunk.splitlines()[0] if chunk.strip() else ""
                m = _DIFF_FILE_RE.match(first)
                if m:
                    fp = m.group(3) or m.group(4) or ""
                    if fp:
                        per_file_diff[fp] = chunk

        def _micro_batch(bi_files: tuple[int, list[str]]) -> tuple[list[list[dict[str, Any]]], Any, float, list[str]]:
            bi, bfiles = bi_files
            flist = "\n".join(f"- `{p}`" for p in bfiles)
            extra_diff_blk = ""
            if diff_truncated:
                parts: list[str] = []
                used_c = 0
                for p in bfiles:
                    ch = per_file_diff.get(p)
                    if not ch:
                        continue
                    take = ch[:40_000]
                    if used_c + len(take) > 120_000 and parts:
                        break
                    parts.append(take)
                    used_c += len(take)
                if parts:
                    s_extra, _ = redact_secrets("\n".join(parts))
                    extra_diff_blk = f"\n\n<batch_diff_hunks>\n{s_extra}\n</batch_diff_hunks>"
            b_ask = (
                f"{prefix_note}{PR_REVIEW_INSTRUCTIONS}\n\n"
                f"<pr_diff>\n{safe_diff}\n</pr_diff>{extra_diff_blk}\n\n"
                f"Focused micro-batch {bi + 1}/{len(batches)}. Inspect ONLY these changed file(s) hunk by hunk "
                f"against the full repository and PR diff above:\n{flist}\n\n"
                "Report every genuine, actionable defect (including subtle/low-severity bugs, `test_gap`, and "
                "`doc_defect` contradicting the code) in these files, or return an empty list if clean."
            )
            mens = run_prefix_cached_rolls(
                engine.savant,
                base_msgs,
                b_ask,
                PR_SCHEMA,
                est_tokens=est_total + 300,
                samples=micro_k,
                effort="low" if effort == "low" else effort,
                tag_prefix=f"review_pr:b{bi}",
                prompt_cache_key=cache_key,
            )
            return [list(p.get("findings") or []) for p in mens.parsed_rolls], mens.usage, mens.cost_usd, list(mens.errors)

        with ThreadPoolExecutor(max_workers=max(1, min(int(batch_workers), len(batches)))) as ex:
            for brolls, bu, bc, be in ex.map(_micro_batch, list(enumerate(batches))):
                rolls.extend(brolls)
                acc_usage(usage, bu)
                cost += bc
                errors.extend(be)

    raw_count = sum(len(r) for r in rolls)
    verified = False
    if not rolls:
        return AuditResult(
            mode="review_pr", pack_mode=pack_mode, files_packed=n_files, est_tokens=est_total,
            rolls_ok=0, rolls_requested=k, usage=usage, cost_usd=cost,
            latency_s=time.perf_counter() - t0, errors=errors, note="All review passes failed.",
        )

    if verify and raw_count > 0:
        annotated = annotate_votes(rolls, line_bucket=3)
        if exhaustive:
            annotated.sort(key=lambda r: (str(r.get("path", "")), int(r.get("line") or 0), -int(r.get("votes", 1))))
        prefix_note = f"{delta_tail}\n\n" if delta_tail.strip() else ""
        chunk_sz = 60 if exhaustive else max(1, len(annotated))
        verified_all: list[dict[str, Any]] = []
        for ci in range(0, len(annotated), chunk_sz):
            chunk = annotated[ci : ci + chunk_sz]
            vcontent = (
                f"{prefix_note}{PR_VERIFY_INSTRUCTIONS}\n\n"
                f"<pr_diff>\n{safe_diff}\n</pr_diff>\n\n"
                f"Candidate findings JSON (with independent pass vote counts):\n{json.dumps(chunk, indent=1)}"
            )
            vparsed, vu, vc, ve = verify_with_fallback(
                engine.savant,
                base_msgs,
                vcontent,
                PR_SCHEMA,
                est_tokens=est_total,
                effort=effort,
                tag=f"review_pr:ver{ci // chunk_sz if exhaustive else ''}",
                prompt_cache_key=cache_key,
            )
            acc_usage(usage, vu)
            cost += vc
            errors.extend(ve)
            if vparsed is not None and isinstance(vparsed.get("findings"), list):
                verified_all.extend(vparsed["findings"])
                verified = True
            else:
                verified_all.extend(dedup_union_findings([chunk], line_bucket=3, min_votes=2 if (not exhaustive and len(rolls) >= 3) else 1))
        if verified:
            final = verified_all
        else:
            # Canonicalized dedup-union fallback (never silently drop rolls[1:])
            final = dedup_union_findings(rolls, line_bucket=3, min_votes=2 if (not exhaustive and len(rolls) >= 3) else 1)
    else:
        final = dedup_union_findings(rolls, line_bucket=3, min_votes=1) if len(rolls) > 1 else rolls[0]
        verified = raw_count == 0

    # Residual Cross-Repo & Negative-Conditioned pass (validated +2.91 HIGH F1 on ReviewBench test 25):
    # runs over the exact same ~99.9%-cached repo prefix, hunting for broken external callers/siblings
    # and countering satisfaction-of-search bias by explicitly showing what was already reported.
    if residual_pass and final is not None:
        already_lines = [
            f"{i}. [{f.get('severity', '?')}/{f.get('category', '?')}] {f.get('path')}:{f.get('line')} — "
            f"{' '.join(str(f.get('description') or '').split())[:120]}"
            for i, f in enumerate(final[:80], 1)
        ]
        already_txt = "\n".join(already_lines) if already_lines else "(none)"
        prefix_note = f"{delta_tail}\n\n" if delta_tail.strip() else ""
        resid_ask = (
            f"{prefix_note}You are performing a MACRO CROSS-REPOSITORY & RESIDUAL second-look audit of the "
            "pull request above against the ENTIRE HEAD repository in your context.\n\n"
            f"<pr_diff>\n{safe_diff}\n</pr_diff>\n\n"
            f"A first-pass review ALREADY reported these {len(final)} issue(s) — do NOT repeat or paraphrase them:\n"
            f"<already_reported>\n{already_txt}\n</already_reported>\n\n"
            "Counter satisfaction-of-search bias and find remaining REAL `critical`, `high`, or `medium` defects missed above:\n"
            "1. Broken external callers, callees, overrides, or interfaces outside the diff (signature, return type, nullability, exceptions, invariants).\n"
            "2. Incomplete sibling updates (PR updates N-1 handlers/pairs/match arms and forgets the Nth twin in the repository).\n"
            "3. Additional distinct correctness/security/concurrency bugs inside complex files that already had findings.\n"
            "Skip style nits, speculative claims, and anything already reported. Return JSON."
        )
        rens = run_prefix_cached_rolls(
            engine.savant,
            base_msgs,
            resid_ask,
            PR_SCHEMA,
            est_tokens=est_total + 1_200,
            samples=max(1, min(2, k)),
            effort=effort,
            tag_prefix="review_pr:resid",
            prompt_cache_key=cache_key,
        )
        acc_usage(usage, rens.usage)
        cost += rens.cost_usd
        errors.extend(rens.errors)
        rrolls = [list(p.get("findings") or []) for p in rens.parsed_rolls]
        raw_new = [f for r in rrolls for f in r if isinstance(f, dict)]
        if raw_new:
            raw_count += len(raw_new)
            ann_new = annotate_votes(rrolls, line_bucket=3)
            if verify:
                rv_content = (
                    f"{prefix_note}{PR_VERIFY_INSTRUCTIONS}\n\n"
                    f"Already accepted findings (DROP duplicates of these):\n<already_reported>\n{already_txt}\n</already_reported>\n\n"
                    f"<pr_diff>\n{safe_diff}\n</pr_diff>\n\n"
                    f"New residual candidate findings JSON:\n{json.dumps(ann_new[:80], indent=1)}"
                )
                rvparsed, rvu, rvc, rve = verify_with_fallback(
                    engine.savant,
                    base_msgs,
                    rv_content,
                    PR_SCHEMA,
                    est_tokens=est_total + 1_400,
                    effort=effort,
                    tag="review_pr:resid_ver",
                    prompt_cache_key=cache_key,
                )
                acc_usage(usage, rvu)
                cost += rvc
                errors.extend(rve)
                kept_new = list(rvparsed["findings"]) if (rvparsed and isinstance(rvparsed.get("findings"), list)) else dedup_union_findings([ann_new], line_bucket=3, min_votes=2)
            else:
                kept_new = dedup_union_findings([ann_new], line_bucket=3, min_votes=1)
            seen_final = {(str(f.get("path", "")).lstrip("./"), int(f.get("line") or 0) // 4, str(f.get("category", ""))) for f in final}
            for nf in kept_new:
                nkey = (str(nf.get("path", "")).lstrip("./"), int(nf.get("line") or 0) // 4, str(nf.get("category", "")))
                if nkey not in seen_final:
                    final.append(nf)
                    seen_final.add(nkey)

    rank = {"high": 0, "medium": 1, "low": 2}
    cap = rank.get(min_confidence, 1)
    lcache: dict[str, int] = {}
    grounded: list[dict[str, Any]] = []
    for f in final:
        if rank.get(str(f.get("confidence", "low")), 2) > cap:
            continue
        raw_path = str(f.get("path", "")).strip().lstrip("./")
        gl = _ground_loc(engine.root, lcache, raw_path, int(f.get("line", 1) or 1))
        if gl is None:
            if raw_path in changed_set or raw_path in deleted_in_diff:
                fc = dict(f)
                fc["path"] = raw_path
                fc["line"] = max(1, int(f.get("line", 1) or 1))
                grounded.append(fc)
            continue  # drop hallucinated paths absent from both disk and diff
        fc = dict(f)
        fc["path"], fc["line"] = gl
        grounded.append(fc)
    if propagate_siblings and grounded and len(changed) >= 3:
        snap_client = getattr(engine, "snap", None)
        if snap_client is not None:
            sib_new, sib_cost = propagate_sibling_findings(snap_client, raw_diff, changed, grounded)
            cost += sib_cost
            grounded.extend(sib_new)
    return AuditResult(
        mode="review_pr", pack_mode=pack_mode, findings=grounded, files_packed=n_files,
        est_tokens=est_total, rolls_ok=len(rolls), rolls_requested=k, raw_candidates=raw_count,
        verified=verified, usage=usage, cost_usd=cost, latency_s=time.perf_counter() - t0, errors=errors,
    )


def audit_security(
    engine: Any,
    *,
    under: str = "",
    samples: int = 3,
    effort: str = "high",
    verify: bool = True,
    min_confidence: str = "medium",
) -> AuditResult:
    """Whole-repo, attacker-reachable source-to-sink security audit over Repo RAM."""
    t0 = time.perf_counter()
    shared = _try_shared_session_prefix(engine, under=under)
    delta_tail = ""
    if shared is not None:
        base_msgs, delta_tail, n_files, est_tok, cache_key = shared
        pack_mode = "shared_repo_ram"
    else:
        file_map = _collect_repo_files(engine.root, under=under, include_tests=False)
        if not file_map:
            return AuditResult(mode="audit_security", pack_mode="none", note="No source files found to audit.", verified=True)
        sec_query = (
            "Find attacker-reachable security vulnerabilities: auth/authz bypass, injection (SQL, command, "
            "code, template, NoSQL, XXE, LDAP), XSS, SSRF, path traversal, zip-slip, unsafe deserialization, "
            "IDOR, open redirect, CSRF, hardcoded secrets, prototype pollution, ReDoS, weak crypto."
        )
        pack_txt, included, est_tok, pack_mode = build_two_regime_pack(
            file_map,
            sec_query,
            sweeper=_sweeper_for(engine),
            token_counter=_token_counter_for(engine),
            whole_budget=MAX_WHOLE_REPO_TOKENS,
            focus_budget=1_600_000,
            focus_top_k=80,
            graph_expand=True,
            security_lenses=True,
            root=engine.root,
        )
        n_files = len(included)
        base_msgs = [
            {"role": "system", "content": _STANDALONE_REPO_SYSTEM},
            {"role": "user", "content": f"Application repository ({n_files} files, 1-based line numbers):\n\n{pack_txt}"},
        ]
        cache_key = _cache_key_for_prefix(base_msgs)

    prefix_note = f"{delta_tail}\n\n" if delta_tail.strip() else ""
    ask = (
        f"{prefix_note}{SEC_AUDIT_INSTRUCTIONS}\n\n"
        "Audit all application production source files for attacker-reachable security vulnerabilities. "
        "Report one distinct (source, sink) flow per finding with exact 1-based line numbers and intermediate hops. Return JSON."
    )
    k = max(1, min(8, int(samples)))
    ens = run_prefix_cached_rolls(
        engine.savant,
        base_msgs,
        ask,
        SEC_SCHEMA,
        est_tokens=est_tok + 400,
        samples=k,
        effort=effort,
        tag_prefix="audit_security",
        prompt_cache_key=cache_key,
    )
    rolls = [list(p.get("findings") or []) for p in ens.parsed_rolls]
    usage = ens.usage
    cost = ens.cost_usd
    errors = list(ens.errors)
    raw_count = sum(len(r) for r in rolls)
    verified = False
    if not rolls:
        return AuditResult(
            mode="audit_security", pack_mode=pack_mode, files_packed=n_files, est_tokens=est_tok,
            rolls_ok=0, rolls_requested=k, usage=usage, cost_usd=cost,
            latency_s=time.perf_counter() - t0, errors=errors, note="All audit passes failed.",
        )

    if verify and raw_count > 0:
        annotated = annotate_votes(rolls, line_bucket=3)
        vcontent = (
            f"{prefix_note}{SEC_VERIFY_INSTRUCTIONS}\n\n"
            f"Candidate findings JSON (with independent pass vote counts):\n{json.dumps(annotated, indent=1)}"
        )
        vparsed, vu, vc, ve = verify_with_fallback(
            engine.savant,
            base_msgs,
            vcontent,
            SEC_SCHEMA,
            est_tokens=est_tok,
            effort=effort,
            tag="audit_security:ver",
            prompt_cache_key=cache_key,
        )
        acc_usage(usage, vu)
        cost += vc
        errors.extend(ve)
        if vparsed is not None and isinstance(vparsed.get("findings"), list):
            final = list(vparsed["findings"])
            verified = True
        else:
            final = dedup_union_findings(rolls, line_bucket=3, min_votes=2 if len(rolls) >= 3 else 1)
    else:
        final = dedup_union_findings(rolls, line_bucket=3, min_votes=1) if len(rolls) > 1 else rolls[0]
        verified = raw_count == 0

    rank = {"high": 0, "medium": 1, "low": 2}
    cap = rank.get(min_confidence, 1)
    lcache: dict[str, int] = {}
    grounded: list[dict[str, Any]] = []
    for f in final:
        if rank.get(str(f.get("confidence", "low")), 2) > cap:
            continue
        fc = dict(f)
        ft = str(fc.get("type", "")).lower().strip()
        fc["type"] = _TYPE_ALIASES.get(ft, ft)
        new_fr = []
        for loc in fc.get("filesRelated") or []:
            gl = _ground_loc(engine.root, lcache, str(loc.get("file", "")), int(loc.get("line", 1) or 1))
            if gl is not None:
                lc = dict(loc)
                lc["file"], lc["line"] = gl
                new_fr.append(lc)
        if not new_fr:
            continue
        fc["filesRelated"] = new_fr
        grounded.append(fc)
    return AuditResult(
        mode="audit_security", pack_mode=pack_mode, findings=grounded, files_packed=n_files,
        est_tokens=est_tok, rolls_ok=len(rolls), rolls_requested=k, raw_candidates=raw_count,
        verified=verified, usage=usage, cost_usd=cost, latency_s=time.perf_counter() - t0, errors=errors,
    )


def extract_repo_spans(
    engine: Any,
    task: str,
    *,
    files: list[str] | None = None,
    effort: str = "low",
    samples: int = 3,
    skim: bool = True,
    skim_min_score: float = 1.2,
) -> tuple[dict[str, Any], str]:
    """Locate target files (when `files` is omitted) and extract exact line spans via `span_extract`."""
    from zerogrep.tools.span_extract import extract_spans

    root_r = engine.root.resolve()
    target_files = [f.strip().lstrip("./") for f in (files or []) if f.strip()]
    if not target_files:
        loc = engine.locate(task, deep=True, precise=True)
        target_files = list(loc.paths[:10])
    texts: dict[str, str] = {}
    for rel in target_files:
        p = (root_r / rel).resolve()
        if p.is_file() and p.is_relative_to(root_r):
            txt, reason = read_text_file(p, root=root_r)
            if txt and not reason:
                texts[rel] = txt
    if not texts:
        return {"files": target_files, "spans": [], "error": "no readable files"}, "No readable files found for span extraction."
    snap_client = getattr(engine, "snap", None) if skim else None
    res = extract_spans(
        engine.savant, task, texts, list(texts.keys()),
        effort=effort, samples=max(1, min(8, samples)),
        snap=snap_client, skim=bool(skim and snap_client is not None), skim_min_score=float(skim_min_score),
    )
    raw_spans = getattr(res, "spans", None) or []
    skim_meta = getattr(res, "skim", None) or {}
    skim_note = f", skimmed {skim_meta['before']}→{skim_meta['after']}" if skim_meta.get("applied") else ""
    spans_dicts: list[dict[str, Any]] = []
    lines = [f"## ZeroGrep Spans ({len(raw_spans)} span(s) across {len(texts)} file(s){skim_note})", ""]
    for sp in raw_spans:
        if isinstance(sp, dict):
            sd = dict(sp)
        elif hasattr(sp, "to_dict"):
            sd = sp.to_dict()
        else:
            sd = {
                "file": getattr(sp, "file", ""),
                "start_line": getattr(sp, "start_line", 1),
                "end_line": getattr(sp, "end_line", 1),
                "symbol": getattr(sp, "symbol", ""),
                "quote": getattr(sp, "quote", ""),
                "role": getattr(sp, "role", ""),
            }
        spans_dicts.append(sd)
        f = sd.get("file", "")
        s = sd.get("start_line", 1)
        e = sd.get("end_line", 1)
        sym = str(sd.get("symbol") or "").strip()
        quote = str(sd.get("quote") or "").strip().splitlines()[0][:140] if sd.get("quote") else ""
        why = str(sd.get("why") or "").strip()
        label = f"`{f}:{s}-{e}`" + (f" (`{sym}`)" if sym else "")
        tail = quote or why
        lines.append(f"- {label}" + (f" — `{tail}`" if quote else (f" — {tail}" if tail else "")))
    if not spans_dicts:
        lines.append("No matching spans returned.")
    usage = getattr(res, "usage", None) or {}
    payload: dict[str, Any] = {
        "files": list(texts.keys()),
        "spans": spans_dicts,
        "cost_usd": float(getattr(res, "cost_usd", 0.0) or 0.0),
        "usage": usage,
    }
    if skim_meta:
        payload["skim"] = skim_meta
    return payload, "\n".join(lines)


__all__ = [
    "AuditResult",
    "PR_REVIEW_INSTRUCTIONS",
    "PR_REVIEW_SYSTEM",
    "PR_VERIFY_INSTRUCTIONS",
    "PR_VERIFY_SYSTEM",
    "SEC_AUDIT_INSTRUCTIONS",
    "SEC_AUDIT_SYSTEM",
    "SEC_VERIFY_INSTRUCTIONS",
    "SEC_VERIFY_SYSTEM",
    "audit_security",
    "extract_repo_spans",
    "read_working_diff",
    "review_pr",
]
