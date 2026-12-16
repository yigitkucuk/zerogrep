"""Rival routers on the router benchmark's held-out queries.

ZeroGrep's router is scored by `router_bench.py`. This script scores other ways of making the same decision, on
the same 396 held-out queries and against the same labels, so the router's number has something next to it.

Arms
  always_locate   the majority class; no model
  keyword_rules   a hand-written keyword router; no model. Written for this comparison and tuned on nothing
  snap_choice     ZeroGrep's Snap question alone, without the shape rules in front of it (an ablation)
  savant_llm      the large model picks one of the five routes from the same descriptions, with a JSON schema:
                  the usual "ask the LLM which tool" router

ZeroGrep's own row is not run again here: the renderer reads it from results/router_bench.json.
Each arm sees every query once. A failed call counts as a wrong decision.

  uv run python -m benchmarks.router_baselines
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics as st
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from benchmarks.common import REPO_ROOT, Checkpoint, envelope, log, require_key, write_result
from benchmarks.router_bench import ROUTES, build_queries

ARMS = ("always_locate", "keyword_rules", "snap_choice", "savant_llm")
AST_GREP_ROUTE = ("A structural search: the query carries an ast-grep pattern with $METAVARIABLES to match in the "
                  "code")
SAVANT_SYSTEM = ("You route a coding agent's query about a repository to one retrieval strategy. "
                 "Read the query and choose exactly one route.")
ROUTE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["route"],
                "properties": {"route": {"type": "string", "enum": list(ROUTES)}}}

_LOOKUP = re.compile(r"\b(where is|where's|find usages|usages of|grep for|defined\?|definition of|look up)\b", re.I)
_AUDIT = re.compile(r"\b(every|all)\b.{0,60}\b(function|functions|method|methods|call|calls|places)\b|\b(audit|list all|"
                    r"list every|flag each|flag every)\b", re.I | re.S)
_EXPLAIN = re.compile(r"^\s*(why|how does|how do|explain|what is the reason|what would break)\b|\b(architecture|"
                      r"git history|invariant|design decision)\b", re.I)
_PATTERN = re.compile(r"\$[A-Z_][A-Z0-9_]*")
_BARE = re.compile(r"^\s*[`'\"]?[A-Za-z_][\w.]*[`'\"]?\s*[?.]?\s*$")


def keyword_route(query: str) -> str:
    """A plain keyword router, the kind a tool ships before it has a model in the loop."""
    if _PATTERN.search(query) and "`" in query:
        return "ast_grep"
    if _BARE.match(query):
        return "local_rg"
    head = query[:400]
    if len(query) < 200 and _LOOKUP.search(head):
        return "local_rg"
    if _AUDIT.search(head):
        return "sweep"
    if _EXPLAIN.search(head):
        return "savant_ram"
    return "locate"


def all_queries() -> list[dict[str, Any]]:
    """The 396 held-out queries of router_bench's test split, with the SWE-bench Lite issues in full."""
    from benchmarks.public_swebench_loc import load_split, task_text

    out = [{**q, "repo": ""} for q in build_queries("test")]
    for item in load_split("test"):
        out.append({"id": f"swebench_lite:{item['instance_id']}", "label": "locate", "source": "swebench_lite",
                    "query": task_text(item), "synthetic": False, "repo": item["repo"]})
    return out


def fingerprint() -> str:
    from zerogrep.verify.adjudicator import ROUTE_QUESTION

    blob = json.dumps([ARMS, AST_GREP_ROUTE, SAVANT_SYSTEM, ROUTE_SCHEMA, _LOOKUP.pattern, _AUDIT.pattern,
                       _EXPLAIN.pattern, repr(ROUTE_QUESTION)], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:10]


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm in ARMS:
        rs = [r for r in rows if r["arm"] == arm]
        if not rs:
            continue
        real = [r for r in rs if not r["synthetic"]]
        lat = [r["latency_s"] for r in rs if r.get("latency_s") is not None]
        by: dict[str, list[dict[str, Any]]] = {}
        for r in rs:
            by.setdefault(r["label"], []).append(r)
        cost = [r["cost_usd"] for r in rs if r.get("cost_usd") is not None]
        out[arm] = {
            "n": len(rs), "correct": sum(r["correct"] for r in rs),
            "accuracy": round(sum(r["correct"] for r in rs) / len(rs), 4),
            "accuracy_real_queries": round(sum(r["correct"] for r in real) / len(real), 4) if real else None,
            "n_real_queries": len(real),
            "by_label": {k: {"n": len(v), "accuracy": round(sum(r["correct"] for r in v) / len(v), 4)}
                         for k, v in sorted(by.items())},
            "model_calls": sum(1 for r in rs if r.get("used_model")),
            "median_latency_s": round(st.median(lat), 4) if lat else None,
            "usd_per_1000_decisions": round(1000 * sum(cost) / len(cost), 4) if cost else 0.0,
            "errors": sum(1 for r in rs if r.get("error")),
        }
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tag", default="")
    args = ap.parse_args(argv)
    require_key()
    from zerogrep.clients.savant import SavantClient
    from zerogrep.clients.snap import ChoiceAnswer, SnapClient
    from zerogrep.config import SAVANT_MODEL, SNAP_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.verify.adjudicator import ROUTE_QUESTION

    settings = Settings.from_env(REPO_ROOT)
    snap = SnapClient(settings, ledger=Ledger(None))
    savant = SavantClient(settings, ledger=Ledger(None))
    queries = all_queries()
    ck = Checkpoint(f"router_baselines_{fingerprint()}", resume=args.resume)
    options = {"ast_grep": AST_GREP_ROUTE, **ROUTE_QUESTION["criteria"]}  # ZeroGrep's own route descriptions
    assert set(options) == set(ROUTES), sorted(options)
    routes_block = "\n".join(f"- {r}: {options[r]}" for r in ROUTES)

    def run(arm: str, q: dict[str, Any]) -> dict[str, Any]:
        key = f"{arm}:{q['id']}"
        got = ck.get(key)
        if got is None:
            t0 = time.perf_counter()
            got = {"route": None, "used_model": False, "cost_usd": 0.0, "error": None}
            try:
                if arm == "always_locate":
                    got["route"] = "locate"
                elif arm == "keyword_rules":
                    got["route"] = keyword_route(q["query"])
                elif arm == "snap_choice":
                    resp = snap.decide({"task": q["query"], "repository": q["repo"][:4000]},
                                       {"route": ROUTE_QUESTION}, tag="route_baseline")
                    ans = resp.answers.get("route")
                    got.update(route=ans.choice if isinstance(ans, ChoiceAnswer) else None, used_model=True,
                               cost_usd=None)
                elif arm == "savant_llm":
                    user = (f"Routes:\n{routes_block}\n\nRepository: {q['repo'] or '(not given)'}\n\n"
                            f"<query>\n{q['query']}\n</query>\n\nAnswer with the one route that should handle it.")
                    res = savant.complete([{"role": "system", "content": SAVANT_SYSTEM},
                                           {"role": "user", "content": user}],
                                          schema=("route", ROUTE_SCHEMA), reasoning_effort="low",
                                          tag="route_baseline")
                    got.update(route=(res.parsed or {}).get("route"), used_model=True,
                               cost_usd=round(res.cost_usd, 7))
            except Exception as e:  # a router that fails has not routed
                got["error"] = f"{type(e).__name__}: {e}"[:300]
            got["latency_s"] = round(time.perf_counter() - t0, 4) if got["used_model"] or got["error"] else None
            if not got["error"]:
                ck.put(key, got)
        return {"arm": arm, "id": q["id"], "label": q["label"], "source": q["source"], "synthetic": q["synthetic"],
                **got, "correct": got["route"] == q["label"]}

    rows: list[dict[str, Any]] = []
    arms = [a for a in args.arms.split(",") if a in ARMS]
    for arm in arms:
        workers = args.workers if arm in ("snap_choice", "savant_llm") else 1
        with ThreadPoolExecutor(max_workers=workers) as ex:
            got = list(ex.map(lambda q, arm=arm: run(arm, q), queries))
        rows += got
        log(f"{arm}: {sum(r['correct'] for r in got)}/{len(got)} correct, {sum(1 for r in got if r['error'])} errors")
    summary = summarize(rows)
    snap_spent = snap.ledger.summary()
    if "snap_choice" in summary and snap_spent.get("snap_calls"):
        ck.put("_snap_cost", {"usd_per_1000": round(1000 * snap_spent.get("cost_usd", 0.0) / snap_spent["snap_calls"], 4)})
    if "snap_choice" in summary:
        summary["snap_choice"]["usd_per_1000_decisions"] = (ck.get("_snap_cost") or {}).get("usd_per_1000")
    config = {"split": "test", "fingerprint": fingerprint(), "arms": arms, "routes": list(ROUTES),
              "snap_model": SNAP_MODEL, "savant_model": SAVANT_MODEL, "savant_reasoning_effort": "low",
              "workers": args.workers, "queries": len(queries),
              "note": "same queries and labels as results/router_bench.json; ZeroGrep's own router is not re-run here"}
    data = envelope("router_baselines", "measured", "test", {}, config)
    data.update({"summary": summary, "rows": rows})
    write_result("router_baselines.json", data)
    for arm, s in summary.items():
        log(f"  {arm}: accuracy {s['accuracy']} (real {s['accuracy_real_queries']}) by label {s['by_label']} "
            f"median {s['median_latency_s']}s ${s['usd_per_1000_decisions']}/1000 errors {s['errors']}")
    for r in rows:
        if not r["correct"] and r["arm"] in ("snap_choice", "savant_llm"):
            log(f"  MISS {r['arm']} {r['id']} label={r['label']} got={r['route']} err={r['error']}")


if __name__ == "__main__":
    main()
