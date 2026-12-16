"""Loc-Bench V1, two-model precise mode: stored Snap `locate` top-10 + one Savant 1.4 `narrow` rerank.

`public_locbench.py` scored ZeroGrep's Snap-only `locate` (72.0% strict all_acc@1 / 82.3% any_acc@1 /
89.5% all_acc@5 / 93.0% all_acc@10 across all 560 issues). This script runs the exact frozen
`zerogrep/tools/narrow.py` Savant 1.4 read ON TOP OF THAT STORED RANKING: for each issue it loads the
ten best-ranked candidate `.py` files from bare git objects at `base_commit`, asks Savant 1.4 once
which files must be edited or read as context, and scores the reranked list against the exact same
`edit_functions` (and raw `patch` `.py`) gold sets. Zero extra Snap calls; zero tuning on Loc-Bench.

Policies (frozen beforehand from SWE-bench Lite dev/bigdev and ContextBench dev):
  ranking: `savant_first`  -> Savant `edit` (in Savant's order) -> `context` -> remaining Snap order
  set:     `edit_context`  -> Savant `edit` + `context` (falls back to Snap's `returned` on failure)

Usage:
  python -m benchmarks.public_locbench_precise --limit 10 --workers 4
  python -m benchmarks.public_locbench_precise --workers 6
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics as st
import threading
from collections import Counter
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
from benchmarks.public_locbench import (
    DATASET,
    KS,
    PUBLISHED_LOCBENCH_TABLE7,
    LocBenchGitCorpus,
    load_test,
    score,
    summarize,
    task_text,
)

ARM = "zerogrep_precise"
POLICY_RANKING = "savant_first"
POLICY_SET = "edit_context"


def fingerprint() -> str:
    h = hashlib.sha256((REPO_ROOT / "zerogrep/tools/narrow.py").read_bytes())
    h.update(json.dumps([POLICY_RANKING, POLICY_SET, "locbench-stored-ranking-v1"]).encode())
    return h.hexdigest()[:10]


def load_stored_locate(source: str = "") -> tuple[dict[str, dict[str, Any]], dict[str, Any], str]:
    """Load stored `zerogrep_locate` records from `results/public_locbench.json` without calling Snap."""
    p = Path(source) if source else (RESULTS_DIR / "public_locbench.json")
    data = json.loads(p.read_text(encoding="utf-8"))
    runs = {r["instance_id"]: r for r in data["runs"] if r["arm"] == "zerogrep_locate"}
    return runs, data, p.name


def candidate_texts(corpus: LocBenchGitCorpus, commit: str, paths: list[str]) -> dict[str, str]:
    """Load ONLY the requested candidate files at `commit` via read-only bare-git cat-file."""
    with corpus._lock:
        git_dir = corpus._resolve_dir(commit)
        listing = corpus.listing(git_dir, commit)
        missing = sorted({listing[p] for p in paths if p in listing and (git_dir, listing[p]) not in corpus._text})
        if missing:
            corpus._load(git_dir, missing)
        return {
            p: corpus._text[(git_dir, listing[p])]
            for p in paths
            if p in listing and corpus._text.get((git_dir, listing[p])) is not None
        }


def apply_precise(rec: dict[str, Any], stored: dict[str, Any]) -> tuple[list[str], list[str], bool]:
    """Apply frozen `savant_first` ranking and `edit_context` set selection.

    Returns (ranked_top10, returned_set, fell_back).
    """
    snap_ranked = list(stored["ranked"])
    snap_returned = list(stored["returned"])
    edit = list(rec.get("edit") or [])
    context = list(rec.get("context") or [])
    if rec.get("error") or not (edit or context):
        return snap_ranked[: max(KS)], snap_returned, True

    seen: set[str] = set()
    ranked: list[str] = []
    for group in (edit, context, snap_ranked):
        for p in group:
            if p not in seen:
                seen.add(p)
                ranked.append(p)
    returned = list(dict.fromkeys(edit + context))
    return ranked[: max(KS)], returned, False


def locagent_acc_block(runs: list[dict[str, Any]]) -> dict[str, float]:
    """Exact `gersteinlab/LocAgent/evaluation/eval_metric.py` Acc@k (`hits == min(|G|, k)`)."""
    if not runs:
        return {}
    n = len(runs)
    out: dict[str, float] = {}
    for k in KS:
        hits_n = 0
        for r in runs:
            gold = set(r["gold"])
            top_k = set(r["ranked"][:k])
            if len(gold & top_k) >= min(len(gold), k):
                hits_n += 1
        out[f"locagent_acc@{k}"] = round(hits_n / n, 4)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default="", help="stored Loc-Bench JSON (default: results/public_locbench.json)")
    ap.add_argument("--workers", type=int, default=6, help="Savant reads in flight (Savant allows 10)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)
    require_key()

    from zerogrep.clients.savant import SavantClient
    from zerogrep.config import SAVANT_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

    stored, src_data, src_name = load_stored_locate(args.source)
    items = [i for i in load_test() if i["instance_id"] in stored]
    if args.limit:
        items = items[: args.limit]

    repos = sorted({i["repo"] for i in items})
    corpora = {r: LocBenchGitCorpus(r) for r in repos}
    remaining_by_repo = Counter(i["repo"] for i in items)

    fp = fingerprint()
    ledger_path = CACHE_DIR / "ledgers" / "public_locbench_precise.jsonl"
    ledger = Ledger(ledger_path)
    savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=ledger)
    ck = Checkpoint(f"locbench_precise_{fp}", resume=args.resume)

    recs: dict[str, dict[str, Any]] = {}
    done_n = [0]
    lock = threading.Lock()

    def _release_if_done(repo: str) -> None:
        with lock:
            remaining_by_repo[repo] -= 1
            done_repo = remaining_by_repo[repo] <= 0
        if done_repo:
            corpora[repo].clear()

    def one(item: dict[str, Any]) -> None:
        iid = item["instance_id"]
        rec = ck.get(iid)
        if rec is None:
            base = stored[iid]
            raw_cands = base.get("candidate_scores") or [[p, 0.0] for p in base["ranked"]]
            cands = [(str(p), float(s)) for p, s in raw_cands[:NARROW_MAX_FILES]]
            try:
                texts = candidate_texts(corpora[item["repo"]], item["base_commit"], [p for p, _ in cands])
                rec = narrow(savant, task_text(item), texts, cands, tag=f"locp:{iid[-10:]}").to_dict()
            except Exception as e:
                rec = {
                    "edit": [],
                    "context": [],
                    "why": {},
                    "shown": [],
                    "listed": [],
                    "usage": {},
                    "cost_usd": 0.0,
                    "latency_s": 0.0,
                    "cut_off": 0,
                    "error": f"harness: {type(e).__name__}: {e}"[:300],
                }
            if not rec["error"] or rec["error"].startswith(("narrow read cut off", "the narrow read kept")):
                ck.put(iid, rec)
        with lock:
            recs[iid] = rec
            done_n[0] += 1
            nd = done_n[0]
        _release_if_done(item["repo"])
        if nd <= 10 or nd % 25 == 0 or nd == len(items):
            base = stored[iid]
            ranked, _, fb = apply_precise(rec, base)
            sc = score(ranked, ranked, base["gold"], base.get("gold_patch_py"))
            log(
                f"[{nd}/{len(items)}] {iid} ({base.get('category')}, gold={len(base['gold'])}) "
                f"snap_all@1={base['all_acc@1']}->prec_all@1={sc['all_acc@1']} "
                f"any@1={base['any_acc@1']}->{sc['any_acc@1']} "
                f"t={rec['latency_s']}s ${rec['cost_usd']:.5f} fb={fb} err={rec['error']}"
            )

    log(f"Loc-Bench V1 --precise: {len(items)} tasks from {src_name}, workers={args.workers}, fp={fp}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, items))

    runs: list[dict[str, Any]] = []
    for item in items:
        iid = item["instance_id"]
        base = stored[iid]
        rec = recs[iid]
        ranked, returned, fell_back = apply_precise(rec, base)
        runs.append(
            {
                "instance_id": iid,
                "repo": base["repo"],
                "category": base.get("category"),
                "created_at": base.get("created_at"),
                "gold": base["gold"],
                "gold_patch_py": base.get("gold_patch_py"),
                "files_total": base["files_total"],
                "files_swept": base.get("files_swept", base["files_total"]),
                "gold_indexable": base.get("gold_indexable", 1.0),
                "arm": ARM,
                "ranked": ranked,
                "returned": returned,
                **score(returned, ranked, base["gold"], base.get("gold_patch_py")),
                "latency_s": round(base["latency_s"] + rec["latency_s"], 3),
                "cost_usd": round(base["cost_usd"] + rec["cost_usd"], 6),
                "locate_latency_s": base["latency_s"],
                "narrow_latency_s": rec["latency_s"],
                "locate_cost_usd": base["cost_usd"],
                "narrow_cost_usd": rec["cost_usd"],
                "narrow": {k: rec.get(k) for k in ("edit", "context", "shown", "listed", "usage", "cut_off")},
                "fell_back": fell_back,
                "error": None,
                "narrow_error": rec["error"],
            }
        )

    runs_sorted = sorted(runs, key=lambda r: r["instance_id"])
    summary_arm = summarize(runs_sorted, [ARM])[ARM]
    summary_arm.update(locagent_acc_block(runs_sorted))
    for cat_name, cat_block in summary_arm.get("by_category", {}).items():
        cat_block.update(locagent_acc_block([r for r in runs_sorted if str(r.get("category") or "Unknown") == cat_name]))
    if "single_file_subset" in summary_arm:
        summary_arm["single_file_subset"].update(locagent_acc_block([r for r in runs_sorted if r["gold_n"] == 1]))
    if "multi_file_subset" in summary_arm:
        summary_arm["multi_file_subset"].update(locagent_acc_block([r for r in runs_sorted if r["gold_n"] > 1]))

    narrow_lats = [r["narrow_latency_s"] for r in runs_sorted]
    narrow_costs = [r["narrow_cost_usd"] for r in runs_sorted]
    answered_tokens = [
        int((r["narrow"].get("usage") or {}).get("prompt_tokens") or 0)
        for r in runs_sorted
        if not r["fell_back"] and (r["narrow"].get("usage") or {}).get("prompt_tokens")
    ]
    summary_arm["fell_back"] = sum(1 for r in runs_sorted if r["fell_back"])
    summary_arm["median_narrow_latency_s"] = round(st.median(narrow_lats), 3) if narrow_lats else 0.0
    summary_arm["mean_narrow_cost_usd"] = round(sum(narrow_costs) / len(runs_sorted), 6) if runs_sorted else 0.0
    summary_arm["total_narrow_cost_usd"] = round(sum(narrow_costs), 4)
    summary_arm["mean_narrow_prompt_tokens"] = int(st.mean(answered_tokens)) if answered_tokens else 0

    base_runs = [stored[i["instance_id"]] for i in items]
    base_summary = summarize(base_runs, ["zerogrep_locate"])["zerogrep_locate"]
    base_summary.update(locagent_acc_block(base_runs))

    complete = len(runs_sorted) == len(stored) and not args.limit
    cfg = {
        "dataset": DATASET,
        "split": "test",
        "instances": len(runs_sorted),
        "distinct_repos": len(repos),
        "source_run": src_name,
        "source_locate_fingerprint": src_data.get("config", {}).get("locate_fingerprint"),
        "fingerprint": fp,
        "savant_model": SAVANT_MODEL,
        "reasoning_effort": "low",
        "reads_in_flight": args.workers,
        "candidates_read": NARROW_MAX_FILES,
        "policy_ranking": POLICY_RANKING,
        "policy_set": POLICY_SET,
        "reads_failed_or_cut_off": sum(1 for r in recs.values() if r.get("error")),
        "note": "Snap top-10 ranking taken from stored public_locbench.json; only the Savant 1.4 narrow rerank is new.",
    }
    data = envelope("public_locbench_precise", "measured" if complete else "partial", "test", {"repos": repos}, cfg)
    data.update(
        {
            "summary": {ARM: summary_arm},
            "default_locate": {
                k: base_summary[k]
                for k in (
                    "all_acc@1",
                    "all_acc@3",
                    "all_acc@5",
                    "all_acc@10",
                    "any_acc@1",
                    "any_acc@5",
                    "locagent_acc@1",
                    "locagent_acc@3",
                    "locagent_acc@5",
                    "mrr@10",
                    "f1",
                    "median_latency_s",
                    "mean_cost_usd",
                )
            },
            "published_references": PUBLISHED_LOCBENCH_TABLE7,
            "runs": runs_sorted,
            "ledger": str(ledger_path.relative_to(REPO_ROOT)),
        }
    )

    if not args.limit:
        write_result("public_locbench_precise.json", data)
        log("wrote results/public_locbench_precise.json")
    else:
        out_p = CACHE_DIR / "scratch" / f"public_locbench_precise_limit{args.limit}.json"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {out_p}")

    log(
        f"  snap-only locate: ALL@1={base_summary['all_acc@1']:.4f} ALL@3={base_summary['all_acc@3']:.4f} "
        f"ALL@5={base_summary['all_acc@5']:.4f} ALL@10={base_summary['all_acc@10']:.4f} | "
        f"ANY@1={base_summary['any_acc@1']:.4f} LOCAGENT@3={base_summary['locagent_acc@3']:.4f} "
        f"MRR={base_summary['mrr@10']:.4f} F1={base_summary['f1']:.4f}"
    )
    log(
        f"  zerogrep_precise: ALL@1={summary_arm['all_acc@1']:.4f} ALL@3={summary_arm['all_acc@3']:.4f} "
        f"ALL@5={summary_arm['all_acc@5']:.4f} ALL@10={summary_arm['all_acc@10']:.4f} | "
        f"ANY@1={summary_arm['any_acc@1']:.4f} LOCAGENT@3={summary_arm['locagent_acc@3']:.4f} "
        f"MRR={summary_arm['mrr@10']:.4f} F1={summary_arm['f1']:.4f} | "
        f"narrow_med={summary_arm['median_narrow_latency_s']}s total_med={summary_arm['median_latency_s']}s "
        f"mean=${summary_arm['mean_cost_usd']:.5f} fb={summary_arm['fell_back']}"
    )


if __name__ == "__main__":
    main()
