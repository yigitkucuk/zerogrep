"""Public benchmark - SWE-bench Pro (Scale AI) file localization.

`ScaleAI/SWE-bench_Pro` V2: long-horizon tasks cut from real pull requests in 11 repositories written in Go,
Python, JavaScript and TypeScript. `--config hard` (default) is the 51-task HARD subset, the tasks at least two
of five model families failed; `--config default` is all 642 tasks.

Corpus    Each repository at `base_commit`, read from bare git objects: no checkout, no execution, no Docker,
          no `test_patch`, no later commit. Candidates are every indexable non-test file under ZeroGrep's own
          path and content rules, behind the large-repository gate (`narrow_view`) above 1,500 files.
Inputs    statement  the `problem_statement` alone - what an issue-localization benchmark normally gives.
          full       `problem_statement` + `requirements` + `interface`, i.e. everything SWE-bench Pro shows
                     its agents. The requirements often name the files outright, so this is the easier input.
Arms      bm25             local BM25 over file bodies (top 5 returned, top 10 ranked)
          zerogrep_locate  ZeroGrep `locate`, fast mode: SubQ Snap 1.3 only, no Savant call
          zerogrep_precise the stored Snap top 10 re-read by one low-effort SubQ Savant 1.4 call
                           (`zerogrep/tools/narrow.py`); run with `--precise`
Gold      every file the reference `patch` touches. Files the patch creates do not exist at `base_commit` and
          cannot be found; `recall_existing` scores against the files that do exist.
Metrics   Acc@1/3/5/10 and MRR@10 (first gold file), All-found Acc@k (every gold file inside the top k), and
          the returned set's Recall / Precision / F1 (macro over issues).

    python -m benchmarks.public_swebench_pro_loc                 # bm25 + zerogrep_locate (Snap only)
    python -m benchmarks.public_swebench_pro_loc --precise       # + zerogrep_precise (needs the Savant pool)
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import random
import re
import statistics as st
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from benchmarks.common import CACHE_DIR, REPO_ROOT, Checkpoint, envelope, log, require_key, write_result
from benchmarks.public_repo_io import BareCorpus, ensure_commits, hf_rows

DATASET = "ScaleAI/SWE-bench_Pro"
DATA_DIR = CACHE_DIR / "swebench_pro"
CONFIGS = ("hard", "default")
INPUTS = ("statement", "full")
ARMS = ("bm25", "zerogrep_locate", "zerogrep_precise")
KS = (1, 3, 5, 10)
RETURN_K = 5
ISSUE_MAX_CHARS = 12_000
FULL_MAX_CHARS = 20_000
SHUFFLE_SEED = 0
TASK_TEMPLATE = (
    "Resolve the GitHub issue below in the `{repo}` repository by editing its library/project source files "
    "(not its tests).\n\n<issue>\n{issue}\n</issue>"
)
FULL_TEMPLATE = TASK_TEMPLATE + "\n\n<requirements>\n{requirements}\n</requirements>\n\n<interface>\n{interface}\n</interface>"


def load_tasks(config: str) -> list[dict[str, Any]]:
    items = sorted(hf_rows(DATASET, config, "test", DATA_DIR / f"{config}.json"), key=lambda i: i["instance_id"])
    random.Random(SHUFFLE_SEED).shuffle(items)  # one fixed order, so a --limit run is a fair sample
    return items


def gold_files_from_patch(patch: str) -> tuple[list[str], list[str]]:
    """(every file the patch touches, the ones it creates)."""
    all_files = list(dict.fromkeys(re.findall(r"^diff --git a/(\S+) b/", patch or "", re.M)))
    created = list(dict.fromkeys(re.findall(r"^--- /dev/null\n\+\+\+ b/(\S+)", patch or "", re.M)))
    return all_files, created


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n… (text cut here)"


def task_text(item: dict[str, Any], inputs: str) -> str:
    issue = _cut(item.get("problem_statement") or "", ISSUE_MAX_CHARS)
    if inputs == "statement":
        return TASK_TEMPLATE.format(repo=item["repo"], issue=issue)
    return _cut(FULL_TEMPLATE.format(repo=item["repo"], issue=issue, requirements=item.get("requirements") or "",
                                     interface=item.get("interface") or ""), FULL_MAX_CHARS)


@functools.cache
def locate_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in ("zerogrep/tools/locate.py", "zerogrep/tools/sweep.py", "zerogrep/tools/scale.py",
                "zerogrep/index/lexical.py", "zerogrep/index/skeleton.py", "zerogrep/index/outline_code.py"):
        h.update((REPO_ROOT / rel).read_bytes())
    h.update(json.dumps([TASK_TEMPLATE, FULL_TEMPLATE, ISSUE_MAX_CHARS, FULL_MAX_CHARS, RETURN_K, SHUFFLE_SEED,
                         "swebench-pro-v1"]).encode())
    return h.hexdigest()[:10]


@functools.cache
def precise_fingerprint() -> str:
    h = hashlib.sha256((REPO_ROOT / "zerogrep/tools/narrow.py").read_bytes())
    h.update(locate_fingerprint().encode())
    return h.hexdigest()[:10]


def score(returned: list[str], ranked: list[str], gold: list[str], created: list[str]) -> dict[str, Any]:
    g, a = set(gold), set(returned)
    hit = len(g & a)
    recall = hit / len(g) if g else 0.0
    precision = hit / len(a) if a else 0.0
    existing = g - set(created)
    positions = [ranked.index(f) + 1 for f in gold if f in ranked]
    first_rank = min(positions) if positions else None
    all_rank = max(positions) if gold and len(positions) == len(gold) else None
    out: dict[str, Any] = {
        "recall": round(recall, 4), "precision": round(precision, 4),
        "f1": round(2 * recall * precision / (recall + precision), 4) if hit else 0.0,
        "recall_existing": round(len(existing & a) / len(existing), 4) if existing else None,
        "returned_n": len(a), "gold_n": len(g), "first_rank": first_rank, "all_rank": all_rank,
        "rr": round(1.0 / first_rank, 4) if first_rank and first_rank <= max(KS) else 0.0,
        "all_rr": round(1.0 / all_rank, 4) if all_rank and all_rank <= max(KS) else 0.0,
    }
    for k in KS:
        out[f"acc@{k}"] = bool(first_rank and first_rank <= k)
        out[f"all_acc@{k}"] = bool(all_rank and all_rank <= k)
        out[f"recall@{k}"] = round(len(g & set(ranked[:k])) / len(g), 4) if g else 0.0
    return out


def _block(rs: list[dict[str, Any]]) -> dict[str, Any]:
    row: dict[str, Any] = {"n": len(rs)}
    for k in KS:
        row[f"acc@{k}"] = round(sum(1 for r in rs if r.get(f"acc@{k}")) / len(rs), 4)
        row[f"all_acc@{k}"] = round(sum(1 for r in rs if r.get(f"all_acc@{k}")) / len(rs), 4)
    row["mrr@10"] = round(sum(r.get("rr", 0.0) for r in rs) / len(rs), 4)
    row["all_mrr@10"] = round(sum(r.get("all_rr", 0.0) for r in rs) / len(rs), 4)
    for m in ("recall", "precision", "f1", "recall@5", "recall@10"):
        row[m] = round(sum(r.get(m, 0.0) for r in rs) / len(rs), 4)
    ex = [r["recall_existing"] for r in rs if r.get("recall_existing") is not None]
    row["recall_existing"] = round(sum(ex) / len(ex), 4) if ex else None
    return row


def summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """{inputs: {arm: metrics}} with per-language and per-repository breakdowns."""
    out: dict[str, Any] = {}
    for inputs in INPUTS:
        for arm in ARMS:
            rs = [r for r in runs if r["inputs"] == inputs and r["arm"] == arm]
            if not rs:
                continue
            row = _block(rs)
            row["errors"] = sum(1 for r in rs if r.get("error"))
            row["mean_returned_files"] = round(st.mean(r.get("returned_n", 0) for r in rs), 2)
            row["mean_gold_files"] = round(st.mean(r.get("gold_n", 0) for r in rs), 2)
            row["gold_files_indexable"] = round(st.mean(r.get("gold_indexable", 0.0) for r in rs), 4)
            row["gold_existing_indexable"] = round(st.mean(r.get("gold_existing_indexable", 0.0) for r in rs), 4)
            row["median_latency_s"] = round(st.median(r["latency_s"] for r in rs), 3)
            row["mean_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs) / len(rs), 6)
            row["total_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs), 4)
            row["mean_candidate_files"] = round(st.mean(r["files_total"] for r in rs), 1)
            row["gated_tasks"] = sum(1 for r in rs if r.get("files_swept", r["files_total"]) < r["files_total"])
            if any(r.get("snap_input_tokens") for r in rs):
                row["mean_snap_input_tokens"] = int(st.mean(r.get("snap_input_tokens") or 0 for r in rs))
            if arm == "zerogrep_precise":
                row["fell_back"] = sum(1 for r in rs if r.get("fell_back"))
            single = [r for r in rs if r.get("gold_n") == 1]
            multi = [r for r in rs if (r.get("gold_n") or 0) > 1]
            if single:
                row["single_file_subset"] = _block(single)
            if multi:
                row["multi_file_subset"] = _block(multi)
            row["by_language"] = {lang: _block([r for r in rs if r.get("language") == lang])
                                  for lang in sorted({r.get("language") or "?" for r in rs})}
            row["by_repo"] = {repo: _block([r for r in rs if r["repo"] == repo]) for repo in sorted({r["repo"] for r in rs})}
            out.setdefault(inputs, {})[arm] = row
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", choices=CONFIGS, default="hard")
    ap.add_argument("--inputs", default=",".join(INPUTS), help="comma list of statement, full")
    ap.add_argument("--precise", action="store_true", help="also run zerogrep_precise (one Savant 1.4 read per issue)")
    ap.add_argument("--workers", type=int, default=2, help="Snap issues in flight (2 respects the 6M input TPM)")
    ap.add_argument("--savant-workers", type=int, default=8, help="Savant narrow reads in flight (max 10)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    want_inputs = [i for i in args.inputs.split(",") if i in INPUTS]
    items = load_tasks(args.config)
    if args.limit:
        items = items[:args.limit]
    repos = sorted({i["repo"] for i in items})
    ck = Checkpoint(f"swebench_pro_{args.config}", resume=args.resume)
    fp, fp_prec = locate_fingerprint(), precise_fingerprint()

    def _need_any(it: dict[str, Any]) -> bool:
        iid = it["instance_id"]
        if any(ck.get(f"{fp}|{iid}|{inp}|{a}") is None for inp in want_inputs for a in ("bm25", "zerogrep_locate")):
            return True
        return bool(args.precise and any(ck.get(f"{fp_prec}|{iid}|{inp}|narrow") is None for inp in want_inputs))

    needed_repos = sorted({i["repo"] for i in items if _need_any(i)})
    for repo in needed_repos:  # only check base commits for repos with uncached items
        shas = [i["base_commit"] for i in items if i["repo"] == repo and _need_any(i)]
        missing = [s[:10] for s in shas if s not in ensure_commits(repo, shas)]
        if missing:
            raise SystemExit(f"{repo}: could not fetch {missing}")
    corpora = {r: BareCorpus(r) for r in repos}
    require_key()

    from zerogrep.clients.snap import SnapClient
    from zerogrep.config import SAVANT_MODEL, SNAP_MODEL, Settings
    from zerogrep.packer.canonical import PackConfig
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.locate import Locator
    from zerogrep.tools.scale import narrow_view
    from zerogrep.tools.sweep import SnapSweeper

    ledger_path = CACHE_DIR / "ledgers" / f"public_swebench_pro_{args.config}.jsonl"
    ledger = Ledger(ledger_path)
    settings = Settings.from_env(REPO_ROOT)
    sweeper = SnapSweeper(SnapClient(settings, ledger=ledger, timeout_s=180), max_workers=32)
    done_n, lock = [0], threading.Lock()

    def key(iid: str, inputs: str, arm: str) -> str:
        return f"{fp_prec if arm == 'narrow' else fp}|{iid}|{inputs}|{arm}"

    # ------------------------------------------------------------------ stage 1: BM25 + Snap-only locate
    def run_stage1(item: dict[str, Any]) -> None:
        iid = item["instance_id"]
        todo = [(i, a) for i in want_inputs for a in ("bm25", "zerogrep_locate") if ck.get(key(iid, i, a)) is None]
        if todo:
            gold_all, created = gold_files_from_patch(item.get("patch") or "")
            view = corpora[item["repo"]].view(item["base_commit"])
            existing = [g for g in gold_all if g not in set(created)]
            base = {
                "instance_id": iid, "repo": item["repo"], "language": item.get("repo_language"), "gold": gold_all,
                "gold_created": created, "files_total": len(view.files), "scan_s": round(view.scan_s, 3),
                "gold_indexable": round(sum(1 for g in gold_all if g in view.files) / len(gold_all), 4) if gold_all else 0.0,
                "gold_existing_indexable": round(sum(1 for g in existing if g in view.files) / len(existing), 4)
                if existing else 1.0,
            }
            for inputs, arm in todo:
                task = task_text(item, inputs)
                if arm == "bm25":
                    t0 = time.perf_counter()
                    ranked = [p for p, _ in view.lexical.rank(task, 10)]
                    ck.put(key(iid, inputs, arm), {
                        **base, "inputs": inputs, "arm": arm, "ranked": ranked, "returned": ranked[:RETURN_K],
                        **score(ranked[:RETURN_K], ranked, gold_all, created),
                        "latency_s": round(time.perf_counter() - t0, 3), "cost_usd": 0.0, "error": None})
                    continue
                gated = narrow_view(view, task)
                loc = Locator(PackConfig(root=REPO_ROOT, repo_name=item["repo"]), sweeper, None)
                loc.focus._view = gated
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    res = loc.locate(task, deep=False, refresh=False, tag=f"swepro:{iid[-10:]}")
                ranked, returned = [p for p, _ in res.candidates[:10]], list(res.paths)
                rec = {
                    **base, "inputs": inputs, "arm": arm, "ranked": ranked, "returned": returned,
                    **score(returned, ranked, gold_all, created), "files_swept": len(gated.files),
                    "gold_swept": round(sum(1 for g in gold_all if g in gated.files) / len(gold_all), 4) if gold_all else 0.0,
                    "candidate_scores": [[p, round(s, 4)] for p, s in res.candidates[:12]],
                    "snap_input_tokens": res.snap.input_tokens, "snap_calls": res.snap.snap_calls,
                    "latency_s": round(res.latency_s, 3), "cost_usd": round(res.cost_usd, 6), "error": res.error}
                if not rec["error"]:  # a failed call is never stored: the next --resume run repeats it
                    ck.put(key(iid, inputs, arm), rec)
                else:
                    log(f"  {iid[:60]} [{inputs}] locate error: {rec['error'][:160]}")
        with lock:
            done_n[0] += 1
            nd = done_n[0]
        msg = f"[{nd}/{len(items)}] {item['repo']}"
        for inputs in want_inputs:
            b, z = ck.get(key(iid, inputs, "bm25")), ck.get(key(iid, inputs, "zerogrep_locate"))
            if b and z:
                msg += (f" | {inputs}: gold={z['gold_n']} bm25@1={int(b['acc@1'])} loc@1={int(z['acc@1'])} "
                        f"F1={z['f1']} t={z['latency_s']}s ${z['cost_usd']:.4f}")
        log(msg)

    log(f"SWE-bench Pro {args.config} stage 1 (bm25, zerogrep_locate; inputs {want_inputs}): {len(items)} issues, "
        f"workers={args.workers}, fp={fp}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(run_stage1, items))

    # ------------------------------------------------------------------ stage 2: Savant narrow over the Snap top 10
    if args.precise:
        from zerogrep.clients.savant import SavantClient
        from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

        savant = SavantClient(settings, ledger=ledger)
        jobs = [(item, inputs) for item in items for inputs in want_inputs]
        done_p = [0]

        def run_precise(job: tuple[dict[str, Any], str]) -> None:
            item, inputs = job
            iid = item["instance_id"]
            base = ck.get(key(iid, inputs, "zerogrep_locate"))
            if base is None or ck.get(key(iid, inputs, "narrow")) is not None:
                return
            cands = [(p, float(s)) for p, s in (base.get("candidate_scores") or [])[:NARROW_MAX_FILES]]
            try:
                texts = corpora[item["repo"]].files(item["base_commit"], paths=[p for p, _ in cands])
                rec = narrow(savant, task_text(item, inputs), texts, cands, tag=f"sweprop:{iid[-8:]}").to_dict()
            except Exception as e:
                rec = {"edit": [], "context": [], "why": {}, "shown": [], "listed": [], "usage": {}, "cost_usd": 0.0,
                       "latency_s": 0.0, "cut_off": 0, "error": f"harness: {type(e).__name__}: {e}"[:300]}
            # kept: an answer, or a read that ran and kept nothing / was cut off twice (the Snap answer stands)
            if not rec["error"] or rec["error"].startswith(("narrow read cut off", "the narrow read kept")):
                ck.put(key(iid, inputs, "narrow"), rec)
            with lock:
                done_p[0] += 1
                nd = done_p[0]
            log(f"[precise {nd}/{len(jobs)}] {item['repo']} [{inputs}]: edit={len(rec['edit'])} "
                f"ctx={len(rec['context'])} t={rec['latency_s']}s ${rec['cost_usd']:.5f} err={rec['error']}")

        log(f"SWE-bench Pro {args.config} stage 2 (zerogrep_precise): {len(jobs)} reads, "
            f"workers={args.savant_workers}, fp={fp_prec}")
        with ThreadPoolExecutor(max_workers=max(1, min(10, args.savant_workers))) as ex:
            list(ex.map(run_precise, jobs))

    # ------------------------------------------------------------------ assemble every finished arm
    runs: list[dict[str, Any]] = []
    for item in items:
        iid = item["instance_id"]
        for inputs in want_inputs:
            for arm in ("bm25", "zerogrep_locate"):
                r = ck.get(key(iid, inputs, arm))
                if r is not None:
                    runs.append(r)
            base, nr = ck.get(key(iid, inputs, "zerogrep_locate")), ck.get(key(iid, inputs, "narrow"))
            if base is None or nr is None:
                continue
            fell_back = bool(nr.get("error")) or not (nr.get("edit") or nr.get("context"))
            if fell_back:
                ranked_p, returned_p = list(base["ranked"]), list(base["returned"])
            else:  # Savant's edit files, then its context files, then the rest of the Snap ranking
                ranked_p = list(dict.fromkeys([*(nr.get("edit") or []), *(nr.get("context") or []), *base["ranked"]]))
                keep = set(nr.get("edit") or []) | set(nr.get("context") or [])
                returned_p = [p for p in ranked_p if p in keep] or list(base["returned"])
            meta = {k: base[k] for k in ("instance_id", "repo", "language", "inputs", "gold", "gold_created",
                                         "files_total", "files_swept", "gold_indexable", "gold_existing_indexable")
                    if k in base}
            runs.append({
                **meta, "arm": "zerogrep_precise", "ranked": ranked_p[:10], "returned": returned_p,
                **score(returned_p, ranked_p[:10], base["gold"], base.get("gold_created") or []),
                "latency_s": round(base["latency_s"] + nr.get("latency_s", 0.0), 3),
                "cost_usd": round(base["cost_usd"] + nr.get("cost_usd", 0.0), 6),
                "locate_latency_s": base["latency_s"], "narrow_latency_s": nr.get("latency_s", 0.0),
                "narrow_usage": nr.get("usage") or {}, "fell_back": fell_back, "narrow_error": nr.get("error"),
                "error": None})

    summary = summarize(runs)
    arms_done = {i: [a for a in ARMS if a in summary.get(i, {})] for i in want_inputs}
    complete = all(len(arms_done[i]) == len(ARMS) and all(summary[i][a]["n"] == len(items) and not summary[i][a]["errors"]
                                                          for a in ARMS) for i in want_inputs)
    golds = [gold_files_from_patch(i.get("patch") or "")[0] for i in items]
    cfg = {
        "dataset": DATASET, "config": args.config, "split": "test", "instances": len(items),
        "distinct_repos": len(repos), "languages": dict(sorted(_count(i.get("repo_language") for i in items).items())),
        "single_file_issues": sum(1 for g in golds if len(g) == 1),
        "multi_file_issues": sum(1 for g in golds if len(g) > 1),
        "inputs": {"statement": "problem_statement only",
                   "full": "problem_statement + requirements + interface (everything SWE-bench Pro shows its agents)"},
        "candidate_rule": "every indexable non-test file (ZeroGrep path and content rules, <= 1 MiB); "
                          "above 1,500 files the large-repository gate picks the 1,500 likeliest",
        "gold_rule": "every file the reference patch touches, including files it creates (which cannot be found)",
        "locate_fingerprint": fp, "precise_fingerprint": fp_prec, "snap_model": SNAP_MODEL,
        "savant_model": SAVANT_MODEL, "policy_ranking": "savant_first", "policy_set": "edit_context",
    }
    status = "measured" if complete else "partial"
    data = envelope("public_swebench_pro", status, args.config, {"repos": repos}, cfg)
    data.update({"summary": summary,
                 "runs": sorted(runs, key=lambda r: (r["instance_id"], r["inputs"], r["arm"])),
                 "ledger": str(ledger_path.relative_to(REPO_ROOT))})
    if args.limit:
        out_p = CACHE_DIR / "scratch" / f"public_swebench_pro_{args.config}_limit{args.limit}.json"
        out_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {out_p} ({status})")
    else:
        log(f"wrote {write_result(f'public_swebench_pro_{args.config}.json', data)} ({status})")
    for inputs in want_inputs:
        for arm in arms_done[inputs]:
            s = summary[inputs][arm]
            log(f"  {inputs:9s} {arm:17s}: Acc@1={s['acc@1']:.4f} Acc@5={s['acc@5']:.4f} MRR={s['mrr@10']:.4f} | "
                f"All@5={s['all_acc@5']:.4f} | R={s['recall']:.4f} P={s['precision']:.4f} F1={s['f1']:.4f} | "
                f"med={s['median_latency_s']}s ${s['mean_cost_usd']:.5f}")


def _count(xs: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in xs:
        out[x or "?"] = out.get(x or "?", 0) + 1
    return out


if __name__ == "__main__":
    main()
