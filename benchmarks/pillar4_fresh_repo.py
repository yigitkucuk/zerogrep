"""Pillar 4 - "A repo your agent has never seen": wide changes in the MCP Python SDK v2.

Designed around ZeroGrep's strengths, and labelled as such in the README: a small, fresh repository that
fits in one cached prompt, and changes that touch many files at once.

* Repository: modelcontextprotocol/python-sdk pinned at v2.1.0 (2026-08-24). The v2 line was rewritten in
  Aug-Dec 2026; SubQ does not publish Savant 1.4's training cutoff, so "never seen" is likely, not proven.
* Held-out ground truth: every non-merge commit from v2.1.0 to HOLDOUT_END (2026-12-12) that modified
  3-12 library source files existing at the pin (`src/**.py`), dependency/CI chores excluded. No sampling:
  all qualifying commits are used. The prompt is the commit message with file paths stripped; the answer
  key is the set of those source files. Nothing is labelled by hand.
* Every arm runs on subq-savant-1.4 at the same reasoning effort (default low) with the same
  localization schema, and is asked for the library source files only. Scoring counts files under src/.
* ZeroGrep packs src/ plus the 300 newest commits of the pinned history (its default, as in Pillar 2),
  warms the prefix cache once (reported separately as setup), then answers each request in one cached
  call. No Snap gate. RAG arms index the same src/ files; agents work in the full checkout (tests, docs
  and examples included).
* Every arm answers with the same files-only schema ({files: [{file, why}]}): Pillar 4 scores files,
  not line citations.
* Dev/test split: the first 4 changes (chronological, w01-w04) were run once as a pilot with a
  quote-per-file schema and a shorter instruction; that pilot led to the files-only schema and the
  instruction below, applied to every arm. Headline numbers are over the other 18 changes (split=test);
  dev results are reported separately.

Headline metrics, fixed before the run: share of changes with every file found, mean file recall,
precision among predicted src/ files, median seconds per answer, mean dollars per answer.

Usage: python -m benchmarks.pillar4_fresh_repo [--quick|--full] [--arms ...] [--effort low]
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import re
import statistics
import time
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    REPO_ROOT,
    Checkpoint,
    RepoPin,
    checkout,
    clean_commit_message,
    ensure_clone,
    envelope,
    git,
    log,
    mean,
    require_key,
    resolve,
    run_parallel,
    stat,
    strip_paths,
    tokens_of,
    write_result,
)
from benchmarks.pillar2_pr_localization import (
    ARMS,
    LSP_TOOLS,
    REPO_MAP_TOKENS,
    STRUCTURAL_TOOLS,
    TOOL_CHOICE_HINT,
)
from benchmarks.targets import P4_TARGETS
from zerogrep.config import SAVANT_MODEL
from zerogrep.packer.canonical import PackConfig

# v0.2 arms: one Locator run yields both rows (the Snap-only answer is the first stage of the deep one).
V2_ARMS = ("zerogrep_v2_fast", "zerogrep_v2")
ALL_ARMS = (*ARMS, *V2_ARMS)
# Arms whose seconds were measured with the thread-unsafe client timer of v0.1 (it under-reported every
# parallel single-call arm). They were re-run in full after the fix; the old records stay in the
# checkpoint under their old keys.
RERUN_REV = {"zerogrep": "r2", "rag_64k": "r2", "embed_rag": "r2"}

MCP_SDK = RepoPin("mcp-python-sdk", "https://github.com/modelcontextprotocol/python-sdk.git", "v2.1.0")
HOLDOUT_END = "51a5962b1e246802a2cca54e8fdf81799c2a30fb"  # main on 2026-12-12
SRC_ONLY = ("/*", "!/src/")
HISTORY_COMMITS = 300
N_DEV = 4  # w01-w04: pilot items used to choose the schema and instruction
MIN_SRC_FILES, MAX_SRC_FILES = 3, 12
QUICK_N = 4
CHORE = re.compile(r"\bbump\b|\bdeps?\b|dependabot|\block\b|^(ci|chore|build)(\(|:)|pre-commit|\brelease\b", re.I)
GENERIC_TOKENS = {"src", "mcp", "py", "init", "types", "the", "and", "for", "with", "tests", "test"}

INSTRUCTIONS = """Name the library source files under src/ that must be modified to implement the change request below. A change like this usually spans several files: the module that implements it and every module that has to change with it (callers, re-exports, settings, and both the client and the server side where relevant). List every such file, most important first, each with a one-line reason. Library source only - no tests, docs or examples. Never invent paths."""
RAG_ASK = ("List every file under src/ that must change: the module that implements it and every module that has to "
           "change with it. Library source only, each with a one-line reason.")
FILES_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["files"],
                "properties": {"files": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["file", "why"],
                    "properties": {"file": {"type": "string", "description": "Repository-relative path under src/."},
                                   "why": {"type": "string"}}}}}}


# --------------------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------------------
def build_items() -> list[dict[str, Any]]:
    repo = ensure_clone(MCP_SDK)
    pin_files = set(git(repo, "ls-tree", "-r", "--name-only", MCP_SDK.ref).split("\n"))
    log_out = git(repo, "log", "--no-merges", "--reverse", "--format=%x1e%H%x1f%s%x1f%b%x1f", "--name-status",
                  f"{MCP_SDK.ref}..{HOLDOUT_END}")
    items = []
    for rec in log_out.split("\x1e"):
        if not rec.strip():
            continue
        sha, subject, body, rest = (x for x in rec.split("\x1f")[:4])
        sha = sha.strip()
        if CHORE.search(subject):
            continue
        src = set()
        for line in rest.strip().splitlines():
            cols = line.split("\t")
            if len(cols) < 2 or cols[0][0] == "A":
                continue
            path = cols[1]  # for renames/copies the pre-image path is the one that exists at the pin
            if path.startswith("src/") and path.endswith(".py") and path in pin_files:
                src.add(path)
        if not MIN_SRC_FILES <= len(src) <= MAX_SRC_FILES:
            continue
        prompt = strip_paths(clean_commit_message(subject, body))
        ptoks = tokens_of(prompt)
        zk = [f for f in sorted(src) if (t := tokens_of(f) - GENERIC_TOKENS) and not (t & ptoks)]
        items.append({"id": f"w{len(items) + 1:02d}", "kind": "pr", "commit": sha, "subject": subject,
                      "split": "dev" if len(items) < N_DEV else "test",
                      "date": git(repo, "log", "-1", "--format=%ad", "--date=short", sha).strip(),
                      "prompt": prompt, "gt_files": sorted(src), "gt_source_files": sorted(src),
                      "zero_keyword_files": zk})
    return items


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------
def _norm(p: str) -> str:
    p = p.strip().strip("`").replace("\\", "/")
    for pre in ("./", "a/", "b/"):
        if p.startswith(pre):
            p = p[len(pre):]
    return re.sub(r":\d+(-\d+)?$", "", p)


def score(item: dict[str, Any], predicted: list[str]) -> dict[str, Any]:
    pred = {_norm(p) for p in predicted}
    pred_src = {p for p in pred if p.startswith("src/")}
    gt = set(item["gt_files"])
    hits = gt & pred_src
    recall = len(hits) / len(gt)
    precision = len(hits) / len(pred_src) if pred_src else 0.0
    zk = set(item["zero_keyword_files"])
    return {"predicted_src_files": sorted(pred_src), "hits": sorted(hits), "file_recall": round(recall, 4),
            "precision": round(precision, 4),
            "f1": round(2 * recall * precision / (recall + precision), 4) if recall + precision else 0.0,
            "all_found": gt <= pred_src,
            "zero_keyword_recall": round(len(zk & pred_src) / len(zk), 4) if zk else None}


def summarize(results: list[dict[str, Any]], setup: dict[str, Any],
              only: set[str] | None = None) -> dict[str, Any]:
    if only is not None:
        results = [r for r in results if r.get("item_id") in only]
    out: dict[str, Any] = {}
    for arm in [a for a in ALL_ARMS if any(r["arm"] == a for r in results)]:
        rs = [r for r in results if r["arm"] == arm and not r.get("fatal")]
        lat = [r["latency_s"] for r in rs if r.get("latency_s") is not None]
        out[arm] = {
            "n": len(rs), "errors": sum(1 for r in results if r["arm"] == arm and r.get("fatal")),
            "all_found_rate": stat([1.0 if r["all_found"] else 0.0 for r in rs]),
            "file_recall": stat([r["file_recall"] for r in rs]),
            "precision": stat([r["precision"] for r in rs]),
            "f1": stat([r["f1"] for r in rs]),
            "zero_keyword_recall": stat([r["zero_keyword_recall"] for r in rs if r["zero_keyword_recall"] is not None]),
            "median_latency_s": round(statistics.median(lat), 3) if lat else None,
            "mean_latency_s": round(mean(lat) or 0, 3),
            "mean_cost_usd": round(mean([r.get("cost_usd") for r in rs]) or 0, 6),
            "total_cost_usd": round(sum(r.get("cost_usd") or 0 for r in rs), 6),
            "mean_cached_pct": round(mean([r.get("cache_hit_pct") for r in rs]) or 0, 3),
            "mean_tool_calls": round(mean([r.get("agent_tool_calls") for r in rs]) or 0, 2)
            if any(r.get("agent_tool_calls") is not None for r in rs) else None,
            "setup": setup.get(arm),
        }
    return out


def harness_fingerprint(effort: str) -> str:
    from benchmarks.rg_agent import RepoTools, first_call_rule

    defs = RepoTools(REPO_ROOT).defs(["rg", "find_files", "read_file", *STRUCTURAL_TOOLS, *LSP_TOOLS])
    blob = json.dumps({"instructions": INSTRUCTIONS, "rag_ask": RAG_ASK, "schema": FILES_SCHEMA, "hint": TOOL_CHOICE_HINT, "arms": ARMS,
                       "effort": effort, "history": HISTORY_COMMITS, "map": REPO_MAP_TOKENS,
                       "rule": first_call_rule(["<arm tools>"]), "tools": [[d.name, d.description] for d in defs]},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:10]


@functools.cache
def locate_fingerprint() -> str:
    """Hash of the v0.2 locate code: a changed Locator never reuses an old v2 result."""
    import zerogrep.tools.locate as lo
    import zerogrep.tools.sweep as sw

    return hashlib.sha256(Path(lo.__file__).read_bytes() + Path(sw.__file__).read_bytes()).hexdigest()[:10]


def _ck_key(arm: str, item_id: str) -> str:
    if arm in V2_ARMS:
        return f"{arm}@{locate_fingerprint()}:{item_id}"
    return f"{arm}#{RERUN_REV[arm]}:{item_id}" if arm in RERUN_REV else f"{arm}:{item_id}"


def make_locator(wt: Path, savant: Any, snap: Any, effort: str) -> Any:
    """v0.2 Locator over the same src/ files every other arm is scored on (no git history needed)."""
    from zerogrep.tools.locate import Locator
    from zerogrep.tools.sweep import SnapSweeper

    cfg = PackConfig(root=wt, repo_name=MCP_SDK.name, max_commits=0, exclude_globs=SRC_ONLY)
    return Locator(cfg, SnapSweeper(snap), savant, effort=effort)


def zerogrep_v2(locator: Any, item: dict[str, Any], tag: str = "p4") -> dict[str, Any]:
    """One deep `locate` call. Returns the deep record with the Snap-only first stage under `fast`."""
    r = locator.locate(item["prompt"], deep=True, instructions=INSTRUCTIONS, schema=FILES_SCHEMA, refresh=True,
                       tag=f"{tag}:v2:{item['id']}")
    t = r.timings
    fast_s = t.get("scan_s", 0) + t.get("skeleton_sweep_s", 0) + t.get("lens_s", 0)
    shared = {"item_id": item["id"], "files_swept": r.files_total, "snap_calls": r.snap.snap_calls,
              "snap_questions": r.snap.questions, "snap_cost_usd": round(r.snap.cost_usd, 6),
              "timings": {k: round(v, 3) for k, v in t.items()}, "snap_errors": r.snap.errors[:3]}
    return {**shared, "predicted_files": r.paths, "error": r.error,
            "prompt_tokens": r.savant.get("prompt_tokens"), "cached_tokens": r.savant.get("cached_tokens"),
            "reasoning_tokens": r.savant.get("reasoning_tokens"), "read_cut_off": r.savant.get("cut_off", 0),
            "latency_s": round(r.latency_s, 3), "cost_usd": round(r.cost_usd, 6),
            "fast": {**shared, "predicted_files": [f.path for f in r.files if "snap" in f.source],
                     "latency_s": round(fast_s, 3), "cost_usd": round(r.snap.cost_usd, 6)}}


# --------------------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------------------
def _setup(arms: Any, arm: str) -> dict[str, Any]:
    """One-time per-arm setup, timed and (for ZeroGrep) costed: index builds, the prefix-cache warm-up."""
    t0 = time.perf_counter()
    info: dict[str, Any] = {}
    if arm == "rag_64k":
        from benchmarks.rag_baseline import HybridRAG

        arms._rag = HybridRAG.from_config(arms.cfg)
        info["what"] = "BM25 + TF-IDF index"
    elif arm == "embed_rag":
        from benchmarks.code_intel import EmbedRAG

        arms._embed = EmbedRAG.from_config(arms.cfg, CACHE_DIR / "embeddings")
        info["what"] = "bge-small embeddings (cached on disk after the first build)"
    elif arm == "repomap_agent":
        from benchmarks.code_intel import RepoMap

        arms._map = RepoMap(arms.primary, arms.extras)
        info["what"] = "reference graph"
    elif arm == "zerogrep":
        from zerogrep.cache.delta_tail import RepoRAMSession

        arms._session = RepoRAMSession.create(arms.cfg, CACHE_DIR / arms.state_dir, persist=False)
        msgs = arms._session.build_messages("<query>warm-up: reply {\"ok\": true}</query>")
        res = arms.savant.complete(msgs, schema=("ack", {"type": "object", "properties": {"ok": {"type": "boolean"}},
                                                         "required": ["ok"], "additionalProperties": False}),
                                   reasoning_effort="low", tag=f"{arms.tag}:zerogrep:warm")
        info.update({"what": "pack + one uncached warm-up call", "prompt_tokens": res.usage.prompt_tokens,
                     "cached_tokens": res.usage.cached_tokens, "warm_call_latency_s": round(res.latency_s, 3),
                     "cost_usd": round(res.cost_usd, 6), "base_sha256": arms._session.base_sha256,
                     "base_tokens_est": arms._session.base_tokens})
    elif arm == "lsp_agent":
        info["what"] = "jedi project + definition index (built on first use per worker)"
    info["setup_s"] = round(time.perf_counter() - t0, 3)
    return info


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--quick", action="store_true", help=f"first {QUICK_N} changes")
    g.add_argument("--full", action="store_true")
    ap.add_argument("--arms", default=",".join(ALL_ARMS))
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--offline", action="store_true", help="build and write the dataset only")
    args = ap.parse_args(argv)
    mode = "quick" if args.quick else "full"
    items = build_items()
    if args.quick:
        items = items[:QUICK_N]
    log(f"{len(items)} held-out wide changes; {sum(len(i['gt_files']) for i in items)} source files to find, "
        f"{sum(len(i['zero_keyword_files']) for i in items)} share no word with their request")
    wt = checkout(MCP_SDK, label="pin")
    repo = ensure_clone(MCP_SDK)
    corpus = {"repos": [{"name": MCP_SDK.name, "url": MCP_SDK.url, "ref": MCP_SDK.ref, "commit": resolve(wt, "HEAD")}],
              "holdout_range": f"{MCP_SDK.ref}..{HOLDOUT_END[:12]}",
              "holdout_end_date": git(repo, "log", "-1", "--format=%ad", "--date=short", HOLDOUT_END).strip(),
              "zerogrep_scope": f"src/ + {HISTORY_COMMITS} newest commits of pinned history", "rag_scope": "src/",
              "agent_scope": "full checkout at the pin"}
    config = {"model": SAVANT_MODEL, "reasoning_effort": args.effort, "workers_per_arm": args.workers,
              "rag_context_tokens": 64_000, "agent_max_search_turns": 8, "agent_context_tokens": 64_000,
              "repo_map_tokens": REPO_MAP_TOKENS, "snap_gate": False,
              "selection": f"{MIN_SRC_FILES}-{MAX_SRC_FILES} pinned src/*.py files modified; chores excluded; no sampling",
              "dev_items": N_DEV, "schema": "files-only",
              "harness_fingerprint": harness_fingerprint(args.effort), "locate_fingerprint": locate_fingerprint(),
              "rerun_after_timer_fix": sorted(RERUN_REV), "v2_targets": P4_TARGETS,
              "v2": "zerogrep_v2 = Snap skeleton sweep + full-text lenses + one focused Savant read (union); "
                    "zerogrep_v2_fast = its Snap-only first stage. Cutoffs set on dev items only."}
    live = require_key() and not args.offline
    data = envelope(4, "measured" if live else "offline_only", mode, corpus, config)
    data["items"] = items
    if not live:
        write_result("pillar4_fresh_repo.json", data)
        log("wrote dataset only (offline)")
        return
    from benchmarks.pillar2_pr_localization import Arms

    cfg = PackConfig(root=wt, repo_name=MCP_SDK.name, max_commits=HISTORY_COMMITS, exclude_globs=SRC_ONLY)
    arms = Arms(args.effort, wt, {}, use_snap=False, cfg=cfg, instructions=INSTRUCTIONS, rag_ask=RAG_ASK,
                schema=FILES_SCHEMA,
                ledger_name="pillar4.jsonl", tag="p4", state_dir="p4_state")
    ck = Checkpoint(f"pillar4_{mode}_{config['harness_fingerprint']}", resume=args.resume)
    results: list[dict[str, Any]] = []
    setup: dict[str, Any] = {}
    batch: dict[str, float] = {}
    locator = None
    for arm in [a for a in args.arms.split(",") if a in ALL_ARMS and a != "zerogrep_v2_fast"]:
        v2 = arm == "zerogrep_v2"
        setup_key = f"setup:{arm}" + (f"#{RERUN_REV[arm]}" if arm in RERUN_REV else "")
        prior = ck.get(setup_key)
        if any(ck.get(_ck_key(arm, i["id"])) is None for i in items):
            if v2:
                from zerogrep.clients.snap import SnapClient

                locator = make_locator(wt, arms.savant, SnapClient(ledger=arms.ledger, timeout_s=180), args.effort)
                fresh = {"what": "none: the tree is re-scanned and outlined inside every call", "setup_s": 0.0}
            else:
                fresh = _setup(arms, arm)  # needed in-process even when resuming
            if prior is None:
                ck.put(setup_key, fresh)
                if v2:
                    ck.put("setup:zerogrep_v2_fast", fresh)
        setup[arm] = prior or ck.get(setup_key)  # report the first measured setup
        log(f"{arm}: setup {setup[arm]}")
        fn = functools.partial(zerogrep_v2, locator) if v2 else getattr(arms, arm)
        drop = ("file_recall", "full_set_recall", "zero_keyword_recall", "raw", "hits", "predicted_files",
                "abstained_gated", "abstained_raw", "sufficient_evidence", "snap_relevance")

        def run_one(item: dict[str, Any], arm: str = arm, fn: Any = fn, drop: tuple[str, ...] = drop) -> dict[str, Any]:
            key = _ck_key(arm, item["id"])
            if (hit := ck.get(key)) is not None:
                return hit
            try:
                raw = fn(item)
                fast = raw.pop("fast", None)
                rec = {"arm": arm, **{k: v for k, v in raw.items() if k not in drop}}
                rec.update(score(item, raw.get("predicted_files") or []))
                if fast is not None:  # the Snap-only first stage is the `zerogrep_v2_fast` arm
                    frec = {"arm": "zerogrep_v2_fast", **{k: v for k, v in fast.items() if k not in drop}}
                    frec.update(score(item, fast["predicted_files"]))
                    ck.put(_ck_key("zerogrep_v2_fast", item["id"]), frec)
                    log(f"zerogrep_v2_fast {item['id']}: recall={frec['file_recall']} all={frec['all_found']} "
                        f"t={frec['latency_s']}s ${frec['cost_usd']}")
            except Exception as e:
                rec = {"arm": arm, "item_id": item["id"], "fatal": True, "error": f"{type(e).__name__}: {e}"[:500]}
            ck.put(key, rec)
            log(f"{arm} {item['id']}: recall={rec.get('file_recall')} all={rec.get('all_found')} "
                f"t={rec.get('latency_s')}s ${rec.get('cost_usd')} err={rec.get('error')}")
            return rec

        t0 = time.perf_counter()
        # a v0.2 call fans out to 16 parallel Snap requests on its own, so changes run one after another
        results += run_parallel(run_one, items, 1 if v2 else args.workers)
        batch[arm] = round(time.perf_counter() - t0, 1)
    # arms not run in this invocation are merged in from the checkpoint
    seen = {(r["arm"], r.get("item_id")) for r in results}
    for arm in ALL_ARMS:
        for it in items:
            hit = ck.get(_ck_key(arm, it["id"]))
            if hit is not None and (arm, it["id"]) not in seen:
                results.append(hit)
        skey = f"setup:{arm}" + (f"#{RERUN_REV[arm]}" if arm in RERUN_REV else "")
        if arm not in setup and ck.get(skey) is not None:
            setup[arm] = ck.get(skey)
    results.sort(key=lambda r: (ALL_ARMS.index(r["arm"]), str(r.get("item_id"))))
    data["results"] = results
    data["setup"] = setup
    data["batch_wall_s_this_invocation"] = batch
    test_ids = {i["id"] for i in items if i["split"] == "test"}
    dev_ids = {i["id"] for i in items if i["split"] == "dev"}
    data["summary"] = summarize(results, setup, test_ids) if test_ids else summarize(results, setup)
    data["summary_scope"] = "test split" if test_ids else "all items"
    data["summary_dev"] = summarize(results, setup, dev_ids) if dev_ids else {}
    data["summary_all"] = summarize(results, setup)
    # The arms re-run after the timer fix: their first runs stay in the checkpoint and are reported next to the
    # re-runs, because the same arm on the same items did not score the same twice.
    first = [hit for arm in RERUN_REV for it in items if (hit := ck.get(f"{arm}:{it['id']}")) is not None]
    if first:
        data["first_run"] = {"summary": summarize(first, {}, test_ids or None),
                             "note": "First runs of the arms in config.rerun_after_timer_fix. Their seconds are "
                                     "wrong (the timer bug); recall, precision and cost are as measured."}
    if any(r.get("fatal") for r in results):
        data["status"] = "partial"
    write_result(f"pillar4_fresh_repo{'_quick' if args.quick else ''}.json", data)
    log(f"wrote results/pillar4_fresh_repo{'_quick' if args.quick else ''}.json")


if __name__ == "__main__":
    main()
