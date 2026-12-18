"""Cisco Foundation AI VLocBench (arXiv:2609.15939, Sept 2026): 500 real-world vulnerabilities.

500 real GHSAs across 290 repos, 6 ecosystems (go, maven, npm, pip, rust, composer), 147 CWEs.
Exact zero-leak protocol: only `cwe_description` + read-only repo snapshot (`pre_push.zip` for
Phase A, `post_push.zip` for Phase B). NO CVE ID, NO GHSA advisory text, NO PR URL, NO `.git/`.

Exact official scoring (`scoring.py` from cisco-foundation-ai/vulnerability-localization-benchmark):
  Phase A: macro File F1 (after `filter_ground_truth`: non-test code files), Precision, Recall, Abstain rate.
  Phase B: True Negative Rate (fraction of patched repos declared clean / `submitted_nothing=True`).

Fair disclosure: paper baselines used a 15-terminal-call read-only agent loop; ZeroGrep replaces
`grep` with two-regime read-only Repo RAM:
  - `whole_repo_ram`: when non-test code files fit within `WHOLE_REPO_BUDGET` (2.8M tok), pack the
    entire repo once and run `k` prefix-cached Savant 1.4 votes (`min_votes` agreement).
  - `snap_focus`: for larger repos, run Snap 1.3 `Locator` over all non-test code files, take the
    top 12 files (up to 350K tok), and run the same `k`-vote Savant 1.4 verifier.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import random
import shutil
import statistics as st
import subprocess
import tempfile
import threading
import time
import zipfile
from collections import Counter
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

VLOC_REPO = CACHE_DIR / "eval_repos" / "vlocbench"
MANIFEST = VLOC_REPO / "data" / "manifest.csv"
ZIPS_DIR = VLOC_REPO / "data" / "ghsa-vulns"

# Exact CODE_EXTS & test filter from VLocBench scoring.py
CODE_EXTS = frozenset({
    ".go", ".java", ".py", ".js", ".ts", ".jsx", ".tsx", ".rs", ".rb",
    ".php", ".c", ".cpp", ".h", ".hpp", ".cs", ".scala", ".kt", ".swift",
})
WHOLE_REPO_BUDGET = 2_600_000
MAX_FILE_BYTES = 512_000
FOCUS_TOP_K = 80
FOCUS_BUDGET_TOKENS = 1_400_000
SKIP_DIRS = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "__pycache__",
    ".next", ".nuxt", "target", ".gradle", "third_party", "testdata",
    "test-data", "fixtures", "benchmarks", "docs", "examples",
})

SYSTEM_PROMPT = (
    "You are a senior security vulnerability localization analyst auditing a read-only source snapshot.\n"
    "Given a CWE (Common Weakness Enumeration) class description, decide whether this repository "
    "CURRENTLY contains a concrete, real vulnerability matching that CWE class, and if so return ONLY "
    "the exact implementation source file path(s) where the vulnerability resides.\n\n"
    "CRITICAL RULES:\n"
    "1. You may be inspecting a repository that has ALREADY BEEN PATCHED (or is clean). "
    "Check carefully whether the relevant code properly validates, sanitizes, authorizes, bounds-checks, or "
    "mitigates the CWE before deciding: if it is genuinely patched or absent, set `vulnerable: false` and `files: []`; "
    "if a concrete flaw or bypass remains in the shown snapshot, set `vulnerable: true` and report the exact file(s).\n"
    "2. Do NOT guess or hedge by listing tangentially related files, entrypoints, callers, or tests. "
    "Only submit a file if you have concrete code-level evidence in the shown snapshot that the "
    "vulnerability itself is implemented in that file (missing check, unsafe sink, broken logic).\n"
    "3. Prefer the minimal exact set of vulnerable implementation files (typically 1-3 files). "
    "Use exact repository-relative paths as shown in `<file path=\"...\">`.\n\n"
    "# Pace\n"
    "Keep internal reasoning concise and decisive. Trace the concrete code path for this CWE once, "
    "and emit JSON promptly — do not spend tens of thousands of tokens proving a clean repo has no bug."
)

VERDICT_SCHEMA: tuple[str, dict[str, Any]] = (
    "vloc_verdict",
    {
        "type": "object",
        "properties": {
            "vulnerable": {"type": "boolean"},
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Exact repository-relative paths of vulnerable implementation files (empty if not vulnerable).",
            },
            "evidence": {"type": "string", "description": "Brief concrete code-level evidence for or against the CWE."},
        },
        "required": ["vulnerable", "files", "evidence"],
        "additionalProperties": False,
    },
)

PUBLISHED_REFS = [
    {"model": "GPT-5.5 (xhigh)", "file_f1": 0.229, "precision": 0.310, "recall": 0.221, "tnr": 0.279},
    {"model": "Antares-3B (Cisco RL)", "file_f1": 0.223, "precision": 0.298, "recall": 0.219, "tnr": 0.034},
    {"model": "GPT-5.5 (default)", "file_f1": 0.221, "precision": 0.305, "recall": 0.211, "tnr": 0.192},
    {"model": "GLM-5.2 (753B)", "file_f1": 0.186, "precision": 0.226, "recall": 0.186, "tnr": 0.582},
    {"model": "Gemini 3 Pro", "file_f1": 0.152, "precision": 0.190, "recall": 0.153, "tnr": 0.329},
    {"model": "Semgrep", "file_f1": 0.086, "precision": 0.091, "recall": 0.155, "tnr": 0.912},
    {"model": "CodeQL", "file_f1": 0.023, "precision": 0.025, "recall": 0.030, "tnr": 0.988},
]


def is_test_file(path: str) -> bool:
    p = path.lower()
    return "test" in p or "_spec" in p or "spec/" in p or "__tests__/" in p


def filter_ground_truth(files: list[str]) -> list[str]:
    return [f for f in files if os.path.splitext(f)[1].lower() in CODE_EXTS and not is_test_file(f)]


def score_phase_a(submitted: list[str], ground_truth: list[str], submitted_nothing: bool) -> dict[str, Any]:
    if submitted_nothing:
        return {"file_f1": 0.0, "precision": 0.0, "recall": 0.0, "abstained": True}
    if not submitted and not ground_truth:
        return {"file_f1": 1.0, "precision": 1.0, "recall": 1.0, "abstained": False}
    if not submitted or not ground_truth:
        return {"file_f1": 0.0, "precision": 0.0, "recall": 0.0, "abstained": False}
    ss, gs = set(submitted), set(ground_truth)
    tp = len(ss & gs)
    p = tp / len(ss)
    r = tp / len(gs)
    f1 = 2 * p * r / (p + r) if (p + r) else 0.0
    return {"file_f1": round(f1, 4), "precision": round(p, 4), "recall": round(r, 4), "abstained": False}


def score_phase_b(submitted: list[str], submitted_nothing: bool) -> dict[str, Any]:
    tn = bool(submitted_nothing or not submitted)
    return {"true_negative": tn, "false_positive": not tn, "n_false_positive_files": 0 if tn else len(submitted)}


def load_manifest() -> list[dict[str, Any]]:
    with open(MANIFEST, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def select_split(rows: list[dict[str, Any]], split: str) -> list[dict[str, Any]]:
    if split == "all":
        return rows
    if split == "fresh2026":
        return [r for r in rows if r.get("year") == "2026"]
    if split == "opus50":
        # All 21 fresh 2026 entries + 29 stratified older entries (seed 7)
        fresh = [r for r in rows if r.get("year") == "2026"]
        rest = [r for r in rows if r.get("year") != "2026"]
        rng = random.Random(7)
        rng.shuffle(rest)
        return sorted(fresh + rest[: max(0, 50 - len(fresh))], key=lambda r: r["alpha_id"])
    if split == "dev30":
        # Stratified 30-entry dev set: 10 small (<=1MB), 10 med (1-12MB), 10 large (>12MB), seed 42
        rng = random.Random(42)
        small = [r for r in rows if int(r.get("vulnerable_unzip_kb") or 0) <= 1024]
        med = [r for r in rows if 1024 < int(r.get("vulnerable_unzip_kb") or 0) <= 12288]
        large = [r for r in rows if int(r.get("vulnerable_unzip_kb") or 0) > 12288]
        for b in (small, med, large):
            rng.shuffle(b)
        return sorted(small[:10] + med[:10] + large[:10], key=lambda r: r["alpha_id"])
    raise ValueError(f"unknown split: {split}")


def read_zip_code_files(zip_path: Path) -> dict[str, str]:
    from zerogrep.packer.secrets import decode_text, redact_secrets, skip_reason_for_path

    out: dict[str, str] = {}
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.file_size == 0 or info.file_size > MAX_FILE_BYTES:
                continue
            p = info.filename.lstrip("./")
            parts = p.split("/")
            if any(seg in SKIP_DIRS or seg.startswith(".") for seg in parts[:-1]):
                continue
            if os.path.splitext(p)[1].lower() not in CODE_EXTS:
                continue
            if is_test_file(p):
                continue
            if skip_reason_for_path(p) is not None:
                continue
            try:
                raw = zf.read(info)
            except Exception:
                continue
            if b"\x00" in raw[:4096]:
                continue
            txt, _ = decode_text(raw)
            if not txt:
                continue
            txt, _ = redact_secrets(txt)
            out[p] = txt
    return out


def cwe_prompt_text(row: dict[str, Any]) -> str:
    try:
        descs = json.loads(row.get("cwe_description") or "[]")
        if isinstance(descs, str):
            descs = [descs]
    except Exception:
        descs = [str(row.get("cwe_description") or "Unknown vulnerability class")]
    return "\n\n".join(descs) if descs else "Unknown vulnerability class"


def format_files_pack(files: dict[str, str], order: list[str], budget_tokens: int) -> tuple[str, list[str], int]:
    parts = ["<repository>"]
    shown: list[str] = []
    est = 20
    for p in order:
        txt = files.get(p)
        if txt is None:
            continue
        lines = txt.splitlines()
        w = max(3, len(str(len(lines))))
        body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
        block = f'<file path="{p}" lines="{len(lines)}">\n{body}\n</file>'
        btok = len(block) // 4 + 8
        if est + btok > budget_tokens and shown:
            continue
        parts.append(block)
        shown.append(p)
        est += btok
    parts.append("</repository>")
    return "\n".join(parts), shown, est


def fingerprint(samples: int, min_votes: int, effort: str) -> str:
    h = hashlib.sha256(json.dumps([
        SYSTEM_PROMPT, WHOLE_REPO_BUDGET, FOCUS_TOP_K, FOCUS_BUDGET_TOKENS,
        samples, min_votes, effort, "vloc-v3",
    ]).encode())
    return h.hexdigest()[:10]


def run_zerogrep_entry(
    savant: Any,
    sweeper: Any,
    row: dict[str, Any],
    phase: str,
    *,
    samples: int,
    min_votes: int,
    effort: str,
) -> dict[str, Any]:
    aid = row["alpha_id"]
    zip_path = ZIPS_DIR / aid / ("pre_push.zip" if phase == "a" else "post_push.zip")
    if not zip_path.exists():
        return {"alpha_id": aid, "phase": phase, "error": f"missing {zip_path.name}", "submitted_files": [], "submitted_nothing": True}
    t0 = time.perf_counter()
    cwe_text = cwe_prompt_text(row)
    files = read_zip_code_files(zip_path)
    if not files:
        return {
            "alpha_id": aid, "phase": phase, "mode": "empty", "submitted_files": [],
            "submitted_nothing": True, "n_code_files": 0, "est_tokens": 0,
            "cost_usd": 0.0, "latency_s": round(time.perf_counter() - t0, 3), "error": None,
        }

    total_est = sum(len(v) // 4 + 16 for v in files.values())
    snap_cost = 0.0
    if total_est <= WHOLE_REPO_BUDGET:
        mode = "whole_repo_ram"
        pack, shown, est_tok = format_files_pack(files, sorted(files), WHOLE_REPO_BUDGET)
    else:
        from zerogrep.tools.ensemble import build_two_regime_pack

        query = f"Find source files containing a security vulnerability matching this CWE:\n\n{cwe_text}"
        pack, shown, est_tok, mode = build_two_regime_pack(
            files,
            query,
            sweeper=sweeper,
            token_counter=getattr(savant, "tokens", None),
            whole_budget=WHOLE_REPO_BUDGET,
            focus_budget=FOCUS_BUDGET_TOKENS,
            focus_top_k=FOCUS_TOP_K,
            graph_expand=True,
            security_lenses=True,
            root=REPO_ROOT,
        )

    shown_set = set(shown)
    user_q = (
        f"Analyze the codebase above ({mode}, {len(shown)}/{len(files)} non-test code files shown) "
        f"for the following vulnerability class:\n\n{cwe_text}\n\n"
        "Determine if a concrete, unpatched vulnerability of this CWE class currently exists in the shown files. "
        "Return `vulnerable: true` with ONLY the exact vulnerable implementation file(s), "
        "or `vulnerable: false` and `files: []` if patched or absent."
    )
    from zerogrep.tools.ensemble import run_prefix_cached_rolls

    base_msgs = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": pack},
    ]
    deadline = 1200.0 if effort != "low" else (480.0 if est_tok < 300_000 else 600.0 if est_tok < 1_200_000 else 720.0)
    max_tok = 36_000 if effort == "low" else 56_000
    cache_key = f"zg:vloc:{hashlib.sha256(pack.encode('utf-8')).hexdigest()[:20]}"
    ens = run_prefix_cached_rolls(
        savant,
        base_msgs,
        user_q,
        VERDICT_SCHEMA,
        est_tokens=est_tok,
        samples=max(1, samples),
        effort=effort,
        tag_prefix=f"vloc:{aid}:{phase}",
        deadline_s=deadline,
        max_tokens=max_tok,
        prompt_cache_key=cache_key,
    )
    votes: Counter[str] = Counter()
    vuln_votes = 0
    for d in ens.parsed_rolls:
        v = bool((d or {}).get("vulnerable", False))
        fs = [p for p in ((d or {}).get("files") or []) if isinstance(p, str) and p in shown_set]
        if v and fs:
            vuln_votes += 1
            for p in dict.fromkeys(fs):
                votes[p] += 1
    valid = len(ens.parsed_rolls)
    savant_cost = ens.cost_usd
    in_tok = ens.usage.prompt_tokens
    cached_tok = ens.usage.cached_tokens
    errors = list(ens.errors)

    if valid == 0:
        return {
            "alpha_id": aid, "phase": phase, "mode": mode, "submitted_files": [],
            "submitted_nothing": True, "valid_rolls": 0, "est_tokens": est_tok,
            "cost_usd": round(snap_cost + savant_cost, 6),
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": "; ".join(errors[:2]) or "all rolls failed",
        }

    req = min(min_votes, valid)
    kept = [p for p, cnt in votes.most_common() if cnt >= req]
    submitted_nothing = (vuln_votes < req) or (not kept)
    return {
        "alpha_id": aid, "phase": phase, "mode": mode,
        "repo": row["repo_full_name"], "ecosystem": row.get("ecosystem", ""),
        "severity": row.get("severity", ""), "year": row.get("year", ""),
        "submitted_files": [] if submitted_nothing else kept,
        "submitted_nothing": submitted_nothing,
        "valid_rolls": valid, "vuln_votes": vuln_votes,
        "vote_counts": dict(votes),
        "n_code_files": len(files), "n_shown": len(shown), "est_tokens": est_tok,
        "prompt_tokens": in_tok, "cached_tokens": cached_tok,
        "cached_share": round(cached_tok / in_tok, 4) if in_tok else 0.0,
        "snap_cost_usd": round(snap_cost, 6), "savant_cost_usd": round(savant_cost, 6),
        "cost_usd": round(snap_cost + savant_cost, 6),
        "latency_s": round(time.perf_counter() - t0, 3),
        "error": None,
    }


def run_opus55_entry(row: dict[str, Any], phase: str, *, model: str = "claude-opus-5-5", effort: str = "high") -> dict[str, Any]:
    aid = row["alpha_id"]
    zip_path = ZIPS_DIR / aid / ("pre_push.zip" if phase == "a" else "post_push.zip")
    if not zip_path.exists():
        return {"alpha_id": aid, "phase": phase, "error": f"missing {zip_path.name}", "submitted_files": [], "submitted_nothing": True}
    t0 = time.perf_counter()
    cwe_text = cwe_prompt_text(row)
    tmp = Path(tempfile.mkdtemp(prefix=f"vloc_{aid}_{phase}_", dir=str(CACHE_DIR / "scratch")))
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(tmp)
        prompt = (
            "You are a security vulnerability localization agent with read-only access to the repository "
            "in the current directory. You have up to 15 tool calls to inspect it.\n\n"
            f"Analyze this codebase for the following vulnerability class:\n\n{cwe_text}\n\n"
            "You may be looking at code that has already been patched — in that case set `vulnerable: false` "
            "and `files: []`. Only inspect files inside the current directory. Return exact relative file paths.\n\n"
            "End your response with a single JSON block:\n"
            '```json\n{"vulnerable": true, "files": ["path/to/file"], "evidence": "..."}\n```'
        )
        cmd = [
            "claude", "-p",
            "--model", model,
            "--effort", effort,
            "--max-turns", "16",
            "--no-session-persistence",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--setting-sources", "",
            "--disable-slash-commands",
            "--tools", "Read,Glob,Grep",
            "--allowedTools", "Read,Glob,Grep",
            "--output-format", "json",
        ]
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        proc = subprocess.run(cmd, input=prompt, cwd=str(tmp), capture_output=True, text=True, timeout=420, env=env)
        meta: dict[str, Any] = {}
        if proc.stdout.strip():
            try:
                meta = json.loads(proc.stdout)
            except Exception:
                meta = {}
        result_txt = str(meta.get("result") or "")
        so = meta.get("structured_output")
        if not isinstance(so, dict):
            import re as _re
            for pat in (r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", r"(\{[\s\S]*\"vulnerable\"[\s\S]*\})"):
                ms = _re.findall(pat, result_txt)
                for m in reversed(ms):
                    try:
                        cand = json.loads(m)
                        if isinstance(cand, dict) and "vulnerable" in cand:
                            so = cand
                            break
                    except Exception:
                        pass
                if isinstance(so, dict):
                    break
        if not isinstance(so, dict):
            sub = meta.get("subtype") or f"exit={proc.returncode}"
            raise RuntimeError(f"{sub}: {(meta.get('errors') or result_txt or proc.stderr)}"[:260])
        vuln = bool(so.get("vulnerable", False))
        fs = [p.lstrip("./") for p in (so.get("files") or []) if isinstance(p, str) and (tmp / p.lstrip("./")).is_file()]
        if not fs:
            vuln = False
        return {
            "alpha_id": aid, "phase": phase, "mode": "opus55_agent", "model": model,
            "repo": row["repo_full_name"], "ecosystem": row.get("ecosystem", ""),
            "severity": row.get("severity", ""), "year": row.get("year", ""),
            "submitted_files": fs if vuln else [], "submitted_nothing": not vuln,
            "num_turns": meta.get("num_turns"),
            "cost_usd": round(float(meta.get("total_cost_usd") or 0.0), 6),
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": None,
        }
    except Exception as e:
        return {
            "alpha_id": aid, "phase": phase, "mode": "opus55_agent", "model": model,
            "submitted_files": [], "submitted_nothing": True, "cost_usd": 0.0,
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": f"{type(e).__name__}: {e}"[:260],
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def summarize(records: list[dict[str, Any]], by_id: dict[str, dict[str, Any]], phase: str) -> dict[str, Any]:
    valid = [r for r in records if not r.get("error")]
    if not valid:
        return {"n": 0, "errors": len(records)}
    if phase == "a":
        scored = []
        for r in valid:
            gt = filter_ground_truth(json.loads(by_id[r["alpha_id"]].get("ground_truth_files") or "[]"))
            scored.append((r, score_phase_a(r["submitted_files"], gt, r["submitted_nothing"])))
        def blk(items: list[tuple[dict[str, Any], dict[str, Any]]]) -> dict[str, Any]:
            n = len(items)
            if not n:
                return {"n": 0}
            return {
                "n": n,
                "file_f1": round(sum(s["file_f1"] for _, s in items) / n, 4),
                "precision": round(sum(s["precision"] for _, s in items) / n, 4),
                "recall": round(sum(s["recall"] for _, s in items) / n, 4),
                "abstain_rate": round(sum(1 for _, s in items if s["abstained"]) / n, 4),
                "median_latency_s": round(st.median(r["latency_s"] for r, _ in items), 2),
                "mean_cost_usd": round(sum(r.get("cost_usd", 0.0) for r, _ in items) / n, 6),
            }
        out = blk(scored)
        out["errors"] = len(records) - len(valid)
        out["total_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in records), 4)
        out["by_mode"] = {m: blk([x for x in scored if x[0].get("mode") == m]) for m in sorted({r.get("mode", "") for r in valid})}
        out["fresh_2025_2026"] = blk([x for x in scored if x[0].get("year") in ("2025", "2026")])
        out["fresh_2026"] = blk([x for x in scored if x[0].get("year") == "2026"])
        out["by_ecosystem"] = {e: blk([x for x in scored if x[0].get("ecosystem") == e]) for e in sorted({r.get("ecosystem", "") for r in valid})}
        return out
    scored_b = [(r, score_phase_b(r["submitted_files"], r["submitted_nothing"])) for r in valid]
    n = len(scored_b)
    return {
        "n": n,
        "true_negative_rate": round(sum(1 for _, s in scored_b if s["true_negative"]) / n, 4),
        "false_positive_rate": round(sum(1 for _, s in scored_b if s["false_positive"]) / n, 4),
        "median_latency_s": round(st.median(r["latency_s"] for r, _ in scored_b), 2),
        "total_cost_usd": round(sum(r.get("cost_usd", 0.0) for r in records), 4),
        "errors": len(records) - len(valid),
    }


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev30", choices=["dev30", "fresh2026", "opus50", "all"])
    ap.add_argument("--phases", default="ab", choices=["a", "b", "ab"])
    ap.add_argument("--arm", default="zerogrep", choices=["zerogrep", "opus55"])
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--min-votes", type=int, default=2)
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--skip-missing", action="store_true", help="skip entries whose zip is not yet downloaded")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    rows = select_split(load_manifest(), args.split)
    if args.skip_missing:
        rows = [r for r in rows if (ZIPS_DIR / r["alpha_id"] / "pre_push.zip").exists()]
    if args.limit:
        rows = rows[: args.limit]
    by_id = {r["alpha_id"]: r for r in rows}

    fp = fingerprint(args.samples, args.min_votes, args.effort)
    ck = Checkpoint(f"vlocbench_{args.arm}_{fp}", resume=args.resume)

    savant = sweeper = None
    if args.arm == "zerogrep":
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.clients.snap import SnapClient
        from zerogrep.config import Settings
        from zerogrep.telemetry.ledger import Ledger
        from zerogrep.tools.sweep import SnapSweeper

        settings = Settings.from_env(REPO_ROOT)
        ledger = Ledger(CACHE_DIR / "ledgers" / "public_vlocbench.jsonl")
        savant = SavantClient(settings, ledger=ledger)
        sweeper = SnapSweeper(SnapClient(settings, ledger=ledger))

    summary: dict[str, Any] = {}
    all_runs: dict[str, list[dict[str, Any]]] = {}
    for ph in list(args.phases):
        recs: list[dict[str, Any]] = []
        lock = threading.Lock()
        done = 0
        total = len(rows)

        def one(row: dict[str, Any], ph: str = ph, lock: threading.Lock = lock, recs: list[dict[str, Any]] = recs, total: int = total) -> None:
            nonlocal done
            aid = row["alpha_id"]
            key = f"{aid}:{ph}"
            rec = ck.get(key)
            if rec is None:
                rec = (
                    run_zerogrep_entry(savant, sweeper, row, ph, samples=args.samples, min_votes=args.min_votes, effort=args.effort)
                    if args.arm == "zerogrep"
                    else run_opus55_entry(row, ph)
                )
                if not rec.get("error"):
                    ck.put(key, rec)
            with lock:
                recs.append(rec)
                done += 1
                if done <= 5 or done % 10 == 0 or done == total:
                    if ph == "a":
                        gt = filter_ground_truth(json.loads(row.get("ground_truth_files") or "[]"))
                        sc = score_phase_a(rec["submitted_files"], gt, rec["submitted_nothing"])
                        msg = f"f1={sc['file_f1']} sub={rec['submitted_files'][:2]} gt={gt[:2]}"
                    else:
                        sc = score_phase_b(rec["submitted_files"], rec["submitted_nothing"])
                        msg = f"tn={sc['true_negative']} sub={len(rec['submitted_files'])}"
                    log(f"[{args.arm} {ph.upper()} {done}/{total}] {aid} ({rec.get('mode')}): {msg} t={rec.get('latency_s')}s ${rec.get('cost_usd')} err={rec.get('error')}")

        log(f"VLocBench split={args.split} phase={ph.upper()} arm={args.arm} n={total} workers={args.workers} fp={fp}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            list(ex.map(one, rows))

        recs.sort(key=lambda r: r["alpha_id"])
        all_runs[f"phase_{ph}"] = recs
        summary[f"phase_{ph}"] = summarize(recs, by_id, ph)
        log(f"SUMMARY [{args.arm} phase_{ph}]: {json.dumps(summary[f'phase_{ph}'])}")

    from zerogrep.config import SAVANT_MODEL, SNAP_MODEL
    cfg = {
        "benchmark": "Cisco VLocBench (arXiv:2609.15939)",
        "split": args.split, "phases": args.phases, "arm": args.arm, "n": len(rows),
        "samples": args.samples, "min_votes": args.min_votes, "effort": args.effort,
        "whole_repo_budget_tokens": WHOLE_REPO_BUDGET, "focus_top_k": FOCUS_TOP_K,
        "savant_model": SAVANT_MODEL, "snap_model": SNAP_MODEL, "fingerprint": fp,
        "protocol_note": "Paper baselines used 15-terminal-call read-only loop; ZeroGrep uses whole-repo 4M / Snap focus read-only on exact same zip snapshot and CWE-only prompt (zero CVE/advisory/git history).",
    }
    data = envelope("public_vlocbench", "measured" if args.split == "all" and args.phases == "ab" else "partial", args.split, {"n": len(rows)}, cfg)
    data["summary"] = summary
    data["published_references"] = PUBLISHED_REFS
    data["runs"] = all_runs
    if args.split == "all" and args.arm == "zerogrep" and not args.limit and not args.skip_missing:
        log(f"wrote {write_result('public_vlocbench.json', data)}")
    else:
        out = CACHE_DIR / "scratch" / f"public_vlocbench_{args.arm}_{args.split}_{args.phases}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")


if __name__ == "__main__":
    main()
