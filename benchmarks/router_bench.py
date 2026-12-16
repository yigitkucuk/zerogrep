"""Router benchmark: does `route_query` send each query to the tool that should answer it?

Queries and labels
  locate      change requests: Pillar 4 commit messages, Pillar 2 PR descriptions, Pillar 3 issue texts
              (SWE-bench Lite issues are routed inside benchmarks/public_swebench_loc.py and merged here)
  sweep       Pillar 5: the audit instruction plus Ruff's documentation of one rule
  local_rg    templated literal lookups for symbols sampled from a repository's skeleton
  ast_grep    templated queries that carry an ast-grep pattern (decided without any model call)
  savant_ram  templated history / architecture / impact questions about sampled symbols

Splits. `dev` is what the router's wording and thresholds were set on: Pillar 4 dev commits, Pillar 5 dev
rules, and templated queries over fastapi symbols with the dev phrasings. `test` is everything else, with
DIFFERENT phrasings and symbols from a different repository (the MCP Python SDK). The templated queries are
synthetic and say so in the results; the benchmark queries are the real ones those benchmarks use.

Usage:
  python -m benchmarks.router_bench --split dev|test
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import random
import statistics as st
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

ROUTES = ("local_rg", "ast_grep", "locate", "sweep", "savant_ram")
N_SYMBOLS = 12
TEMPLATES: dict[str, dict[str, tuple[str, ...]]] = {
    "dev": {
        "local_rg": ("Where is `{s}` defined?", "find usages of {s}", 'grep for "{s}"', "{s}"),
        "savant_ram": ("Why is `{s}` implemented this way? Which past bug fix shaped it?",
                       "What is the overall architecture around `{s}` and how do the modules interact?",
                       "If I change the return type of `{s}`, what breaks across the codebase?"),
        "ast_grep": ("`isinstance($X, str)`", "find every `raise ValueError($MSG)`"),
    },
    "test": {
        "local_rg": ("Which file defines `{s}`?", "Show me every place `{s}` is called.",
                     "search for the string '{s}'", "`{s}`", "where does {s} live"),
        "savant_ram": ("What is the history behind `{s}` - which commits introduced it and why?",
                       "Explain how the subsystem containing `{s}` fits together end to end.",
                       "Which unwritten conventions does the codebase follow around `{s}` that a new "
                       "contributor would violate?",
                       "What would be the blast radius of removing `{s}`?"),
        "ast_grep": ("all calls like `logger.debug($$$ARGS)`", "`json.loads($X)`", "show `await $F($$$A)` sites",
                     "where do we write `except $E: pass`?", "`open($PATH, $MODE)`"),
    },
}


def _symbols(split: str) -> list[str]:
    """Function names from a pinned repository's skeleton: fastapi for dev, the MCP SDK for test."""
    from benchmarks.common import flagship_checkout
    from zerogrep.index.skeleton import outline_file

    if split == "dev":
        root, _ = flagship_checkout()
        base = root / "fastapi"
    else:
        from benchmarks.pillar4_fresh_repo import MCP_SDK, checkout

        base = checkout(MCP_SDK, label="pin") / "src"
    names: set[str] = set()
    for p in sorted(base.rglob("*.py")):
        for u in outline_file(str(p.relative_to(base)), p.read_text(errors="replace")).functions:
            if len(u.name) >= 6 and not u.name.startswith("_"):
                names.add(u.name)
    pool = sorted(names)
    random.Random(11).shuffle(pool)
    return pool[:N_SYMBOLS]


def _result_items(name: str) -> list[dict[str, Any]]:
    path = RESULTS_DIR / name
    return json.loads(path.read_text()).get("items", []) if path.is_file() else []


def build_queries(split: str) -> list[dict[str, Any]]:
    from benchmarks.pillar5_sweep import INSTRUCTIONS

    out: list[dict[str, Any]] = []

    def add(label: str, source: str, qid: str, text: str, synthetic: bool = False) -> None:
        out.append({"id": f"{source}:{qid}", "label": label, "source": source, "query": text, "synthetic": synthetic})

    for it in _result_items("pillar4_fresh_repo.json"):
        if it.get("split") == split:
            add("locate", "pillar4", it["id"], it["prompt"])
    for it in _result_items("pillar5_sweep.json"):
        if it.get("split") == split:
            add("sweep", "pillar5", it["id"], f"{INSTRUCTIONS}\n\n{it['prompt']}")
    if split == "test":  # these two benchmarks have no dev split, so none of their queries were ever tuned on
        for it in _result_items("pillar2_pr_localization.json"):
            if it.get("gt_files"):
                add("locate", "pillar2", it["id"], it["prompt"])
        tasks = json.loads((REPO_ROOT / "benchmarks" / "tasks" / "pillar3_tasks.json").read_text())
        for i, t in enumerate(tasks["tasks"] if isinstance(tasks, dict) else tasks):
            add("locate", "pillar3", t.get("id") or f"t{i:02d}", t["prompt"])
    symbols = _symbols(split)
    for label, templates in TEMPLATES[split].items():
        if label == "ast_grep":
            for i, t in enumerate(templates):
                add(label, "templated", f"ast{i}", t, synthetic=True)
            continue
        for i, s in enumerate(symbols):
            t = templates[i % len(templates)]
            add(label, "templated", f"{label}{i}", t.format(s=s), synthetic=True)
    return out


@functools.cache
def router_fingerprint() -> str:
    return hashlib.sha256((REPO_ROOT / "zerogrep/verify/adjudicator.py").read_bytes()).hexdigest()[:10]


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"n": len(rows), "accuracy": round(sum(r["correct"] for r in rows) / len(rows), 4),
                           "accuracy_real_queries": None, "by_label": {}, "by_source": {}, "confusion": {}}
    real = [r for r in rows if not r["synthetic"]]
    if real:
        out["accuracy_real_queries"] = round(sum(r["correct"] for r in real) / len(real), 4)
        out["n_real_queries"] = len(real)
    for key, name in (("label", "by_label"), ("source", "by_source")):
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault(r[key], []).append(r)
        out[name] = {k: {"n": len(v), "accuracy": round(sum(r["correct"] for r in v) / len(v), 4)}
                     for k, v in sorted(groups.items())}
    conf: Counter[tuple[str, str]] = Counter((r["label"], r["route"]) for r in rows)
    out["confusion"] = {label: {route: conf[(label, route)] for route in ROUTES if conf[(label, route)]}
                        for label in ROUTES if any(lb == label for lb, _ in conf)}
    # decisions timed by this benchmark: rows merged from another run's result file carry no timing
    lat = [r["latency_s"] for r in rows if r["used_snap"] and r.get("latency_s") is not None]
    out["model_calls"] = sum(1 for r in rows if r["used_snap"])
    out["no_model_call"] = len(rows) - out["model_calls"]
    out["timed_decisions"] = len(lat)
    out["median_latency_s"] = round(st.median(lat), 4) if lat else None
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev", choices=["dev", "test"])
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tag", default="")
    args = ap.parse_args(argv)
    require_key()
    from zerogrep.clients.snap import SnapClient
    from zerogrep.config import SNAP_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.verify.adjudicator import Adjudicator

    queries = build_queries(args.split)
    ledger = Ledger(None)  # in memory: its totals are this run's fresh calls only
    adj = Adjudicator(SnapClient(Settings.from_env(REPO_ROOT), ledger=ledger))
    ck = Checkpoint(f"router_{args.split}_{router_fingerprint()}", resume=args.resume)

    def one(q: dict[str, Any]) -> dict[str, Any]:
        got = ck.get(q["id"])
        if got is None:
            r = adj.route_query(q["query"], "")
            got = {"route": r.route, "confidence": r.confidence, "probabilities": r.probabilities,
                   "used_snap": r.used_snap, "latency_s": r.latency_s, "reason": r.reason}
            if r.used_snap or r.route != "savant_ram":  # a router API failure falls back to savant_ram: retry it
                ck.put(q["id"], got)
        return {**q, **got, "correct": got["route"] == q["label"], "query": q["query"][:300]}

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        rows = list(ex.map(one, queries))
    # SWE-bench Lite issues were routed by the public benchmark's own run: merge those decisions (label: locate)
    swe = RESULTS_DIR / "public_swebench_lite.json"
    if args.split == "test" and swe.is_file():
        data = json.loads(swe.read_text())
        if data.get("config", {}).get("router_fingerprint") == router_fingerprint():
            for r in data.get("runs", []):
                if r.get("arm") == "zerogrep_routed":
                    rows.append({"id": f"swebench_lite:{r['instance_id']}", "label": "locate", "source": "swebench_lite",
                                 "query": "(issue text, see results/public_swebench_lite.json)", "synthetic": False,
                                 "route": r["route"], "confidence": r.get("route_confidence"), "probabilities": {},
                                 "used_snap": bool(r.get("route_used_model", True)), "latency_s": None,
                                 "reason": r.get("route_reason", ""),
                                 "correct": r["route"] == "locate"})
    summary = summarize(rows)
    spent = ledger.summary()
    if spent.get("snap_calls"):  # cost of one routing decision, from the calls made in this run
        ck.put("_cost", {"usd_per_model_decision": round(spent.get("cost_usd", 0.0) / spent["snap_calls"], 7)})
    summary["usd_per_model_decision"] = (ck.get("_cost") or {}).get("usd_per_model_decision")
    config = {"split": args.split, "router_fingerprint": router_fingerprint(), "routes": list(ROUTES),
              "templates": TEMPLATES[args.split], "symbols_per_label": N_SYMBOLS, "snap_model": SNAP_MODEL,
              "note": "templated queries are synthetic; benchmark queries are the ones those benchmarks use"}
    data = envelope("router", "measured", args.split, {}, config)
    data.update({"summary": summary, "rows": rows})
    if args.split == "test":
        write_result("router_bench.json", data)
    else:
        Path(CACHE_DIR / "scratch" / "router_bench_dev.json").write_text(json.dumps(data, indent=1, default=str) + "\n")
    log(f"{args.split}: accuracy {summary['accuracy']} on {summary['n']} queries "
        f"(real queries: {summary['accuracy_real_queries']}); by label {summary['by_label']}")
    log(f"confusion {summary['confusion']}; {summary['no_model_call']} decided without a model call; "
        f"median decision {summary['median_latency_s']}s")
    for r in rows:
        if not r["correct"]:
            log(f"  MISS {r['id']} label={r['label']} got={r['route']} p={r['confidence']} probs={r['probabilities']} "
                f"| {r['query'][:110]!r}")


if __name__ == "__main__":
    main()
