"""SWE-bench Multilingual, two-model precise mode: stored Snap `locate` top-10 + Savant 1.4 `narrow` rerank.

`public_swebench_multilingual.py` scored ZeroGrep's Snap-only `locate` (85.7% Acc@1 / 97.7% Acc@5 /
98.7% Acc@10, zero Savant calls) across 300 test tasks (41 repos, 9 non-Python languages). This script
runs `zerogrep/tools/narrow.py` on top of that stored Snap ranking (fetching only the top-10 candidate
blobs from the bare git mirrors). Zero extra Snap calls.

Pre-registered policy (matching SWE-bench Lite, Live, and Pro):
  ranking: savant_first (edit -> context -> test -> remaining Snap order)
  set:     edit_context (edit + context; falls back to stored locate returned set if empty/error)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import threading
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
from benchmarks.public_swebench_multilingual import (
    KS,
    MultilingualGitCorpus,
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
    h.update((REPO_ROOT / "zerogrep/index/outline_ts.py").read_bytes())
    h.update(json.dumps([POLICY_RANKING, POLICY_SET, "swebench-multilingual-v1"]).encode())
    return h.hexdigest()[:10]


def candidate_texts(corpus: MultilingualGitCorpus, commit: str, paths: list[str]) -> dict[str, str]:
    with corpus._lock:
        git_dir = corpus._resolve_dir(commit)
        listing = corpus.listing(git_dir, commit)
        want_shas = sorted({listing[p] for p in paths if p in listing and (git_dir, listing[p]) not in corpus._text})
        if want_shas:
            corpus._load(git_dir, want_shas)
        out: dict[str, str] = {}
        for p in paths:
            sha = listing.get(p)
            if sha is not None:
                txt = corpus._text.get((git_dir, sha))
                if txt is not None:
                    out[p] = txt
        return out


def apply_policy(rec: dict[str, Any], stored: dict[str, Any]) -> tuple[list[str], list[str], bool]:
    ranked_base = list(stored["ranked"])
    returned_base = list(stored["returned"])
    if rec.get("error") or not (rec.get("edit") or rec.get("context") or rec.get("test")):
        return returned_base, ranked_base, True
    seen: set[str] = set()
    ranked: list[str] = []
    for group in (rec.get("edit") or [], rec.get("context") or [], rec.get("test") or [], ranked_base):
        for p in group:
            if p not in seen:
                seen.add(p)
                ranked.append(p)
    keep_seen: set[str] = set()
    returned: list[str] = []
    for group in (rec.get("edit") or [], rec.get("context") or []):
        for p in group:
            if p not in keep_seen:
                keep_seen.add(p)
                returned.append(p)
    if not returned:
        return returned_base, ranked[: max(KS)], True
    return returned, ranked[: max(KS)], False


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", default=str(RESULTS_DIR / "public_swebench_multilingual.json"))
    ap.add_argument("--workers", type=int, default=2, help="tasks in flight (each runs NARROW_SAMPLES behind 10-slot sem)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)
    require_key()

    from zerogrep.clients.savant import SavantClient
    from zerogrep.config import SAVANT_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

    src_path = Path(args.source)
    src = json.loads(src_path.read_text())
    stored = {r["instance_id"]: r for r in src["runs"] if r["arm"] == "zerogrep_locate"}
    items = [i for i in load_test() if i["instance_id"] in stored]
    if args.limit:
        items = items[: args.limit]

    fp = fingerprint()
    ledger = Ledger(CACHE_DIR / "ledgers" / "public_swebench_multilingual_precise.jsonl")
    savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=ledger)
    ck = Checkpoint(f"swebench_multilingual_precise_{fp}", resume=args.resume)
    corpora = {repo: MultilingualGitCorpus(repo) for repo in sorted({i["repo"] for i in items})}
    recs: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()
    done = 0
    total = len(items)

    def one(item: dict[str, Any]) -> None:
        nonlocal done
        iid = item["instance_id"]
        rec = ck.get(iid)
        if rec is None:
            base = stored[iid]
            cands = [(p, float(s)) for p, s in (base.get("candidate_scores") or [])[:NARROW_MAX_FILES]]
            if not cands:
                cands = [(p, 0.0) for p in base["ranked"][:NARROW_MAX_FILES]]
            try:
                texts = candidate_texts(corpora[item["repo"]], item["base_commit"], [p for p, _ in cands])
                rec = narrow(savant, task_text(item), texts, cands, tag=f"swem:{iid[-10:]}").to_dict()
            except Exception as e:
                rec = {
                    "edit": [], "context": [], "test": [], "why": {}, "shown": [], "listed": [],
                    "usage": {}, "cost_usd": 0.0, "latency_s": 0.0, "cut_off": 0,
                    "error": f"harness: {type(e).__name__}: {e}"[:300],
                }
            if not rec["error"] or rec["error"].startswith(("narrow read cut off", "the narrow read kept")):
                ck.put(iid, rec)
        with lock:
            recs[iid] = rec
            done += 1
            if done <= 5 or done % 10 == 0 or done == total:
                base = stored[iid]
                log(f"[{done}/{total}] {iid} ({base.get('language')}): edit={rec['edit'][:2]} "
                    f"gold={base['gold'][:2]} t={rec['latency_s']}s ${rec['cost_usd']} err={rec['error']}")

    log(f"multilingual precise: {total} tasks from {src_path.name}, fp={fp}, workers={args.workers}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, items))

    runs: list[dict[str, Any]] = []
    for item in items:
        base = stored[item["instance_id"]]
        rec = recs[item["instance_id"]]
        returned, ranked, fell_back = apply_policy(rec, base)
        runs.append({
            "instance_id": base["instance_id"],
            "repo": base["repo"],
            "language": base.get("language"),
            "gold": base["gold"],
            "gold_created": base.get("gold_created", []),
            "files_total": base["files_total"],
            "gold_indexable": base.get("gold_indexable", 1.0),
            "gold_existing_indexable": base.get("gold_existing_indexable", 1.0),
            "arm": ARM,
            "ranked": ranked,
            "returned": returned,
            **score(returned, ranked, base["gold"]),
            "latency_s": round(base["latency_s"] + rec["latency_s"], 3),
            "cost_usd": round(base["cost_usd"] + rec["cost_usd"], 6),
            "locate_latency_s": base["latency_s"],
            "narrow_latency_s": rec["latency_s"],
            "narrow": {k: rec.get(k) for k in ("edit", "context", "test", "shown", "listed", "usage", "cut_off")},
            "fell_back": fell_back,
            "error": None,
            "narrow_error": rec["error"],
        })

    runs.sort(key=lambda r: r["instance_id"])
    summary = summarize(runs, [ARM])
    s = summary[ARM]
    s["fell_back"] = sum(1 for r in runs if r["fell_back"])
    base_summary = summarize([stored[i["instance_id"]] for i in items], ["zerogrep_locate"])["zerogrep_locate"]
    log(f"FINAL precise: acc@1={s['acc@1']} all_acc@1={s['all_acc@1']} acc@5={s['acc@5']} "
        f"acc@10={s['acc@10']} f1={s['f1']} r={s['recall']} p={s['precision']} "
        f"mrr={s['mrr@10']} fb={s['fell_back']} med={s['median_latency_s']}s mean=${s['mean_cost_usd']}")
    log(f"FINAL snap-only: acc@1={base_summary['acc@1']} all_acc@1={base_summary['all_acc@1']} "
        f"acc@5={base_summary['acc@5']} acc@10={base_summary['acc@10']} f1={base_summary['f1']}")

    cfg = {
        "dataset": "SWE-bench/SWE-bench_Multilingual",
        "split": "test",
        "instances": len(items),
        "source_run": src_path.name,
        "source_locate_fingerprint": src["config"].get("locate_fingerprint"),
        "fingerprint": fp,
        "savant_model": SAVANT_MODEL,
        "reasoning_effort": "low",
        "candidates_read": NARROW_MAX_FILES,
        "policy_ranking": POLICY_RANKING,
        "policy_set": POLICY_SET,
        "reads_failed_or_cut_off": sum(1 for r in recs.values() if r["error"]),
    }
    data = envelope("public_swebench_multilingual_precise", "measured", "test", {"repos": sorted(corpora)}, cfg)
    data["summary"] = summary
    data["default_locate"] = {k: base_summary[k] for k in ("acc@1", "all_acc@1", "acc@5", "acc@10", "f1", "mrr@10", "median_latency_s")}
    data["runs"] = runs
    out = CACHE_DIR / "scratch" / f"public_swebench_multilingual_precise_limit{args.limit}.json" if args.limit else None
    if out:
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")
    else:
        log(f"wrote {write_result('public_swebench_multilingual_precise.json', data)}")


if __name__ == "__main__":
    main()
