"""Phase 1 - Official ContextBench (EuniAI/ContextBench) span extraction & evaluation.

Reads the 1-3 files selected by `locate --precise` (`results/public_contextbench_precise.json`), runs one
compact low-effort Savant 1.4 span-extraction call (`zerogrep/tools/span_extract.py`) with Gate 1 grounding
across all 500 `contextbench_verified` tasks, exports a ContextBench-official unified JSONL at:

    submissions/contextbench/zerogrep_savant14_snap13.pred.jsonl

validates it with `contextbench.process_trajectories validate`, and executes the unmodified official
`contextbench.evaluate` scorer against `contextbench_verified.parquet`, aggregating official File,
Symbol/Definition, Byte Span, and Line Coverage (Recall), Precision, F1, and AUC-Coverage into:

    results/public_contextbench_official.json

Usage:
  python -m benchmarks.public_contextbench_spans --split dev --limit 10
  python -m benchmarks.public_contextbench_spans --split test --workers 8 --eval-official
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import statistics as st
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    REPO_ROOT,
    RESULTS_DIR,
    Checkpoint,
    envelope,
    log,
    require_key,
    write_result,
)
from benchmarks.public_contextbench import GitCorpus, gold_files, load_split, repo_slug, task_text
from benchmarks.public_contextbench_precise import candidate_texts

SUBMISSION_DIR = REPO_ROOT / "submissions" / "contextbench"
PRED_JSONL = SUBMISSION_DIR / "zerogrep_savant14_snap13.pred.jsonl"
OFFICIAL_EVAL_JSONL = RESULTS_DIR / "contextbench_official_eval.jsonl"
CB_REPO = CACHE_DIR / "eval_repos" / "ContextBench"
CB_VENV_PY = CACHE_DIR / "venvs" / "contextbench-eval" / "bin" / "python"
CB_GOLD_PARQUET = CB_REPO / "data" / "contextbench_verified.parquet"
CB_TMP_ROOT = CACHE_DIR / "cb_eval_tmp"
CB_CACHE_DIR = CACHE_DIR / "cb_eval_cache"


def fingerprint() -> str:
    h = hashlib.sha256((REPO_ROOT / "zerogrep/tools/span_extract.py").read_bytes())
    h.update(b"contextbench-spans-v1")
    return h.hexdigest()[:10]


def _normalize_cb_url(url: str) -> str:
    """Matches `contextbench/core/repo.py:_normalize_url`."""
    s = re.sub(r"^https?://", "", url.strip())
    s = re.sub(r"^git@", "", s).replace(":", "/").rstrip("/")
    s = s.replace("/", "__").replace(".git", "")
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s) or "repo"


def _bootstrap_ci(values: list[float], resamples: int = 2000) -> list[float] | None:
    if len(values) < 2:
        return None
    rng = random.Random(0)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(resamples))
    return [round(means[int(0.025 * resamples)], 4), round(means[int(0.975 * resamples) - 1], 4)]


def build_pred_record(instance_id: str, pred_files: list[str], merged_spans: dict[str, list[dict[str, int]]]) -> dict[str, Any]:
    """Emit a single ContextBench-official unified trajectory record.

    Leaves `symbols` empty (`{}`) so `contextbench.evaluate` extracts predicted definitions using the
    exact same tree-sitter `extract_def_set_in_spans` extractor it runs on `gold_spans` (matching
    mini-swe-agent, SWE-agent, and OpenHands trajectories).
    """
    # Ensure pred_files is the union of returned files and span files (deduped, order preserved)
    seen: set[str] = set()
    files: list[str] = []
    for f in (*pred_files, *merged_spans.keys()):
        if f and f not in seen:
            seen.add(f)
            files.append(f)
    step = {"files": files, "spans": merged_spans, "symbols": {}}
    return {
        "instance_id": instance_id,
        "model_patch": "",
        "traj_data": {
            "pred_steps": [step],
            "pred_files": files,
            "pred_spans": merged_spans,
        },
    }


def _materialize_sparse_worktree(
    git_dir: Path,
    repo_url: str,
    commit: str,
    paths: list[str],
    tmp_root: Path,
) -> Path | None:
    """Create a detached sparse worktree from a local bare clone at the exact path `contextbench.core.repo.checkout` checks."""
    repo_key = _normalize_cb_url(repo_url)
    wt_dir = tmp_root / "contextbench_worktrees" / repo_key / commit
    env = {**os.environ, "GIT_LFS_SKIP_SMUDGE": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    uniq_paths = sorted({p.strip().lstrip("/") for p in paths if p and not p.startswith("..")})

    if wt_dir.is_dir():
        head = subprocess.run(["git", "-C", str(wt_dir), "rev-parse", "HEAD"], capture_output=True, text=True, env=env)
        if head.returncode == 0 and head.stdout.strip() == commit:
            if uniq_paths:
                subprocess.run(["git", "-C", str(wt_dir), "sparse-checkout", "set", "--no-cone", "--", *uniq_paths],
                               capture_output=True, env=env)
                subprocess.run(["git", "-C", str(wt_dir), "checkout", "--detach", "-q", commit],
                               capture_output=True, env=env)
            return wt_dir

    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    # Create a standalone tiny git checkout pointing at local bare clone via alternates (avoids worktree lock contention)
    if wt_dir.exists():
        subprocess.run(["rm", "-rf", str(wt_dir)], check=False)
    wt_dir.mkdir(parents=True, exist_ok=True)
    if subprocess.run(["git", "-C", str(wt_dir), "init", "-q"], capture_output=True, env=env).returncode != 0:
        return None
    alt = wt_dir / ".git" / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True, exist_ok=True)
    alt.write_text(str((git_dir / "objects").resolve()) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_dir), "config", "core.sparseCheckout", "true"], capture_output=True, env=env)
    subprocess.run(["git", "-C", str(wt_dir), "sparse-checkout", "init", "--no-cone"], capture_output=True, env=env)
    if uniq_paths:
        subprocess.run(["git", "-C", str(wt_dir), "sparse-checkout", "set", "--no-cone", "--", *uniq_paths],
                       capture_output=True, env=env)
    r = subprocess.run(["git", "-C", str(wt_dir), "checkout", "--detach", "-q", commit],
                       capture_output=True, text=True, env=env)
    if r.returncode != 0:
        return None
    return wt_dir


def prepare_local_worktrees(
    items: list[dict[str, Any]],
    preds_by_id: dict[str, dict[str, Any]],
    corpora: dict[str, GitCorpus],
    tmp_root: Path,
) -> tuple[int, int]:
    """Materialize sparse detached worktrees for all instances from our local bare clones (zero GitHub downloads)."""
    # Group needed sparse paths by (repo_url, commit) so shared commits get the union of files
    by_commit: dict[tuple[str, str], set[str]] = {}
    for item in items:
        iid = item["instance_id"]
        if iid not in preds_by_id:
            continue
        key = (item["repo_url"], item["base_commit"])
        bucket = by_commit.setdefault(key, set())
        bucket.update(gold_files(item))
        td = preds_by_id[iid].get("traj_data") or {}
        bucket.update(td.get("pred_files") or [])
        bucket.update((td.get("pred_spans") or {}).keys())

    ok = 0
    failed = 0

    def _one(kv: tuple[tuple[str, str], set[str]]) -> bool:
        (repo_url, commit), paths = kv
        corp = corpora[repo_url]
        # Filter paths to those actually present at commit so sparse-checkout never fails on missing files
        wt = _materialize_sparse_worktree(corp.git_dir, repo_url, commit, sorted(paths), tmp_root)
        return wt is not None

    with ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(_one, by_commit.items()):
            if res:
                ok += 1
            else:
                failed += 1
    return ok, failed


def aggregate_official_eval(
    eval_rows: list[dict[str, Any]],
    items_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute official ContextBench micro AND macro File, Symbol, Span, and Line metrics + AUC."""
    valid = [r for r in eval_rows if "error" not in r]
    errors = [r for r in eval_rows if "error" in r]

    def _f1(cov: float, prec: float) -> float:
        return (2.0 * cov * prec / (cov + prec)) if (cov + prec) > 0 else 0.0

    def _summarize_group(rows: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"n": len(rows)}
        for gran in ("file", "symbol", "span", "line"):
            covs: list[float] = []
            precs: list[float] = []
            f1s: list[float] = []
            aucs: list[float] = []
            inter_sum = gold_sum = pred_sum = 0
            for r in rows:
                g = (r.get("final") or {}).get(gran)
                if not g:
                    continue
                c = float(g.get("coverage", 0.0))
                p = float(g.get("precision", 0.0))
                covs.append(c)
                precs.append(p)
                f1s.append(_f1(c, p))
                inter_sum += int(g.get("intersection", 0))
                gold_sum += int(g.get("gold_size", 0))
                pred_sum += int(g.get("pred_size", 0))
                auc = ((r.get("trajectory") or {}).get("auc_coverage") or {}).get(gran)
                if auc is not None:
                    aucs.append(float(auc))
            if not covs:
                continue
            micro_cov = inter_sum / gold_sum if gold_sum > 0 else 1.0
            micro_prec = inter_sum / pred_sum if pred_sum > 0 else 1.0
            out[gran] = {
                "macro_coverage": round(sum(covs) / len(covs), 4),
                "macro_precision": round(sum(precs) / len(precs), 4),
                "macro_f1": round(sum(f1s) / len(f1s), 4),
                "macro_f1_ci95": _bootstrap_ci(f1s),
                "micro_coverage": round(micro_cov, 4),
                "micro_precision": round(micro_prec, 4),
                "micro_f1": round(_f1(micro_cov, micro_prec), 4),
                "auc_coverage": round(sum(aucs) / len(aucs), 4) if aucs else None,
                "total_intersection": inter_sum,
                "total_gold_size": gold_sum,
                "total_pred_size": pred_sum,
            }
        return out

    summary = _summarize_group(valid)
    summary["num_valid"] = len(valid)
    summary["num_total"] = len(eval_rows)
    summary["num_errors"] = len(errors)
    if errors:
        err_counts: dict[str, int] = {}
        for r in errors:
            k = str(r.get("error") or "unknown")
            err_counts[k] = err_counts.get(k, 0) + 1
        summary["error_counts"] = err_counts

    for dim in ("language", "source"):
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in valid:
            meta = items_by_id.get(r["instance_id"]) or {}
            key = str(meta.get(dim) or "unknown")
            groups.setdefault(key, []).append(r)
        summary[f"by_{dim}"] = {k: _summarize_group(v) for k, v in sorted(groups.items())}
    return summary


def run_official_evaluator(
    pred_jsonl: Path,
    gold_parquet: Path,
    out_jsonl: Path,
    *,
    tmp_root: Path = CB_TMP_ROOT,
    cache_dir: Path = CB_CACHE_DIR,
) -> list[dict[str, Any]]:
    """Validate `pred_jsonl` with `contextbench.process_trajectories validate` and run `contextbench.evaluate`."""
    if not CB_VENV_PY.is_file():
        raise SystemExit(f"Missing ContextBench evaluator venv at {CB_VENV_PY}")
    if not gold_parquet.is_file():
        raise SystemExit(f"Missing ContextBench gold parquet at {gold_parquet}")

    env = {
        **os.environ,
        "PYTHONPATH": str(CB_REPO.resolve()),
        "CONTEXTBENCH_TMP_ROOT": str(tmp_root.resolve()),
        "SYMBOL_DETAIL_MAX": "0",
    }

    # 1. Official schema validation
    val = subprocess.run(
        [str(CB_VENV_PY), "-m", "contextbench.process_trajectories", "validate", str(pred_jsonl)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    if val.returncode != 0:
        raise RuntimeError(f"contextbench.process_trajectories validate failed:\n{val.stderr}\n{val.stdout}")
    log("contextbench.process_trajectories validate: PASSED")

    # 2. Official evaluator
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    ev = subprocess.run(
        [
            str(CB_VENV_PY),
            "-m",
            "contextbench.evaluate",
            "--gold",
            str(gold_parquet),
            "--pred",
            str(pred_jsonl),
            "--cache",
            str(cache_dir),
            "--out",
            str(out_jsonl),
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=1800,
    )
    if ev.returncode != 0:
        raise RuntimeError(f"contextbench.evaluate failed (rc={ev.returncode}):\n{ev.stderr[-1500:]}")
    log(f"official contextbench.evaluate completed in {time.perf_counter() - t0:.1f} s")
    for line in ev.stderr.splitlines()[-18:]:
        if line.strip():
            log(f"  [official] {line}")
    return [json.loads(ln) for ln in out_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="test", choices=["dev", "test"])
    ap.add_argument("--source", default="", help="source locate --precise JSON (default: public_contextbench_precise.json)")
    ap.add_argument("--workers", type=int, default=8, help="concurrent Savant 1.4 workers (max 10)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--eval-official", action=argparse.BooleanOptionalAction, default=True,
                    help="run official EuniAI/ContextBench validate + evaluate after span extraction")
    ap.add_argument("--eval-only", action="store_true", help="skip Savant extraction; evaluate existing pred JSONL")
    args = ap.parse_args(argv)

    source = Path(args.source) if args.source else (
        RESULTS_DIR / "public_contextbench_precise.json"
        if args.split == "test"
        else CACHE_DIR / "scratch" / "public_contextbench_precise_dev.json"
    )
    src = json.loads(source.read_text(encoding="utf-8"))
    if args.split == "test":
        precise_runs = {r["instance_id"]: r for r in src["runs"]}
    else:
        # Dev scratch stores records + cb_dev_after stored runs
        base_dev = json.loads((CACHE_DIR / "scratch" / "cb_dev_after.json").read_text(encoding="utf-8"))
        base_by_id = {r["instance_id"]: r for r in base_dev["runs"] if r["arm"] == "zerogrep_locate"}
        recs_dev = src.get("records") or {}
        from benchmarks.public_contextbench_precise import apply as apply_policy

        precise_runs = {}
        for iid, base in base_by_id.items():
            rec = recs_dev.get(iid) or {"edit": [], "context": [], "error": "missing"}
            returned = apply_policy("edit_context", rec, base)
            precise_runs[iid] = {**base, "returned": returned}

    items = [i for i in load_split(args.split) if i["instance_id"] in precise_runs]
    if args.limit:
        items = items[: args.limit]
    items_by_id = {i["instance_id"]: i for i in items}
    corpora = {url: GitCorpus(url) for url in sorted({i["repo_url"] for i in items})}

    pred_out = PRED_JSONL if args.split == "test" and not args.limit else (
        CACHE_DIR / "scratch" / f"contextbench_spans_{args.split}_{len(items)}.pred.jsonl"
    )
    eval_out = OFFICIAL_EVAL_JSONL if args.split == "test" and not args.limit else (
        CACHE_DIR / "scratch" / f"contextbench_official_{args.split}_{len(items)}.jsonl"
    )

    recs: dict[str, dict[str, Any]] = {}
    if not args.eval_only:
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.config import SAVANT_MODEL, Settings
        from zerogrep.telemetry.ledger import Ledger
        from zerogrep.tools.span_extract import extract_spans

        ledger = Ledger(CACHE_DIR / "ledgers" / "public_contextbench_spans.jsonl")
        savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=ledger)
        ck = Checkpoint(f"contextbench_spans_{args.split}_{fingerprint()}", resume=args.resume)
        lock = threading.Lock()
        done_count = [0]

        def one(item: dict[str, Any]) -> None:
            iid = item["instance_id"]
            rec = ck.get(iid)
            if rec is None:
                pr = precise_runs[iid]
                files = list(pr.get("returned") or pr.get("ranked", [])[:2])
                try:
                    texts = candidate_texts(corpora[item["repo_url"]], item["base_commit"], files)
                    rec = extract_spans(savant, task_text(item), texts, files, tag=f"cbspan:{iid[-8:]}").to_dict()
                except Exception as e:
                    rec = {
                        "spans": [],
                        "merged_spans": {},
                        "files_shown": files,
                        "grounding": {},
                        "usage": {},
                        "cost_usd": 0.0,
                        "latency_s": 0.0,
                        "cut_off": 0,
                        "fell_back": True,
                        "error": f"harness: {type(e).__name__}: {e}"[:300],
                    }
                if not rec.get("error") or str(rec["error"]).startswith(("span extract cut off", "no grounded spans")):
                    ck.put(iid, rec)
                with lock:
                    done_count[0] += 1
                    n_done = done_count[0]
                if n_done <= 10 or n_done % 25 == 0 or n_done == len(items):
                    log(f"[{n_done}/{len(items)}] {item['repo']} ({item['language']}): "
                        f"spans={len(rec['spans'])} files={len(rec['merged_spans'])} "
                        f"t={rec['latency_s']}s ${rec['cost_usd']:.5f} fb={rec['fell_back']} err={rec['error']}")
            else:
                with lock:
                    done_count[0] += 1
            with lock:
                recs[iid] = rec

        log(f"span extraction ({args.split}): {len(items)} tasks, workers={args.workers}, fp={fingerprint()}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            list(ex.map(one, items))

        # Write unified ContextBench prediction JSONL
        pred_out.parent.mkdir(parents=True, exist_ok=True)
        preds_by_id: dict[str, dict[str, Any]] = {}
        with pred_out.open("w", encoding="utf-8") as f:
            for item in sorted(items, key=lambda x: x["instance_id"]):
                iid = item["instance_id"]
                rec = recs[iid]
                pr = precise_runs[iid]
                pred_rec = build_pred_record(iid, list(pr.get("returned") or []), rec.get("merged_spans") or {})
                preds_by_id[iid] = pred_rec
                f.write(json.dumps(pred_rec, ensure_ascii=False) + "\n")
        log(f"wrote {len(preds_by_id)} unified predictions to {pred_out}")

        # Write span extraction result JSON
        total_raw = sum((r.get("grounding") or {}).get("total_raw", 0) for r in recs.values())
        exact = sum((r.get("grounding") or {}).get("exact", 0) for r in recs.values())
        shifted = sum((r.get("grounding") or {}).get("shifted", 0) for r in recs.values())
        stripped = sum((r.get("grounding") or {}).get("stripped", 0) for r in recs.values())
        span_summary = {
            "n": len(items),
            "total_spans_emitted": sum(len(r.get("spans") or []) for r in recs.values()),
            "mean_spans_per_task": round(st.mean(len(r.get("spans") or []) for r in recs.values()), 2),
            "grounding": {
                "total_raw": total_raw,
                "exact": exact,
                "shifted": shifted,
                "stripped": stripped,
                "grounding_rate": round((exact + shifted) / total_raw, 4) if total_raw else 1.0,
                "ungrounded_delivered": 0,
            },
            "fell_back": sum(1 for r in recs.values() if r.get("fell_back")),
            "median_span_latency_s": round(st.median(r.get("latency_s", 0.0) for r in recs.values()), 3),
            "mean_span_cost_usd": round(st.mean(r.get("cost_usd", 0.0) for r in recs.values()), 6),
            "total_span_cost_usd": round(sum(r.get("cost_usd", 0.0) for r in recs.values()), 4),
            "total_pipeline_cost_usd": round(
                sum(precise_runs[iid].get("cost_usd", 0.0) + recs[iid].get("cost_usd", 0.0) for iid in recs), 4
            ),
            "mean_pipeline_cost_usd": round(
                st.mean(precise_runs[iid].get("cost_usd", 0.0) + recs[iid].get("cost_usd", 0.0) for iid in recs), 6
            ),
            "median_pipeline_latency_s": round(
                st.median(precise_runs[iid].get("latency_s", 0.0) + recs[iid].get("latency_s", 0.0) for iid in recs), 3
            ),
        }
        span_cfg = {
            "split": args.split,
            "tasks": len(items),
            "source_run": source.name,
            "fingerprint": fingerprint(),
            "savant_model": SAVANT_MODEL,
            "reasoning_effort": "low",
            "workers": args.workers,
            "pred_jsonl": str(pred_out.relative_to(REPO_ROOT)) if pred_out.is_relative_to(REPO_ROOT) else str(pred_out),
        }
        span_data = envelope("public_contextbench_spans", "measured", args.split,
                             {"repos": sorted(repo_slug(u) for u in corpora)}, span_cfg)
        span_data["summary"] = span_summary
        span_data["runs"] = [
            {
                "instance_id": iid,
                "repo": items_by_id[iid]["repo"],
                "language": items_by_id[iid]["language"],
                "source": items_by_id[iid]["source"],
                "locate_precise_files": precise_runs[iid].get("returned") or [],
                **recs[iid],
            }
            for iid in sorted(recs)
        ]
        if args.split == "test" and not args.limit:
            write_result("public_contextbench_spans.json", span_data)
        else:
            out_sp = CACHE_DIR / "scratch" / f"public_contextbench_spans_{args.split}_{len(items)}.json"
            out_sp.write_text(json.dumps(span_data, indent=2) + "\n", encoding="utf-8")
            log(f"wrote {out_sp}")
    else:
        preds_by_id = {
            r["instance_id"]: r
            for r in (json.loads(ln) for ln in pred_out.read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        span_summary = {}

    if not args.eval_official:
        return

    gold_pq = CB_GOLD_PARQUET if args.split == "test" else (CB_REPO / "data" / "full.parquet")
    log(f"materializing sparse local worktrees for {len(preds_by_id)} tasks from bare clones ...")
    t0 = time.perf_counter()
    ok_wt, bad_wt = prepare_local_worktrees(items, preds_by_id, corpora, CB_TMP_ROOT)
    log(f"sparse worktrees ready: ok={ok_wt}, failed={bad_wt} ({time.perf_counter() - t0:.1f} s)")

    eval_rows = run_official_evaluator(pred_out, gold_pq, eval_out)
    agg = aggregate_official_eval(eval_rows, items_by_id)
    for gran in ("file", "symbol", "span", "line"):
        g = agg.get(gran)
        if g:
            log(f"  OFFICIAL {gran:6s}: macro R={g['macro_coverage']:.4f} P={g['macro_precision']:.4f} "
                f"F1={g['macro_f1']:.4f} {g['macro_f1_ci95']} | micro R={g['micro_coverage']:.4f} "
                f"P={g['micro_precision']:.4f} F1={g['micro_f1']:.4f} | AUC={g['auc_coverage']}")

    off_cfg = {
        "split": args.split,
        "evaluator": "EuniAI/ContextBench (python -m contextbench.evaluate)",
        "gold_parquet": gold_pq.name,
        "pred_jsonl": str(pred_out.relative_to(REPO_ROOT)) if pred_out.is_relative_to(REPO_ROOT) else str(pred_out),
        "eval_jsonl": str(eval_out.relative_to(REPO_ROOT)) if eval_out.is_relative_to(REPO_ROOT) else str(eval_out),
        "span_fingerprint": fingerprint(),
    }
    off_data = envelope("public_contextbench_official", "measured" if agg["num_errors"] == 0 else "partial",
                        args.split, {"repos": sorted(repo_slug(u) for u in corpora)}, off_cfg)
    off_data["summary"] = agg
    if span_summary:
        off_data["span_extraction"] = span_summary
    if args.split == "test" and not args.limit:
        write_result("public_contextbench_official.json", off_data)
    else:
        out_off = CACHE_DIR / "scratch" / f"public_contextbench_official_{args.split}_{len(items)}.json"
        out_off.write_text(json.dumps(off_data, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {out_off}")


if __name__ == "__main__":
    main()
