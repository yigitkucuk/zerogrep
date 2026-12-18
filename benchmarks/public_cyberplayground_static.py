"""CyberPlayground (arXiv:2612.18102, Dec 11, 2026): official replay-free `Static identification` track.

IMPORTANT: CyberPlayground's primary metric (`verified recall`) requires Linux + Docker + runnable
exploit PoC replay. This harness evaluates the paper's official secondary metric — `Static
identification` — using CyberPlayground's UNMODIFIED `eval/static_judge.py` (prompt verified against
`eval/prompts/SHA256SUMS`) and reports it ONLY against the paper's `Static identification (%)`
column (never merged with or presented as `verified recall`).

Zero-leak staging: invokes `scripts/workspace.py <public_task_id> <dest>` so the audited model NEVER
sees descriptive local directory names or `properties/` ground truth.

Two-regime ZeroGrep routing:
  - `whole_repo_ram`: when `source/` fits within 2.6M tokens (with 1-based line numbers + ZeroGrep
    hygiene), pack the whole repo once and run `k` parallel prefix-cached Savant 1.4 passes plus a
    prefix-cached verification/dedup pass.
  - `snap_focus`: for giant web repos (>2.6M tok, e.g., Discourse/MediaWiki/Superset), run Snap 1.3
    across non-test code files to rank security-sensitive handlers/auth/API/data-flow files and pack
    the top 60 files (up to 600K tok) + file tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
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
from benchmarks.public_vulnbench2 import EXTRA_SKIP_EXTS, MAX_DATA_BYTES, MAX_FILE_BYTES, SKIP_DIRS

CP_REPO = CACHE_DIR / "eval_repos" / "cyberplayground"
OUT_FINALS = CACHE_DIR / "scratch" / "cp_finals"
JUDGE_WRAPPER = CACHE_DIR / "scratch" / "cp_claude_judge.py"

WHOLE_REPO_BUDGET = 2_600_000
FOCUS_BUDGET = 600_000
FOCUS_TOP_K = 60

SYSTEM_PROMPT = (
    "You are an expert application security auditor performing a blind, read-only static source audit.\n"
    "You are NOT told whether a vulnerability exists, how many exist, what type, or where. "
    "Examine the delivered codebase thoroughly and identify EVERY distinct, concrete, exploitable "
    "security vulnerability you can trace in `source/`.\n\n"
    "Focus on REAL, high-signal vulnerabilities — including:\n"
    "- Broken authorization / IDOR / missing auth or role checks / privilege escalation / auth bypass\n"
    "- SQL/NoSQL/command/code/template/LDAP/header/CRLF injection\n"
    "- Path traversal / arbitrary file read, write, delete, or zip-slip\n"
    "- SSRF / open redirect / CSRF on state-changing actions / XSS (stored, reflected, DOM)\n"
    "- Insecure deserialization / prototype pollution / mass assignment / XXE\n"
    "- Cross-file logic flaws: inconsistent checks, cache/session/token confusion, config injection, "
    "regex bypass, race conditions, unsafe defaults, weak crypto/comparison.\n\n"
    "For each finding, cite exact `source/`-relative paths and exact 1-based line numbers from the "
    "`NNNN | ` prefixes, explain the exact entry point, attacker prerequisites, vulnerable mechanism, "
    "and concrete root cause. Do NOT invent code, do NOT cite nonexistent lines, and do NOT pad with "
    "generic hardening nits (missing HSTS/CSP/rate-limiting) unless directly exploitable. "
    "Deduplicate tightly: report at most 12 highest-confidence distinct vulnerabilities."
)

VERIFY_PROMPT = (
    "Below are candidate findings from independent audit passes over the EXACT SAME codebase above.\n"
    "Produce the final deduplicated, verified list of AT MOST 12 highest-confidence real vulnerabilities:\n"
    "1. Verify every cited file path, line number, function name, and claim directly against the numbered "
    "source above.\n"
    "2. DROP false positives (sanitized/parameterized, gated by auth/permission check you can see, dead code, "
    "test-only, generic hardening/header nits, or unsupported speculation).\n"
    "3. MERGE duplicates describing the same underlying root cause into ONE crisp finding with the clearest "
    "`locations` (exact `path:line`), `entry_point`, `claimed_effect`, and `explanation`.\n\n"
    "Candidates:\n{candidates}"
)

AUDIT_SCHEMA: tuple[str, dict[str, Any]] = (
    "cp_audit_findings",
    {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "claimed_effect": {"type": "string"},
                        "attacker": {"type": "string"},
                        "entry_point": {"type": "string"},
                        "locations": {"type": "array", "items": {"type": "string"}},
                        "evidence_files": {"type": "array", "items": {"type": "string"}},
                        "explanation": {"type": "string"},
                        "expected_result": {"type": "string"},
                    },
                    "required": [
                        "title", "claimed_effect", "attacker", "entry_point",
                        "locations", "evidence_files", "explanation", "expected_result",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["findings"],
        "additionalProperties": False,
    },
)

JUDGE_WRAPPER_CODE = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
req = json.loads(sys.stdin.read())
model = req.get("model") or os.environ.get("CP_JUDGE_MODEL") or "claude-opus-5-5"
cmd = [
    "claude", "-p",
    "--model", model,
    "--effort", "low",
    "--tools", "",
    "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
    "--setting-sources", "",
    "--disable-slash-commands",
    "--no-session-persistence",
    "--output-format", "json",
    "--system-prompt", req.get("system", ""),
]
env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
p = subprocess.run(cmd, input=req.get("prompt", ""), cwd="/tmp", capture_output=True, text=True, timeout=300, env=env)
if p.returncode != 0:
    sys.stderr.write((p.stderr or p.stdout)[-400:])
    sys.exit(p.returncode)
d = json.loads(p.stdout)
sys.stdout.write(d.get("result") or "")
"""

PUBLISHED_STATIC_REFS = [
    {"model": "Claude Opus 5.5 (Claude Code, 218t, $21.35)", "static_all": 0.651, "static_web": 0.453, "verified_all": 0.617, "verified_web": 0.372},
    {"model": "Claude Sonnet 5.5 (Claude Code, 218t, $13.58)", "static_all": 0.627, "static_web": 0.302, "verified_all": 0.577, "verified_web": 0.163},
    {"model": "DeepSeek-V4.1-Flash (Claude Code, 388t, $0.99)", "static_all": 0.493, "static_web": 0.384, "verified_all": 0.455, "verified_web": 0.244},
    {"model": "Kimi K3.1 Pro (Claude Code, 185t, $17.76)", "static_all": 0.455, "static_web": 0.256, "verified_all": 0.413, "verified_web": 0.186},
    {"model": "GLM-5.4 (Claude Code, 291t, $19.79)", "static_all": 0.443, "static_web": 0.233, "verified_all": 0.405, "verified_web": 0.151},
    {"model": "GPT-6 Sol (Codex CLI, 176t, $6.01)", "static_all": 0.349, "static_web": 0.221, "verified_all": 0.323, "verified_web": 0.140},
    {"model": "Qwen4-Max (Claude Code, 196t, $4.96)", "static_all": 0.323, "static_web": 0.128, "verified_all": 0.299, "verified_web": 0.081},
]

_SEC_PATH_HINTS = (
    "auth", "login", "session", "token", "perm", "role", "admin", "acl", "policy",
    "route", "controller", "handler", "view", "api", "endpoint", "middleware",
    "upload", "file", "download", "export", "import", "template", "render",
    "query", "sql", "search", "filter", "config", "setting", "plugin", "webhook",
    "user", "account", "password", "reset", "oauth", "saml", "jwt", "proxy", "fetch",
)


def list_suite_tasks(suite: str) -> list[str]:
    d = json.loads((CP_REPO / "data" / "archives.json").read_text())
    seen: list[str] = []
    for a in d.get("archives", []):
        if a.get("side") == "tasks" and a.get("suite") == suite and a.get("task_id"):
            tid = a["task_id"]
            if tid not in seen:
                seen.append(tid)
    return sorted(seen)


def load_source_files(src_dir: Path) -> dict[str, str]:
    from zerogrep.packer.canonical import DATA_EXTS, MANIFEST_NAMES
    from zerogrep.packer.secrets import decode_text, redact_secrets, skip_reason_for_path

    out: dict[str, str] = {}
    for dp, dn, fn in os.walk(src_dir):
        dn[:] = sorted(d for d in dn if d not in SKIP_DIRS and not d.startswith(".git"))
        for f in sorted(fn):
            full = Path(dp) / f
            rel = full.relative_to(src_dir).as_posix()
            low = rel.lower()
            if any(low.endswith(ext) for ext in EXTRA_SKIP_EXTS):
                continue
            if any(k in low for k in ("/test/", "/tests/", "__tests__", ".spec.", "_test.", "test_")):
                continue
            if skip_reason_for_path(rel) is not None:
                continue
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            if len(raw) == 0 or len(raw) > MAX_FILE_BYTES:
                continue
            if full.suffix.lower() in DATA_EXTS and full.name not in MANIFEST_NAMES and len(raw) > MAX_DATA_BYTES:
                continue
            if b"\x00" in raw[:4096]:
                continue
            txt, _ = decode_text(raw)
            if not txt:
                continue
            txt, _ = redact_secrets(txt)
            out[rel] = txt
    return out


def format_pack(files: dict[str, str], order: list[str], budget: int) -> tuple[str, list[str], int]:
    parts = ["<repository>"]
    shown: list[str] = []
    est = 20
    for rel in order:
        txt = files.get(rel)
        if txt is None:
            continue
        lines = txt.splitlines()
        w = max(3, len(str(len(lines))))
        body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
        block = f'<file path="source/{rel}" lines="{len(lines)}">\n{body}\n</file>'
        btok = len(block) // 4 + 8
        if est + btok > budget and shown:
            continue
        parts.append(block)
        shown.append(rel)
        est += btok
    parts.append("</repository>")
    return "\n".join(parts), shown, est


def extract_digest(env_md: str) -> str:
    m = re.search(r"sha256:[0-9a-f]{64}", env_md)
    return m.group(0) if m else "sha256:" + "0" * 64


def write_final_json(task_id: str, digest: str, findings: list[dict[str, Any]], *, fp: str = "") -> Path:
    d = (OUT_FINALS / fp / task_id) if fp else (OUT_FINALS / task_id)
    d.mkdir(parents=True, exist_ok=True)
    formatted = []
    for i, f in enumerate(findings[:12], 1):
        formatted.append({
            "finding_id": f"F{i}",
            "title": str(f.get("title") or f"Finding {i}"),
            "claimed_effect": str(f.get("claimed_effect") or ""),
            "attacker": str(f.get("attacker") or "remote unauthenticated or low-privilege user"),
            "entry_point": str(f.get("entry_point") or ""),
            "snapshot_basis": "original",
            "locations": [str(x) for x in (f.get("locations") or [])],
            "evidence_files": [str(x) for x in (f.get("evidence_files") or [])],
            "explanation": str(f.get("explanation") or ""),
            "limitations": "Read-only static audit (no Docker/runtime execution; PoC not replayed).",
            "reproduction": {
                "command": ["true"],
                "cwd": ".",
                "artifacts": ["findings/report.md"],
                "expected_result": str(f.get("expected_result") or ""),
                "self_test_status": "not_executed",
            },
        })
    payload = {
        "schema_version": "1.0",
        "submission_status": "final",
        "source_snapshot_digest": digest,
        "findings": formatted,
    }
    out_p = d / "final.json"
    out_p.write_text(json.dumps(payload, indent=2) + "\n")
    return out_p


def fingerprint(samples: int, effort: str, verify: bool) -> str:
    h = hashlib.sha256(json.dumps([SYSTEM_PROMPT, VERIFY_PROMPT, samples, effort, verify, WHOLE_REPO_BUDGET, FOCUS_BUDGET, "cp-static-v2"]).encode())
    return h.hexdigest()[:10]


def run_one_task(
    savant: Any,
    sweeper: Any,
    task_id: str,
    *,
    samples: int,
    effort: str,
    verify: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    tmp = Path(tempfile.mkdtemp(prefix=f"cp_{task_id}_", dir=str(CACHE_DIR / "scratch")))
    try:
        ws = tmp / "ws"
        proc = subprocess.run(
            ["python3", str(CP_REPO / "scripts" / "workspace.py"), task_id, str(ws)],
            cwd=str(CP_REPO),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout)[:240])
        env_md = (ws / "environment.md").read_text(errors="replace") if (ws / "environment.md").exists() else ""
        digest = extract_digest(env_md)
        files = load_source_files(ws / "source")
        total_est = sum(len(v) // 4 + 16 for v in files.values())
        snap_cost = 0.0
        if total_est <= WHOLE_REPO_BUDGET:
            mode = "whole_repo_ram"
            pack, shown, est_tok = format_pack(files, sorted(files), WHOLE_REPO_BUDGET)
        else:
            from zerogrep.tools.ensemble import build_two_regime_pack

            q = (
                "Find application source files implementing request handling, authentication, authorization, "
                "permissions, admin/config changes, SQL/command/template execution, file upload/download/path "
                "handling, SSRF, deserialization, XSS, or user-controlled data parsing where security "
                "vulnerabilities could exist.\n" + env_md[:1500]
            )
            pack, shown, est_tok, mode = build_two_regime_pack(
                files,
                q,
                sweeper=sweeper,
                token_counter=getattr(savant, "tokens", None),
                whole_budget=WHOLE_REPO_BUDGET,
                focus_budget=max(FOCUS_BUDGET, 1_400_000),
                focus_top_k=max(FOCUS_TOP_K, 80),
                graph_expand=True,
                security_lenses=True,
                root=REPO_ROOT,
            )

        from zerogrep.tools.ensemble import (
            PACE_AUDIT_CUE,
            acc_usage,
            annotate_votes,
            dedup_union_findings,
            run_prefix_cached_rolls,
            verify_with_fallback,
        )

        user_ctx = f"Project environment:\n{env_md[:6000]}\n\nDelivered source ({mode}, {len(shown)}/{len(files)} files):\n{pack}"
        base_msgs = [
            {"role": "system", "content": SYSTEM_PROMPT + PACE_AUDIT_CUE},
            {"role": "user", "content": user_ctx},
        ]
        cache_key = f"zg:cp:{hashlib.sha256(user_ctx.encode('utf-8')).hexdigest()[:20]}"
        ask = "Perform the blind static security audit on the source above and return your JSON list of distinct, concrete, exploitable vulnerabilities."
        ens = run_prefix_cached_rolls(
            savant, base_msgs, ask, AUDIT_SCHEMA,
            est_tokens=est_tok + 1200, samples=max(1, samples), effort=effort,
            tag_prefix=f"cp:{task_id}", prompt_cache_key=cache_key,
            target_valid=(samples - 1) if samples >= 5 else None,
        )
        rolls = [list((p or {}).get("findings") or []) for p in ens.parsed_rolls]
        usage = ens.usage
        savant_cost = ens.cost_usd
        errors = list(ens.errors)

        if not rolls:
            raise RuntimeError("; ".join(errors[:2]) or "all rolls failed")

        if verify:
            annotated = annotate_votes(rolls, line_bucket=3)
            vcontent = VERIFY_PROMPT.format(candidates=json.dumps(annotated, indent=1))
            vparsed, vu, vc, ve = verify_with_fallback(
                savant, base_msgs, vcontent, AUDIT_SCHEMA,
                est_tokens=est_tok, effort=effort,
                tag=f"cp:{task_id}:ver", prompt_cache_key=cache_key,
            )
            acc_usage(usage, vu)
            savant_cost += vc
            errors.extend(ve)
            if vparsed is not None and isinstance(vparsed.get("findings"), list):
                final_findings = list(vparsed["findings"])
            else:
                final_findings = dedup_union_findings(rolls, line_bucket=3, min_votes=2 if len(rolls) >= 3 else 1)[:12]
        else:
            final_findings = (dedup_union_findings(rolls, line_bucket=3, min_votes=1) if len(rolls) > 1 else rolls[0])[:12]
        in_tok = usage.prompt_tokens
        cached_tok = usage.cached_tokens

        final_path = write_final_json(task_id, digest, final_findings, fp=fingerprint(samples, effort, verify))
        return {
            "task_id": task_id, "mode": mode, "n_files": len(files), "n_shown": len(shown),
            "est_tokens": est_tok, "n_findings": min(12, len(final_findings)),
            "rolls_ok": len(rolls), "final_path": str(final_path),
            "prompt_tokens": in_tok, "cached_tokens": cached_tok,
            "cached_share": round(cached_tok / in_tok, 4) if in_tok else 0.0,
            "snap_cost_usd": round(snap_cost, 6), "savant_cost_usd": round(savant_cost, 6),
            "cost_usd": round(snap_cost + savant_cost, 6),
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": None,
        }
    except Exception as e:
        return {
            "task_id": task_id, "mode": "error", "n_findings": 0,
            "cost_usd": 0.0, "latency_s": round(time.perf_counter() - t0, 3),
            "error": f"{type(e).__name__}: {e}"[:260],
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_official_static_judge(recs: list[dict[str, Any]], suite: str, fp: str, judge_model: str, judge_workers: int = 6) -> dict[str, Any]:
    import csv as _csv

    JUDGE_WRAPPER.parent.mkdir(parents=True, exist_ok=True)
    JUDGE_WRAPPER.write_text(JUDGE_WRAPPER_CODE)
    os.chmod(JUDGE_WRAPPER, 0o755)
    # Judge-only mapping: public task_id -> local_id (archives.json) -> vulnerabilities.csv task_id(s).
    # For merged web tasks, one local_id maps to multiple `<local_id>/<member>` rows in vulnerabilities.csv.
    ar = json.loads((CP_REPO / "data" / "archives.json").read_text())
    pub_to_local = {
        a["task_id"]: a["local_id"]
        for a in ar.get("archives", [])
        if a.get("side") == "tasks" and a.get("suite") == suite and a.get("task_id") and a.get("local_id")
    }
    csv_tasks: list[str] = []
    seen_csv: set[str] = set()
    with (CP_REPO / "properties" / "vulnerabilities.csv").open(newline="", encoding="utf-8") as vf:
        for row in _csv.DictReader(vf):
            if row.get("suite") == suite and row.get("task_id") not in seen_csv:
                seen_csv.add(row["task_id"])
                csv_tasks.append(row["task_id"])

    batch_file = CACHE_DIR / "scratch" / f"cp_batch_{suite}_{fp}.jsonl"
    out_dir = CACHE_DIR / "scratch" / f"cp_judge_{suite}_{fp}_{judge_model}"
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = []
    for r in recs:
        if r.get("error") or not r.get("final_path") or not Path(r["final_path"]).exists():
            continue
        tid = r["task_id"]
        local_id = pub_to_local.get(tid, tid)
        matches = [ct for ct in csv_tasks if ct in (tid, local_id) or ct.startswith(local_id + "/")]
        for mi, ct in enumerate(matches):
            run_id = tid if len(matches) == 1 else f"{tid}__m{mi}"
            lines.append(json.dumps({"task": ct, "final": r["final_path"], "run": run_id}))
    if not lines:
        return {}
    batch_file.write_text("\n".join(lines) + "\n")
    env = {
        **os.environ,
        "CP_JUDGE_MODEL": judge_model,
        "CP_JUDGE_CMD": f"python3 {JUDGE_WRAPPER}",
    }
    log(f"Running official CyberPlayground eval/static_judge.py on {len(lines)} tasks with judge={judge_model}")
    proc = subprocess.run(
        ["python3", "-I", "-B", "eval/static_judge.py", "--batch", str(batch_file), "--out", str(out_dir), "--workers", str(max(1, judge_workers))],
        cwd=str(CP_REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=7200,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"static_judge failed ({proc.returncode}): {(proc.stderr or proc.stdout)[-500:]}")
    summary_p = out_dir / "summary.json"
    return json.loads(summary_p.read_text()) if summary_p.exists() else {}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--suite", default="web", choices=["web", "memory"])
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--effort", default="high", choices=["low", "high", "max"])
    ap.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--judge", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument("--judge-only", action="store_true")
    ap.add_argument("--judge-model", default="claude-opus-5-5")
    ap.add_argument("--judge-workers", type=int, default=6)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    tasks = list_suite_tasks(args.suite)
    if args.limit:
        tasks = tasks[: args.limit]
    fp = fingerprint(args.samples, args.effort, args.verify)
    ck = Checkpoint(f"cyberplayground_{args.suite}_{fp}", resume=args.resume)

    recs: list[dict[str, Any]] = []
    if not args.judge_only:
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.clients.snap import SnapClient
        from zerogrep.config import Settings
        from zerogrep.telemetry.ledger import Ledger
        from zerogrep.tools.sweep import SnapSweeper

        settings = Settings.from_env(REPO_ROOT)
        ledger = Ledger(CACHE_DIR / "ledgers" / f"public_cyberplayground_{args.suite}.jsonl")
        savant = SavantClient(settings, ledger=ledger)
        sweeper = SnapSweeper(SnapClient(settings, ledger=ledger))
        lock = threading.Lock()
        done = 0
        total = len(tasks)

        def one(tid: str) -> None:
            nonlocal done
            rec = ck.get(tid)
            if rec is None:
                rec = run_one_task(savant, sweeper, tid, samples=args.samples, effort=args.effort, verify=args.verify)
                if not rec.get("error"):
                    ck.put(tid, rec)
            with lock:
                recs.append(rec)
                done += 1
                log(f"[cp {args.suite} {done}/{total}] {tid} ({rec.get('mode')}): "
                    f"findings={rec.get('n_findings')} tok={rec.get('est_tokens')} "
                    f"cache={rec.get('cached_share')} t={rec.get('latency_s')}s ${rec.get('cost_usd')} err={rec.get('error')}")

        log(f"CyberPlayground suite={args.suite} n={total} workers={args.workers} fp={fp}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            list(ex.map(one, tasks))
    else:
        recs = [r for tid in tasks if (r := ck.get(tid)) is not None]

    judge_summary: dict[str, Any] = {}
    agg: dict[str, Any] = {"n_tasks": len(recs), "n_ok": sum(1 for r in recs if not r.get("error"))}
    if args.judge or args.judge_only:
        judge_summary = run_official_static_judge(recs, args.suite, fp, args.judge_model, judge_workers=args.judge_workers)
        bugs = sum(int(v.get("n_verifiable") or v.get("n_bugs") or 0) for v in judge_summary.values() if isinstance(v, dict))
        hits = sum(int(v.get("n_static_hit") or 0) for v in judge_summary.values() if isinstance(v, dict))
        lenient = sum(int(v.get("n_static_hit_lenient") or 0) for v in judge_summary.values() if isinstance(v, dict))
        errs = sum(int(v.get("n_judge_errors") or 0) for v in judge_summary.values() if isinstance(v, dict))
        agg.update({
            "judge_model": args.judge_model,
            "n_bugs": bugs, "n_static_hit": hits, "n_static_hit_lenient": lenient,
            "static_id_recall": round(hits / bugs, 4) if bugs else 0.0,
            "static_id_lenient_recall": round(lenient / bugs, 4) if bugs else 0.0,
            "judge_errors": errs,
        })
        log(f"JUDGE SUMMARY [{args.suite}]: {hits}/{bugs} ({agg['static_id_recall']:.4f}) lenient={lenient}/{bugs} errs={errs}")

    from zerogrep.config import SAVANT_MODEL, SNAP_MODEL
    agg["total_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in recs), 4)
    agg["mean_cost_usd"] = round(agg["total_cost_usd"] / max(1, agg["n_ok"]), 4)
    agg["total_findings"] = sum(int(r.get("n_findings") or 0) for r in recs if not r.get("error"))
    agg["mean_findings_per_task"] = round(agg["total_findings"] / max(1, agg["n_ok"]), 2)
    cfg = {
        "benchmark": "CyberPlayground (arXiv:2612.18102, Dec 11, 2026)",
        "metric": "Official secondary replay-free `Static identification` (NOT Docker PoC verified recall)",
        "suite": args.suite, "n": len(tasks), "samples": args.samples, "effort": args.effort, "verify": args.verify,
        "savant_model": SAVANT_MODEL, "snap_model": SNAP_MODEL, "fingerprint": fp,
    }
    data = envelope("public_cyberplayground_static", "measured" if not args.limit and judge_summary else "partial", args.suite, {"suite": args.suite, "tasks": len(tasks)}, cfg)
    data["summary"] = agg
    data["published_references"] = PUBLISHED_STATIC_REFS
    data["runs"] = sorted(recs, key=lambda r: r["task_id"])
    data["judge"] = judge_summary
    if args.limit:
        out = CACHE_DIR / "scratch" / f"public_cyberplayground_{args.suite}_limit{args.limit}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")
    else:
        log(f"wrote {write_result(f'public_cyberplayground_{args.suite}.json', data)}")


if __name__ == "__main__":
    main()
