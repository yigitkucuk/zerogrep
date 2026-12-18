"""ContextBench, precise mode: the stored `locate` ranking plus one Savant read of its top candidates.

`public_contextbench.py` scored ZeroGrep's default answer, which favours recall. This script adds the precise
stage (`zerogrep/tools/narrow.py`) ON TOP OF THE RANKING THAT RUN STORED: for each task it loads the ten
best-ranked candidates' text at the task's base commit, asks Savant once which of them a correct change edits or
needs as context, and scores the reduced answer against the same gold files. Snap is not called again.

Policies (all read from the same single Savant answer per task):
  edit            the files the read marks "edit"
  edit_context    "edit" and "context"
  edit_top1       "edit", plus the ranking's first file
  edit_context_top1
When the read fails or keeps nothing, every policy returns the default answer the run stored.

  --split dev   scores all four policies (choose one here)
  --split test  scores ONE policy, named with --policy, once

Seconds and dollars are the stored `locate` call plus the new read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics as st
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
from benchmarks.public_contextbench import GitCorpus, load_split, repo_slug, score, summarize, task_text

POLICIES = ("edit", "edit_context", "edit_top1", "edit_context_top1")
ARM = "zerogrep_precise"


def fingerprint() -> str:
    h = hashlib.sha256((REPO_ROOT / "zerogrep/tools/narrow.py").read_bytes())
    h.update(json.dumps([POLICIES, "stored-ranking-v2"]).encode())
    return h.hexdigest()[:10]


def candidate_texts(corpus: GitCorpus, commit: str, paths: list[str]) -> dict[str, str]:
    """The same text the product would index for these paths at `commit`."""
    with corpus._lock:
        listing = corpus.listing(commit)
        shas = sorted({listing[p] for p in paths if p in listing and listing[p] not in corpus._text})
        if shas:
            corpus._load(shas)
        return {p: corpus._text[listing[p]] for p in paths if p in listing and corpus._text[listing[p]] is not None}


def apply(policy: str, rec: dict[str, Any], stored: dict[str, Any]) -> list[str]:
    """The answer a policy returns, preserving Savant's edit/context/test priority order."""
    test_files = rec.get("test") or []
    if rec.get("error") or not (rec["edit"] or rec["context"] or test_files):
        return list(stored["returned"])
    keep = set(rec["edit"])
    if "context" in policy:
        keep |= set(rec["context"])
    if "test" in policy:
        keep |= set(test_files)
    if policy.endswith("top1") and stored["ranked"]:
        keep.add(stored["ranked"][0])
    if not keep:  # the read kept only context/test files and the policy drops them
        return list(stored["returned"])
    ordered = list(dict.fromkeys([*stored["ranked"], *rec["edit"], *(rec["context"] or []), *test_files]))
    return [p for p in ordered if p in keep]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev", choices=["dev", "test"])
    ap.add_argument("--source", default="", help="the stored locate run (default: the published test file, or "
                                                 ".bench_cache/scratch/cb_dev_after.json for dev)")
    ap.add_argument("--policy", default="", choices=["", *POLICIES], help="required for --split test")
    ap.add_argument("--workers", type=int, default=8, help="reads in flight (Savant allows 10)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tag", default="")
    args = ap.parse_args(argv)
    if args.split == "test" and not args.policy:
        raise SystemExit("--split test needs --policy: the policy is chosen on dev, then scored once")
    require_key()
    from zerogrep.clients.savant import SavantClient
    from zerogrep.config import SAVANT_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

    source = Path(args.source) if args.source else (RESULTS_DIR / "public_contextbench.json" if args.split == "test"
                                                    else CACHE_DIR / "scratch" / "cb_dev_after.json")
    src = json.loads(source.read_text())
    stored = {r["instance_id"]: r for r in src["runs"] if r["arm"] == "zerogrep_locate"}
    items = [i for i in load_split(args.split) if i["instance_id"] in stored]
    if args.limit:
        items = items[: args.limit]
    ledger = Ledger(CACHE_DIR / "ledgers" / "public_contextbench_precise.jsonl")
    savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=ledger)
    ck = Checkpoint(f"contextbench_precise_{args.split}_{fingerprint()}", resume=args.resume)
    corpora = {url: GitCorpus(url) for url in sorted({i["repo_url"] for i in items})}
    recs: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()

    def one(item: dict[str, Any]) -> None:
        iid = item["instance_id"]
        rec = ck.get(iid)
        if rec is None:
            base = stored[iid]
            cands = [(p, float(s)) for p, s in base["candidate_scores"][: NARROW_MAX_FILES * 2]]
            try:
                texts = candidate_texts(corpora[item["repo_url"]], item["base_commit"], [p for p, _ in cands])
                rec = narrow(savant, task_text(item), texts, cands, tag=f"cbp:{iid[-8:]}").to_dict()
            except Exception as e:  # recorded; the stored answer stands for this task
                rec = {"edit": [], "context": [], "test": [], "why": {}, "shown": [], "listed": [], "usage": {},
                       "cost_usd": 0.0, "latency_s": 0.0, "cut_off": 0, "error": f"harness: {type(e).__name__}: {e}"[:300]}
            if not rec["error"] or rec["error"].startswith(("narrow read cut off", "the narrow read kept")):
                ck.put(iid, rec)  # an API failure is retried on --resume; a cut-off or empty answer is a result
            log(f"{item['repo']} {item['language']}: edit={len(rec['edit'])} context={len(rec['context'])} "
                f"test={len(rec.get('test') or [])} shown={len(rec['shown'])} t={rec['latency_s']}s "
                f"${rec['cost_usd']} err={rec['error']}")
        with lock:
            recs[iid] = rec

    log(f"{args.split}: {len(items)} tasks from {source.name}, fingerprint {fingerprint()}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, items))

    def runs_for(policy: str) -> list[dict[str, Any]]:
        out = []
        for item in items:
            base, rec = stored[item["instance_id"]], recs[item["instance_id"]]
            returned = apply(policy, rec, base)
            keep = {k: base[k] for k in ("instance_id", "repo", "language", "source", "gold", "files_total",
                                         "gold_indexable", "ranked", "files_swept", "gold_swept") if k in base}
            out.append({**keep, "arm": ARM, "returned": returned, **score(returned, base["ranked"], base["gold"]),
                        "latency_s": round(base["latency_s"] + rec["latency_s"], 3),
                        "cost_usd": round(base["cost_usd"] + rec["cost_usd"], 6),
                        "locate_latency_s": base["latency_s"], "narrow_latency_s": rec["latency_s"],
                        "narrow": {k: rec.get(k) for k in ("edit", "context", "test", "shown", "listed", "usage", "cut_off")},
                        "fell_back": bool(rec["error"]) or not (rec["edit"] or rec["context"] or rec.get("test")),
                        "error": None, "narrow_error": rec["error"]})
        return out

    failed = sum(1 for r in recs.values() if r["error"])
    config = {"split": args.split, "tasks": len(items), "source_run": source.name,
              "source_fingerprint": src["config"].get("harness_fingerprint"), "fingerprint": fingerprint(),
              "savant_model": SAVANT_MODEL, "reasoning_effort": "low", "reads_in_flight": args.workers,
              "candidates_read": NARROW_MAX_FILES, "policies": list(POLICIES), "policy": args.policy or None,
              "reads_failed_or_cut_off": failed, "level": "file",
              "note": "Snap ranking taken from the stored locate run; only the Savant read is new"}
    data = envelope("public_contextbench_precise", "measured", args.split,
                    {"repos": sorted(repo_slug(u) for u in corpora)}, config)
    policies = [args.policy] if args.policy else list(POLICIES)
    data["policies"] = {}
    for policy in policies:
        runs = runs_for(policy)
        s = summarize(runs, [ARM])[ARM]
        wide = [r for r in runs if r["gold_n"] >= 4]
        s["recall_gold_ge4"] = round(st.mean(r["recall"] for r in wide), 4) if wide else None
        s["fell_back"] = sum(1 for r in runs if r["fell_back"])
        data["policies"][policy] = s
        log(f"  {policy}: R={s['recall']} P={s['precision']} F1={s['f1']} returned={s['mean_returned_files']} "
            f"median={s['median_latency_s']}s mean=${s['mean_cost_usd']} fell_back={s['fell_back']} "
            f"recall(gold>=4)={s['recall_gold_ge4']}")
        if args.policy:
            data["summary"] = {ARM: s}
            data["runs"] = sorted(runs, key=lambda r: r["instance_id"])
    base_runs = [stored[i["instance_id"]] for i in items]
    b = summarize(base_runs, ["zerogrep_locate"])["zerogrep_locate"]
    data["default"] = {k: b[k] for k in ("recall", "precision", "f1", "mean_returned_files", "median_latency_s")}
    log(f"  default (stored): R={b['recall']} P={b['precision']} F1={b['f1']} returned={b['mean_returned_files']}")
    if args.split == "test":
        write_result("public_contextbench_precise.json", data)
    else:
        data["records"] = recs
        out = CACHE_DIR / "scratch" / "public_contextbench_precise_dev.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")


if __name__ == "__main__":
    main()
