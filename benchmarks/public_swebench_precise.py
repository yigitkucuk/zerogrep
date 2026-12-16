"""SWE-bench Lite, two-model precise mode: stored Snap `locate` top-10 + one Savant 1.4 `narrow` rerank.

`public_swebench_loc.py` scored ZeroGrep's Snap-only `locate` (85.3% Acc@1 / 96.7% Acc@5 / 97.3% Acc@10
on all 300 issues; 85.8% / 97.5% on the 274 existing-function edits). This script runs the exact same
`zerogrep/tools/narrow.py` Savant 1.4 read ON TOP OF THAT STORED RANKING: for each issue it loads the
ten best-ranked candidate files at `base_commit` and asks Savant 1.4 once which files must be edited,
in priority order. Zero extra Snap calls.

Policies (both read from the same single Savant answer per issue):
  savant_first        Savant's `edit` files in Savant's order -> `context` -> `test` -> remaining Snap order
  snap_top1_if_edit   Same, except if Snap's #1 file is also in Savant's `edit` set, keep Snap's #1 first

  --split dev / bigdev   scores both policies on the dev splits (choose one here)
  --split test           scores ONE policy, named with --policy, once

Usage:
  python -m benchmarks.public_swebench_precise --split dev
  python -m benchmarks.public_swebench_precise --split bigdev
  python -m benchmarks.public_swebench_precise --split test --policy savant_first --workers 8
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
from benchmarks.public_swebench_loc import (
    KS,
    GitCorpus,
    edits_existing_function,
    load_split,
    score,
    summarize,
    task_text,
)

POLICIES = ("savant_first", "snap_top1_if_edit")
ARM = "zerogrep_precise"


def fingerprint() -> str:
    h = hashlib.sha256((REPO_ROOT / "zerogrep/tools/narrow.py").read_bytes())
    h.update(json.dumps([POLICIES, "swebench-stored-ranking-v1"]).encode())
    return h.hexdigest()[:10]


def load_stored_locate(split: str, source: str = "") -> tuple[dict[str, dict[str, Any]], str]:
    """Load stored `zerogrep_locate` records for `split` without touching or re-running Snap."""
    if source:
        p = Path(source)
        data = json.loads(p.read_text())
        return {r["instance_id"]: r for r in data["runs"] if r["arm"] == "zerogrep_locate"}, p.name
    if split == "test":
        p = RESULTS_DIR / "public_swebench_lite.json"
        data = json.loads(p.read_text())
        return {r["instance_id"]: r for r in data["runs"] if r["arm"] == "zerogrep_locate"}, p.name
    # dev / bigdev: read the latest hybrid checkpoint
    cks = sorted((CACHE_DIR / "checkpoints").glob(f"swebench_lite_{split}_hybrid_*.jsonl"))
    if not cks:
        raise SystemExit(f"no stored locate checkpoint found for split={split}")
    p = cks[-1]
    out: dict[str, dict[str, Any]] = {}
    for line in p.read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row["key"].startswith("zerogrep_locate:"):
            rec = row["value"]
            out[rec["instance_id"]] = rec
    return out, p.name


def candidate_texts(corpus: GitCorpus, commit: str, paths: list[str]) -> dict[str, str]:
    with corpus._lock:
        listing = corpus.listing(commit)
        missing = sorted({listing[p] for p in paths if p in listing and listing[p] not in corpus._text})
        if missing:
            raw = corpus._git("cat-file", "--batch", data=("\n".join(missing) + "\n").encode())
            pos = 0
            for sha in missing:
                end = raw.index(b"\n", pos)
                size = int(raw[pos:end].split()[2])
                corpus._text[sha] = raw[end + 1:end + 1 + size].decode("utf-8", "replace")
                pos = end + 1 + size + 1
        return {p: corpus._text[listing[p]] for p in paths if p in listing}


def apply_policy(policy: str, rec: dict[str, Any], stored: dict[str, Any]) -> list[str]:
    ranked = list(stored["ranked"])
    if rec.get("error") or not (rec.get("edit") or rec.get("context") or rec.get("test")):
        return ranked
    edit = list(rec.get("edit") or [])
    if policy == "snap_top1_if_edit" and ranked and ranked[0] in edit:
        top1 = ranked[0]
        edit = [top1] + [p for p in edit if p != top1]
    seen: set[str] = set()
    out: list[str] = []
    for group in (edit, rec.get("context") or [], rec.get("test") or [], ranked):
        for p in group:
            if p not in seen:
                seen.add(p)
                out.append(p)
    return out[: max(KS)]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev", choices=["dev", "bigdev", "test"])
    ap.add_argument("--source", default="")
    ap.add_argument("--policy", default="", choices=["", *POLICIES], help="required for --split test")
    ap.add_argument("--workers", type=int, default=8, help="reads in flight (Savant allows 10)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)
    if args.split == "test" and not args.policy:
        raise SystemExit("--split test needs --policy: choose on dev/bigdev first, then score once")
    require_key()

    from zerogrep.clients.savant import SavantClient
    from zerogrep.config import SAVANT_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

    stored, src_name = load_stored_locate(args.split, args.source)
    items = [i for i in load_split(args.split) if i["instance_id"] in stored]
    if args.limit:
        items = items[: args.limit]
    ledger = Ledger(CACHE_DIR / "ledgers" / "public_swebench_precise.jsonl")
    savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=ledger)
    ck = Checkpoint(f"swebench_precise_{args.split}_{fingerprint()}", resume=args.resume)
    corpora = {repo: GitCorpus(repo) for repo in sorted({i["repo"] for i in items})}
    recs: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()

    def one(item: dict[str, Any]) -> None:
        iid = item["instance_id"]
        rec = ck.get(iid)
        if rec is None:
            base = stored[iid]
            cands = [(p, float(s)) for p, s in base["candidate_scores"][:NARROW_MAX_FILES]]
            try:
                texts = candidate_texts(corpora[item["repo"]], item["base_commit"], [p for p, _ in cands])
                rec = narrow(savant, task_text(item), texts, cands, tag=f"swep:{iid[-10:]}").to_dict()
            except Exception as e:
                rec = {"edit": [], "context": [], "test": [], "why": {}, "shown": [], "listed": [], "usage": {},
                       "cost_usd": 0.0, "latency_s": 0.0, "cut_off": 0, "error": f"harness: {type(e).__name__}: {e}"[:300]}
            if not rec["error"] or rec["error"].startswith(("narrow read cut off", "the narrow read kept")):
                ck.put(iid, rec)
            log(f"{iid}: edit={rec['edit'][:2]} gold={base['gold']} t={rec['latency_s']}s ${rec['cost_usd']} err={rec['error']}")
        with lock:
            recs[iid] = rec

    log(f"{args.split}: {len(items)} instances from {src_name}, fingerprint {fingerprint()}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, items))

    def runs_for(policy: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in items:
            base, rec = stored[item["instance_id"]], recs[item["instance_id"]]
            ranked = apply_policy(policy, rec, base)
            out.append({
                "instance_id": base["instance_id"],
                "repo": base["repo"],
                "gold": base["gold"],
                "gold_is_candidate": base.get("gold_is_candidate", True),
                "files_total": base["files_total"],
                "arm": ARM,
                "ranked": ranked,
                **score(ranked, base["gold"]),
                "latency_s": round(base["latency_s"] + rec["latency_s"], 3),
                "cost_usd": round(base["cost_usd"] + rec["cost_usd"], 6),
                "locate_latency_s": base["latency_s"],
                "narrow_latency_s": rec["latency_s"],
                "narrow": {k: rec.get(k) for k in ("edit", "context", "test", "shown", "listed", "usage", "cut_off")},
                "fell_back": bool(rec["error"]) or not (rec.get("edit") or rec.get("context") or rec.get("test")),
                "error": None,
                "narrow_error": rec["error"],
            })
        return out

    failed = sum(1 for r in recs.values() if r["error"])
    policies = [args.policy] if args.policy else list(POLICIES)
    subset = (
        {i["instance_id"] for i in items if edits_existing_function(i, corpora[i["repo"]])}
        if args.split == "test"
        else None
    )
    policy_summaries: dict[str, Any] = {}
    final_runs: list[dict[str, Any]] = []
    for policy in policies:
        runs = runs_for(policy)
        s = summarize(runs, [ARM])[ARM]
        s["fell_back"] = sum(1 for r in runs if r["fell_back"])
        if subset is not None:
            sub_row = summarize([r for r in runs if r["instance_id"] in subset], [ARM])[ARM]
            s["patch_edits_existing_function"] = {k: v for k, v in sub_row.items() if k != "by_repo"}
        policy_summaries[policy] = s
        log(f"  {policy}: acc@1={s['acc@1']} acc@3={s['acc@3']} acc@5={s['acc@5']} acc@10={s['acc@10']} "
            f"mrr={s['mrr@10']} median={s['median_latency_s']}s mean=${s['mean_cost_usd']} fell_back={s['fell_back']}")
        if subset is not None:
            pf = s["patch_edits_existing_function"]
            log(f"    (274 func edits): acc@1={pf['acc@1']} acc@3={pf['acc@3']} acc@5={pf['acc@5']} mrr={pf['mrr@10']}")
        if args.policy:
            final_runs = sorted(runs, key=lambda r: r["instance_id"])

    base_summary = summarize([stored[i["instance_id"]] for i in items], ["zerogrep_locate"])["zerogrep_locate"]
    log(f"  snap-only locate: acc@1={base_summary['acc@1']} acc@3={base_summary['acc@3']} "
        f"acc@5={base_summary['acc@5']} acc@10={base_summary['acc@10']} mrr={base_summary['mrr@10']}")

    config = {
        "split": args.split,
        "instances": len(items),
        "source_run": src_name,
        "fingerprint": fingerprint(),
        "savant_model": SAVANT_MODEL,
        "reasoning_effort": "low",
        "reads_in_flight": args.workers,
        "candidates_read": NARROW_MAX_FILES,
        "policies": list(POLICIES),
        "policy": args.policy or None,
        "reads_failed_or_cut_off": failed,
        "note": "Snap top-10 ranking taken from stored locate run; only the Savant narrow rerank is new.",
    }
    data = envelope("public_swebench_precise", "measured", args.split, {"repos": sorted(corpora)}, config)
    data["policies"] = policy_summaries
    data["default_locate"] = {k: base_summary[k] for k in ("acc@1", "acc@3", "acc@5", "acc@10", "mrr@10", "median_latency_s")}
    if args.policy:
        data["summary"] = {ARM: policy_summaries[args.policy]}
        data["runs"] = final_runs
    if args.split == "test":
        write_result("public_swebench_precise.json", data)
        log("wrote results/public_swebench_precise.json")
    else:
        out = CACHE_DIR / "scratch" / f"public_swebench_precise_{args.split}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")


if __name__ == "__main__":
    main()
