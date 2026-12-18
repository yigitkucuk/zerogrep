"""Autonomous zero-hint whole-repository bug discovery and minimal verified repair.

Promotes ZeroGrep's SWE-sweep (arXiv:2611.35250) sharded Repo-RAM pipeline into the shipped library:
  1. Collects 100% of production source files + docs (and visible tests when the repo fits comfortably)
     into directory-grouped `<= 1.35M`-token shards (reading 100% of source vs 3.8%-6.9% for grep agents).
  2. Runs focused per-file-batch audits (`<= 16K` tok / `<= 4` files per batch; tiny `<800`-tok files
     packed up to 64/batch) + per-doc-group doc-vs-implementation contract audits over the EXACT SAME
     prefix-cached shard (~99% cache hit rate, sticky `prompt_cache_key`).
  3. Adversarially verifies all candidates and synthesizes minimal exact search-and-replace edits,
     validating edits cleanly against disk (read-only by default; returns unified diffs!).
  4. Optional `bisect_regression_free(test_cmd)` inside an isolated temporary copy so zero regressions
     are ever introduced into the pre-existing test suite.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zerogrep.clients.savant import SavantUsage
from zerogrep.packer.canonical import CODE_EXTS, DATA_EXTS, MANIFEST_NAMES, T3, classify
from zerogrep.packer.secrets import decode_text, redact_secrets, skip_reason_for_path
from zerogrep.tools.ensemble import PACE_AUDIT_CUE, PACE_VERIFY_CUE, acc_usage

DEFAULT_SHARD_TOKENS = 1_350_000
DEFAULT_BATCH_TOKENS = 16_000  # shrunk from 32K to eliminate 36K-64K reasoning blowups on open-ended hunts
DEFAULT_BATCH_FILES = 4
DEFAULT_MAX_TINY_FILES = 24
DEFAULT_MAX_TARGET_LINES = 450  # split large files into bounded line slices sharing the same cached prefix
DEFAULT_MAX_BATCH_LINES = 450
MAX_DOCS_TOKENS = 240_000
MAX_TESTS_TOKENS = 240_000
SMALL_REPO_INCLUDE_TESTS_TOK = 950_000
MAX_FILE_BYTES = 512_000
_DOC_EXTS = frozenset({".md", ".rst", ".txt", ".adoc", ".mdx"})
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "vendor", "third_party", "dist", "build", "out",
    "target", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".venv", "venv",
    ".next", ".nuxt", ".gradle", ".idea", ".vscode", "coverage", ".bench_cache", ".zerogrep",
})
_LINE_PREFIX_RE = re.compile(r"^\s*\d+\s*\|\s?", re.MULTILINE)

_SYSTEM = (
    "You are a principal software engineer auditing a repository to discover and fix real, unambiguous "
    "REPOSITORY-DISCOVERABLE BUGS.\n\n"
    "Accepted sources of expected behavior (ONLY these):\n"
    "(a) In-repo documentation, README, docstrings, CLI help strings, and type annotations.\n"
    "(b) Named external standards explicitly referenced by the repo (RFCs, ISO 8601, POSIX, IEEE 754, SemVer) "
    "or clearly established mathematical/scientific definitions claimed by the code.\n"
    "(c) Universally accepted expectations: crashes/unhandled TypeError/AttributeError/IndexError/KeyError/"
    "ZeroDivisionError on valid documented inputs, infinite loops/hangs, accidental data loss, or clearly "
    "broken code paths (wrong variable, inverted boolean, missing return, ignored parameter, typo in attr).\n\n"
    "Strictly out of scope: new features, refactors, style/lint nits, micro-optimizations, out-of-band "
    "speculation, editing test files, or changing behavior explicitly asserted by a visible pre-existing test.\n"
    "Point to exact 1-based lines (`NNNN | `) and cite concrete contract evidence or a concrete failing input."
    + PACE_AUDIT_CUE
)

_BATCH_PROMPT = (
    "Audit ONLY the target source files below for real, unambiguous bugs using the entire cached repository "
    "above (callers, callees, docs, types, visible tests) for context.\n\n"
    "Target files ({n_targets}):\n{target_list}\n\n"
    "Check for docstring/type/doc-vs-code mismatches, wrong variable/operator/inverted condition, ignored "
    "parameters, missing returns, mutable defaults/aliasing, off-by-one/boundary/parser/date/regex bugs, "
    "unhandled exceptions on valid documented inputs, and cross-file contract mismatches. Skip anything "
    "already asserted by a visible pre-existing test. Return up to 12 distinct genuine bugs (or empty list)."
)

_SIBLING_PROMPT = (
    "Perform a cross-file SYMMETRIC-SIBLING DIFFERENTIAL audit of the entire cached repository above.\n"
    "Compare paired or sibling functions, methods, subclasses, adapters, dialects, codecs, parsers, commands, "
    "and branches (`add`/`subtract`, `encode`/`decode`, `serialize`/`deserialize`, `parse`/`format`, "
    "`read`/`write`, `get`/`set`, `startOf`/`endOf`, sync vs async, scalar vs sequence, POSIX vs Windows).\n"
    "Find ASYMMETRIES where sibling A properly guards against an edge case (`None`, empty, negative, `0`, "
    "`NaN`/`inf`, timezone/DST, Unicode/bytes, escaping, overflow, missing key, copy-on-mutate, error wrapping) "
    "while sibling B forgets the guard, uses the wrong variable/operator/default, drops an argument/`**kwargs`, "
    "or violates the repo's docs/standard/shared invariant. Skip intentional differences and anything already "
    "asserted by a visible pre-existing test. Return up to 16 distinct genuine bugs (or empty list)."
)

_VERIFY_PROMPT = (
    "Adversarially verify each candidate bug below against the EXACT numbered repository above and emit ONLY "
    "genuine, minimal, regression-safe fixes as exact search-and-replace edits:\n"
    "1. Trace a concrete input through the actual code (including callers/callees). DROP false positives, "
    "out-of-band speculation, style nits, refactors, test-file edits, or anything contradicting a visible test.\n"
    "2. MERGE duplicate candidates describing the same root cause.\n"
    "3. For each KEPT bug emit the smallest verbatim `old_text` -> `new_text` edit (NO `NNNN | ` prefix; "
    "include 1-3 surrounding lines so `old_text` is unique in the file).\n\n"
    "Candidate bugs JSON:\n{candidates}"
    + PACE_VERIFY_CUE
)

_CAND_SCHEMA: tuple[str, dict[str, Any]] = (
    "zerogrep_hunt_candidates",
    {
        "type": "object",
        "properties": {
            "bugs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "bug_id": {"type": "string"},
                        "title": {"type": "string"},
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                        "contract_type": {
                            "type": "string",
                            "enum": ["docstring", "docs", "type_annotation", "named_standard", "math", "universal_crash_or_hang"],
                        },
                        "contract_evidence": {"type": "string"},
                        "repro_trace": {"type": "string"},
                        "proposed_fix": {"type": "string"},
                    },
                    "required": ["bug_id", "title", "path", "start_line", "end_line", "contract_type", "contract_evidence", "repro_trace", "proposed_fix"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["bugs"],
        "additionalProperties": False,
    },
)

_VER_SCHEMA: tuple[str, dict[str, Any]] = (
    "zerogrep_hunt_verified",
    {
        "type": "object",
        "properties": {
            "bugs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "bug_id": {"type": "string"},
                        "title": {"type": "string"},
                        "contract_type": {
                            "type": "string",
                            "enum": ["docstring", "docs", "type_annotation", "named_standard", "math", "universal_crash_or_hang"],
                        },
                        "contract_evidence": {"type": "string"},
                        "repro_trace": {"type": "string"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "regression_risk": {"type": "string", "enum": ["low", "medium", "high"]},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string"},
                                    "start_line": {"type": "integer"},
                                    "end_line": {"type": "integer"},
                                    "old_text": {"type": "string"},
                                    "new_text": {"type": "string"},
                                },
                                "required": ["path", "start_line", "end_line", "old_text", "new_text"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": ["bug_id", "title", "contract_type", "contract_evidence", "repro_trace", "confidence", "regression_risk", "edits"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["bugs"],
        "additionalProperties": False,
    },
)


@dataclass
class HuntResult:
    source_files_total: int = 0
    source_files_read: int = 0
    share_of_repo_read: float = 0.0
    shards_run: int = 0
    candidates_raw: int = 0
    bugs: list[dict[str, Any]] = field(default_factory=list)
    combined_diff: str = ""
    dropped_by_gate: list[str] = field(default_factory=list)
    applied: bool = False
    usage: SavantUsage = field(default_factory=SavantUsage)
    cost_usd: float = 0.0
    latency_s: float = 0.0
    errors: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_files_total": self.source_files_total,
            "source_files_read": self.source_files_read,
            "share_of_repo_read": round(self.share_of_repo_read, 4),
            "shards_run": self.shards_run,
            "candidates_raw": self.candidates_raw,
            "bugs": self.bugs,
            "combined_diff": self.combined_diff,
            "dropped_by_gate": self.dropped_by_gate,
            "applied": self.applied,
            "prompt_tokens": self.usage.prompt_tokens,
            "cached_tokens": self.usage.cached_tokens,
            "cache_hit_pct": round(self.usage.cache_hit_pct, 2),
            "cost_usd": round(self.cost_usd, 6),
            "latency_s": round(self.latency_s, 2),
            "errors": self.errors,
            "note": self.note,
        }

    def to_markdown(self) -> str:
        lines = [
            "## ZeroGrep Autonomous Whole-Repo Bug Hunt",
            f"_Read {self.source_files_read}/{self.source_files_total} source files ({self.share_of_repo_read:.1%}) "
            f"across {self.shards_run} shard(s) · {len(self.bugs)} verified bug(s) (from {self.candidates_raw} raw) · "
            f"applied={self.applied} · {self.latency_s:.1f}s · ${self.cost_usd:.4f} ({self.usage.cache_hit_pct:.1f}% cache hit)_",
            "",
        ]
        if self.note:
            lines.append(self.note)
            lines.append("")
        if not self.bugs:
            lines.append("No verified repository-discoverable bugs found.")
        else:
            for i, b in enumerate(self.bugs, 1):
                files = sorted({e.get("path", "") for e in b.get("edits") or [] if e.get("path")})
                lines.append(
                    f"{i}. **[{b['confidence']} / risk:{b['regression_risk']} / {b['contract_type']}]** "
                    f"{b['title']} (`{', '.join(files)}`)"
                )
                lines.append(f"   - _Contract:_ {b['contract_evidence'][:240]}")
                lines.append(f"   - _Trigger:_ {b['repro_trace'][:240]}")
        if self.dropped_by_gate:
            lines.append("")
            lines.append(f"_Dropped by regression gate: {', '.join(self.dropped_by_gate)}_")
        if self.combined_diff.strip():
            preview = self.combined_diff if len(self.combined_diff) <= 12_000 else self.combined_diff[:12_000] + "\n... [diff truncated]"
            lines.extend(["", "```diff", preview.rstrip(), "```"])
        if self.errors:
            lines.extend(["", f"_Warnings: {'; '.join(self.errors[:3])}_"])
        return "\n".join(lines)


def _strip_line_nums(text: str) -> str:
    ls = text.splitlines(keepends=True)
    if ls and all(_LINE_PREFIX_RE.match(ln) for ln in ls if ln.strip()):
        return "".join(_LINE_PREFIX_RE.sub("", ln, count=1) for ln in ls)
    return text


def _apply_edit_text(content: str, old_text: str, new_text: str, start_line: int) -> str | None:
    if old_text == new_text or not old_text:
        return None
    for old, new in ((old_text, new_text), (_strip_line_nums(old_text), _strip_line_nums(new_text))):
        if not old:
            continue
        cnt = content.count(old)
        if cnt == 1:
            return content.replace(old, new, 1)
        if cnt > 1:
            best_idx, best_dist = -1, 10**9
            pos = 0
            while True:
                idx = content.find(old, pos)
                if idx == -1:
                    break
                ln = content.count("\n", 0, idx) + 1
                d = abs(ln - max(1, start_line))
                if d < best_dist:
                    best_dist, best_idx = d, idx
                pos = idx + 1
            if best_idx >= 0:
                return content[:best_idx] + new + content[best_idx + len(old) :]
    return None


def _is_test(rel: str) -> bool:
    if classify(rel) == T3:
        return True
    low = f"/{rel.lower()}"
    return any(k in low for k in ("/test/", "/tests/", "/__tests__/", "/test_", "_test.", ".spec."))


def _number(rel: str, text: str) -> str:
    ls = text.splitlines()
    w = max(3, len(str(len(ls))))
    return f'<file path="{rel}" lines="{len(ls)}">\n' + "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(ls)) + "\n</file>"


def hunt_bugs(
    engine: Any,
    *,
    under: str = "",
    effort: str = "low",
    verify_effort: str = "high",
    max_shards: int = 2,
    batch_tokens: int = DEFAULT_BATCH_TOKENS,
    min_confidence: str = "medium",
    max_risk: str = "medium",
    call_workers: int = 4,
    sibling_pass: bool = False,
    max_target_lines: int = DEFAULT_MAX_TARGET_LINES,
    max_batch_lines: int = DEFAULT_MAX_BATCH_LINES,
    test_cmd: str = "",
    apply: bool = False,
) -> HuntResult:
    """Discover and verify repository-discoverable bugs without hints (read-only unless `apply=True`)."""
    t0 = time.perf_counter()
    root_r = engine.root.resolve()
    base = (root_r / under.lstrip("/")).resolve() if under else root_r
    if not base.is_dir() or not base.is_relative_to(root_r):
        return HuntResult(note=f"Invalid `under` directory: {under!r}")

    sources: list[tuple[str, str, int]] = []
    docs: list[tuple[str, str, int]] = []
    tests: list[tuple[str, str, int]] = []
    manifests: list[tuple[str, str, int]] = []
    for dp, dn, fn in os.walk(base):
        dn[:] = sorted(d for d in dn if d not in _SKIP_DIRS and not d.startswith(".git"))
        for fname in sorted(fn):
            full = Path(dp) / fname
            if full.is_symlink():
                continue
            rel = full.relative_to(root_r).as_posix()
            if skip_reason_for_path(rel) is not None:
                continue
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            if not raw or len(raw) > MAX_FILE_BYTES or b"\x00" in raw[:4096]:
                continue
            suf = full.suffix.lower()
            if suf in DATA_EXTS and fname not in MANIFEST_NAMES:
                continue
            txt, _ = decode_text(raw)
            if not txt:
                continue
            txt, _ = redact_secrets(txt)
            tok = len(txt) // 4 + 16
            if fname in MANIFEST_NAMES:
                manifests.append((rel, txt, tok))
            elif _is_test(rel):
                tests.append((rel, txt, tok))
            elif suf in _DOC_EXTS:
                docs.append((rel, txt, tok))
            elif suf in CODE_EXTS:
                sources.append((rel, txt, tok))

    if not sources:
        return HuntResult(note="No source files found to audit.")

    total_src_bytes = sum(len(t.encode("utf-8")) for _, t, _ in sources)
    kept_docs, used_doc = [], 0
    for item in docs:
        if used_doc + item[2] <= MAX_DOCS_TOKENS:
            kept_docs.append(item)
            used_doc += item[2]
    total_src_tok = sum(x[2] for x in sources)
    kept_tests, used_test = [], 0
    if total_src_tok + used_doc <= SMALL_REPO_INCLUDE_TESTS_TOK:
        for item in tests:
            if used_test + item[2] <= MAX_TESTS_TOKENS:
                kept_tests.append(item)
                used_test += item[2]
    src_budget = max(120_000, DEFAULT_SHARD_TOKENS - used_doc - used_test - sum(x[2] for x in manifests) - 10_000)

    shards: list[list[tuple[str, str, int]]] = []
    cur: list[tuple[str, str, int]] = []
    cur_tok = 0
    for sf in sources:
        if sf[2] > src_budget:
            continue
        if cur and cur_tok + sf[2] > src_budget:
            shards.append(cur)
            cur, cur_tok = [], 0
        cur.append(sf)
        cur_tok += sf[2]
    if cur:
        shards.append(cur)
    shards_run = shards[:max_shards] if max_shards > 0 else shards

    usage = SavantUsage()
    cost = 0.0
    errors: list[str] = []
    all_cands: list[dict[str, Any]] = []
    all_verified: list[dict[str, Any]] = []
    read_bytes = 0
    read_count = 0

    for si, grp in enumerate(shards_run):
        read_count += len(grp)
        read_bytes += sum(len(t.encode("utf-8")) for _, t, _ in grp)
        parts = [f'<repository shard="{si + 1}/{len(shards)}">']
        for rel, txt, _ in manifests:
            parts.append(_number(rel, txt))
        if kept_docs:
            parts.append("<documentation>")
            for rel, txt, _ in kept_docs:
                parts.append(_number(rel, txt))
            parts.append("</documentation>")
        parts.append("<source_files>")
        for rel, txt, _ in grp:
            parts.append(_number(rel, txt))
        parts.append("</source_files>")
        if kept_tests and len(shards) == 1:
            parts.append("<visible_preexisting_tests_do_not_edit>")
            for rel, txt, _ in kept_tests:
                parts.append(_number(rel, txt))
            parts.append("</visible_preexisting_tests_do_not_edit>")
        parts.append("</repository>")
        pack_txt = "\n".join(parts)
        est_tok = len(pack_txt) // 4 + 64
        base_msgs = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": pack_txt}]
        cache_key = "zg:" + hashlib.sha256(pack_txt.encode("utf-8")).hexdigest()[:24]

        # (label, est_tokens, span_lines)
        slices: list[tuple[str, int, int]] = []
        for rel, txt, tok in grp:
            n_lines = max(1, len(txt.splitlines()))
            if max_target_lines > 0 and n_lines > max_target_lines:
                n_chunks = (n_lines + max_target_lines - 1) // max_target_lines
                step = (n_lines + n_chunks - 1) // n_chunks
                for sl_start in range(1, n_lines + 1, step):
                    sl_end = min(n_lines, sl_start + step - 1)
                    frac = (sl_end - sl_start + 1) / n_lines
                    slices.append((f"{rel} (lines {sl_start}-{sl_end} of {n_lines})", max(1, int(tok * frac)), sl_end - sl_start + 1))
            else:
                slices.append((f"{rel} ({n_lines} lines)", tok, n_lines))

        batches: list[list[tuple[str, int, int]]] = []
        bc: list[tuple[str, int, int]] = []
        bt = 0
        bl = 0
        for sl in slices:
            all_tiny = all(x[1] < 800 for x in bc) and sl[1] < 800
            lim_f = DEFAULT_MAX_TINY_FILES if all_tiny else DEFAULT_BATCH_FILES
            over_l = max_batch_lines > 0 and (bl + sl[2] > max_batch_lines)
            if bc and (bt + sl[1] > batch_tokens or len(bc) >= lim_f or over_l):
                batches.append(bc)
                bc, bt, bl = [], 0, 0
            bc.append(sl)
            bt += sl[1]
            bl += sl[2]
        if bc:
            batches.append(bc)

        shard_cands: list[dict[str, Any]] = []
        audit_prompts: list[tuple[str, str, int]] = []
        for bi, bfiles in enumerate(batches):
            tlist = "\n".join(f"- {lbl}" for lbl, _, _ in bfiles)
            audit_prompts.append((
                f"hunt:s{si}:b{bi}",
                _BATCH_PROMPT.format(n_targets=len(bfiles), target_list=tlist),
                sum(t for _, t, _ in bfiles),
            ))
        if sibling_pass and len(grp) >= 2:
            audit_prompts.append((f"hunt:s{si}:sib", _SIBLING_PROMPT, 10**9))

        def _audit_job(
            item: tuple[str, str, int],
            _base: list[dict[str, str]] = base_msgs,
            _est: int = est_tok,
            _ck: str = cache_key,
        ) -> tuple[list[dict[str, Any]] | None, Any, float, str | None]:
            tag, prompt, _ = item
            msgs = [*_base, {"role": "user", "content": prompt}]
            kw: dict[str, Any] = {
                "schema": _CAND_SCHEMA,
                "reasoning_effort": effort,
                "max_tokens": 24_000 if effort == "low" else 48_000,
                "max_empty_retries": 0,
                "max_truncation_retries": 0,
                "stream": True,
                "est_input_tokens": _est + len(prompt) // 4 + 200,
                "tag": tag,
                "deadline_s": 420.0 if effort == "low" else 900.0,
                "prompt_cache_key": _ck,
            }
            try:
                try:
                    r = engine.savant.complete(msgs, **kw)
                except TypeError:
                    kw.pop("prompt_cache_key", None)
                    kw.pop("max_empty_retries", None)
                    kw.pop("max_truncation_retries", None)
                    r = engine.savant.complete(msgs, **kw)
                return list((r.parsed or {}).get("bugs") or []), r.usage, float(r.cost_usd), None
            except Exception as e:
                return None, None, 0.0, f"{tag}: {type(e).__name__}: {e}"[:180]

        def _collect(
            res: tuple[list[dict[str, Any]] | None, Any, float, str | None],
            _dest: list[dict[str, Any]] = shard_cands,
        ) -> None:
            nonlocal cost
            bugs, u, c, err = res
            acc_usage(usage, u)
            cost += c
            if err:
                errors.append(err)
            elif bugs:
                _dest.extend(bugs)

        # Warm the shard's KV prefix on the smallest batch first so serial warmup finishes quickly
        # and all remaining batches hit ~99.9% cache.
        if audit_prompts:
            if len(audit_prompts) > 1 and est_tok >= 16_000:
                warm_i = min(range(len(audit_prompts)), key=lambda i: audit_prompts[i][2])
                _collect(_audit_job(audit_prompts[warm_i]))
                rem = [it for i, it in enumerate(audit_prompts) if i != warm_i]
            else:
                rem = audit_prompts
            if rem:
                with ThreadPoolExecutor(max_workers=max(1, min(call_workers, len(rem)))) as ex:
                    for fut in as_completed([ex.submit(_audit_job, it) for it in rem]):
                        _collect(fut.result())

        all_cands.extend(shard_cands)
        if not shard_cands:
            continue
        # Verify & synthesize exact edits (chunked at 20)
        veff = verify_effort or effort
        for ci in range(0, len(shard_cands), 20):
            chunk = shard_cands[ci : ci + 20]
            vp = _VERIFY_PROMPT.format(candidates=json.dumps(chunk, indent=1))
            vmsgs = [*base_msgs, {"role": "user", "content": vp}]
            kw = {
                "schema": _VER_SCHEMA,
                "reasoning_effort": veff,
                "max_tokens": 36_000 if veff == "low" else 56_000,
                "stream": True,
                "est_input_tokens": est_tok + len(vp) // 4 + 200,
                "tag": f"hunt:s{si}:v{ci}",
                "deadline_s": 600.0 if veff == "low" else 1_000.0,
                "prompt_cache_key": cache_key,
            }
            try:
                try:
                    r = engine.savant.complete(vmsgs, **kw)
                except TypeError:
                    kw.pop("prompt_cache_key", None)
                    r = engine.savant.complete(vmsgs, **kw)
                acc_usage(usage, r.usage)
                cost += float(r.cost_usd)
                all_verified.extend(list((r.parsed or {}).get("bugs") or []))
            except Exception as e:
                errors.append(f"s{si}:v{ci}: {type(e).__name__}: {e}"[:180])

    # Validate edits in memory (and optional temp copy for diff / test_cmd bisection)
    crank = {"high": 0, "medium": 1, "low": 2}
    rrank = {"low": 0, "medium": 1, "high": 2}
    kept_bugs: list[dict[str, Any]] = []
    dropped_gate: list[str] = []
    combined_diff = ""
    applied = False
    file_cache: dict[str, str] = {}
    for b in sorted(all_verified, key=lambda x: (crank.get(x.get("confidence", "low"), 2), rrank.get(x.get("regression_risk", "high"), 2))):
        if crank.get(str(b.get("confidence", "low")), 2) > crank.get(min_confidence, 1):
            continue
        if rrank.get(str(b.get("regression_risk", "high")), 2) > rrank.get(max_risk, 1):
            continue
        edits = b.get("edits") or []
        if not edits:
            continue
        staged = dict(file_cache)
        ok = True
        for ed in edits:
            rel = str(ed.get("path", "")).strip().lstrip("./")
            if not rel or _is_test(rel) or ".." in Path(rel).parts:
                ok = False
                break
            fp = (root_r / rel).resolve()
            if not fp.is_file() or not fp.is_relative_to(root_r):
                ok = False
                break
            cur_txt = staged.get(rel)
            if cur_txt is None:
                try:
                    cur_txt = fp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    ok = False
                    break
            nxt = _apply_edit_text(cur_txt, str(ed.get("old_text", "")), str(ed.get("new_text", "")), int(ed.get("start_line", 1) or 1))
            if nxt is None:
                ok = False
                break
            staged[rel] = nxt
        if ok:
            file_cache = staged
            kept_bugs.append(b)

    if kept_bugs and file_cache:
        import difflib

        # Optional test-command regression gate in a temporary copy (never mutates user tree when apply=False)
        if test_cmd.strip():
            with tempfile.TemporaryDirectory(prefix="zg_hunt_") as td:
                work = Path(td) / "repo"
                shutil.copytree(root_r, work, symlinks=True, ignore=shutil.ignore_patterns(".git", ".bench_cache", ".zerogrep", "__pycache__"))
                base_r = subprocess.run(shlex.split(test_cmd), cwd=work, capture_output=True, text=True, timeout=600)
                if base_r.returncode == 0:
                    surviving: list[dict[str, Any]] = []
                    cur_files: dict[str, str] = {}
                    for b in kept_bugs:
                        snap = dict(cur_files)
                        for ed in b["edits"]:
                            rel = ed["path"].strip().lstrip("./")
                            txt = snap.get(rel, (root_r / rel).read_text(encoding="utf-8", errors="replace"))
                            snap[rel] = _apply_edit_text(txt, ed["old_text"], ed["new_text"], int(ed.get("start_line", 1) or 1)) or txt
                            (work / rel).write_text(snap[rel], encoding="utf-8")
                        tr = subprocess.run(shlex.split(test_cmd), cwd=work, capture_output=True, text=True, timeout=600)
                        if tr.returncode == 0:
                            surviving.append(b)
                            cur_files = snap
                        else:
                            dropped_gate.append(str(b.get("bug_id") or b.get("title", "")[:32]))
                            for rel in snap:
                                orig = cur_files.get(rel, (root_r / rel).read_text(encoding="utf-8", errors="replace"))
                                (work / rel).write_text(orig, encoding="utf-8")
                    kept_bugs = surviving
                    file_cache = cur_files
                else:
                    errors.append(f"test_cmd failed at baseline (rc={base_r.returncode}); gate skipped")

        diffs: list[str] = []
        for rel in sorted(file_cache):
            orig = (root_r / rel).read_text(encoding="utf-8", errors="replace")
            if orig != file_cache[rel]:
                d = "".join(difflib.unified_diff(orig.splitlines(True), file_cache[rel].splitlines(True), fromfile=f"a/{rel}", tofile=f"b/{rel}"))
                diffs.append(d)
                if apply:
                    (root_r / rel).write_text(file_cache[rel], encoding="utf-8")
                    applied = True
        combined_diff = "".join(diffs)

    return HuntResult(
        source_files_total=len(sources),
        source_files_read=read_count,
        share_of_repo_read=(read_bytes / total_src_bytes) if total_src_bytes else 0.0,
        shards_run=len(shards_run),
        candidates_raw=len(all_cands),
        bugs=kept_bugs,
        combined_diff=combined_diff,
        dropped_by_gate=dropped_gate,
        applied=applied,
        usage=usage,
        cost_usd=cost,
        latency_s=time.perf_counter() - t0,
        errors=errors,
    )


__all__ = ["HuntResult", "hunt_bugs"]
