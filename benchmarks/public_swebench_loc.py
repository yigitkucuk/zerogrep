"""Public benchmark - SWE-bench Lite file localization: given the issue text, which file does the fix edit?

Data      princeton-nlp/SWE-bench_Lite on Hugging Face: `dev` (23 issues, 6 repositories) and `test`
          (300 issues, 12 repositories). Every gold patch in Lite edits exactly one file, always a .py file.
          Only `dev` was used while building this; `test` is scored once.
Task      The issue text, verbatim (cut at ISSUE_MAX_CHARS), wrapped in TASK_TEMPLATE. No hints, no patch.
Corpus    The repository at the issue's `base_commit`, read straight from git objects - nothing is checked
          out and no repository code is ever executed. Candidates are every .py file that is not a test
          file by the path rule in `is_test_path` (fixed before any run) and not larger than 1 MB. A gold
          file the rule excluded would count as a miss; on Lite it excludes none.
Arms      bm25             BM25 over file bodies (zerogrep.index.lexical): local, no model at all
          zerogrep_locate  `locate` in fast mode: Snap scores every file's outline, the leaders plus the
                           lexically nominated files are re-judged on full text. No Savant call.
          zerogrep_routed  the same query sent through the router first (one more Snap call); a query the
                           router does not send to `locate` counts as a miss. Route decisions are stored
                           under the router's own fingerprint, so a router change re-runs only this step.
Metric    Acc@k for k in 1, 3, 5, 10: the gold file is among the first k ranked files. MRR over the top 10.
Order     Instances run in a fixed seeded shuffle, so a completed prefix is an unbiased sample of the split.

Usage:
  python -m benchmarks.public_swebench_loc --split dev
  python -m benchmarks.public_swebench_loc --split test [--limit N] [--workers 3]
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import random
import re
import statistics as st
import subprocess
import threading
import time
import warnings
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from typing import Any

from benchmarks.common import CACHE_DIR, REPO_ROOT, Checkpoint, envelope, log, require_key, write_result

DATASET = "princeton-nlp/SWE-bench_Lite"
DATA_DIR = CACHE_DIR / "swebench"
REPOS_DIR = DATA_DIR / "repos"
ISSUE_MAX_CHARS = 12_000
MAX_FILE_BYTES = 1_000_000
KS = (1, 3, 5, 10)
ARMS = ("bm25", "zerogrep_locate", "zerogrep_routed")
SHUFFLE_SEED = 0
TASK_TEMPLATE = ("Resolve the GitHub issue below in the `{repo}` repository by editing its library source code "
                 "(not its tests).\n\n<issue>\n{issue}\n</issue>")


def is_test_path(path: str) -> bool:
    """A test file: any directory named tests/test/testing, or a test_*.py / *_test.py / conftest.py file."""
    pp = PurePosixPath(path)
    name = pp.name.lower()
    return (any(part.lower() in ("tests", "test", "testing") for part in pp.parts[:-1])
            or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py")


def gold_files(patch: str) -> list[str]:
    return re.findall(r"^diff --git a/(\S+) b/", patch, re.M)


def edits_existing_function(item: dict[str, Any], corpus: GitCorpus) -> bool:
    """Does the gold patch change or insert a line inside a function that exists at `base_commit`?

    Published tables for this benchmark (LocAgent, arXiv 2503.09089; SweRank, arXiv 2505.07849) score the 274
    of 300 issues for which this holds. The rule below reproduces that count; the lists were not compared."""
    from zerogrep.index.skeleton import outline_file

    spans: dict[str, tuple[set[int], set[int]]] = {}  # file -> (removed old lines, old line before an insertion)
    cur: tuple[set[int], set[int]] | None = None
    old = 0
    for line in item["patch"].split("\n"):
        if m := re.match(r"^diff --git a/(\S+) b/", line):
            cur = spans.setdefault(m.group(1), (set(), set()))
        elif m := re.match(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", line):
            old = int(m.group(1))
        elif cur is None or line.startswith(("---", "+++")):
            continue
        elif line.startswith("-"):
            cur[0].add(old)
            old += 1
        elif line.startswith("+"):
            cur[1].add(old - 1)
        else:
            old += 1
    for path, (removed, inserted) in spans.items():
        try:
            text = corpus._git("show", f"{item['base_commit']}:{path}").decode("utf-8", "replace")
        except subprocess.CalledProcessError:
            continue  # the patch creates this file
        for u in outline_file(path, text).functions:
            if any(u.start <= n <= u.end for n in removed) or any(u.start <= n < u.end for n in inserted):
                return True
    return False


def load_split(split: str) -> list[dict[str, Any]]:
    path = DATA_DIR / f"lite_{split}.json"
    if not path.is_file():
        raise SystemExit(f"{path} is missing: fetch the {DATASET} rows first (see docs/PUBLIC_BENCHMARKS.md)")
    items = json.loads(path.read_text())
    random.Random(SHUFFLE_SEED).shuffle(items)
    return items


@functools.cache
def harness_fingerprint() -> str:
    """Hash of everything a run depends on besides the data: the locate code, the task text, the candidate rule."""
    h = hashlib.sha256()
    for rel in ("zerogrep/tools/locate.py", "zerogrep/tools/sweep.py", "zerogrep/index/lexical.py",
                "zerogrep/index/skeleton.py"):
        h.update((REPO_ROOT / rel).read_bytes())
    h.update(json.dumps([TASK_TEMPLATE, ISSUE_MAX_CHARS, MAX_FILE_BYTES, SHUFFLE_SEED, "test-rule-v1"]).encode())
    return h.hexdigest()[:10]


@functools.cache
def router_fingerprint() -> str:
    return hashlib.sha256((REPO_ROOT / "zerogrep/verify/adjudicator.py").read_bytes()).hexdigest()[:10]


# --------------------------------------------------------------------------------------
# Reading a repository at a commit without a checkout
# --------------------------------------------------------------------------------------
class GitCorpus:
    """Reads candidate files of a bare clone at any commit; blobs, outlines and term counts are cached by blob id."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.git_dir = REPOS_DIR / (repo.replace("/", "__") + ".git")
        if not self.git_dir.is_dir():
            raise SystemExit(f"{self.git_dir} is missing: clone {repo} first (see docs/PUBLIC_BENCHMARKS.md)")
        self._text: dict[str, str] = {}
        self._outline: dict[tuple[str, str], Any] = {}
        self._counts: dict[tuple[str, str], Counter[str]] = {}
        self._lock = threading.Lock()

    def _git(self, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(["git", "--git-dir", str(self.git_dir), *args], input=data, capture_output=True,
                              check=True, timeout=600).stdout

    def listing(self, commit: str) -> dict[str, str]:
        """{path: blob id} of every candidate file at `commit`."""
        out: dict[str, str] = {}
        for entry in self._git("ls-tree", "-r", "-l", "-z", commit).split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha, size = meta.split()
            path = raw.decode("utf-8", "replace")
            if kind != b"blob" or mode == b"120000" or not path.endswith(".py") or is_test_path(path):
                continue
            if size == b"-" or int(size) > MAX_FILE_BYTES:
                continue
            out[path] = sha.decode()
        return out

    def view(self, commit: str) -> Any:
        from zerogrep.index.lexical import LexicalIndex, term_counts
        from zerogrep.index.skeleton import outline_file
        from zerogrep.tools.locate import RepoView

        t0 = time.perf_counter()
        with self._lock:  # one reader per repository at a time: the caches are shared
            listing = self.listing(commit)
            missing = sorted({sha for sha in listing.values() if sha not in self._text})
            if missing:
                raw = self._git("cat-file", "--batch", data=("\n".join(missing) + "\n").encode())
                pos = 0
                for sha in missing:
                    end = raw.index(b"\n", pos)
                    header = raw[pos:end].split()
                    size = int(header[2])
                    self._text[sha] = raw[end + 1:end + 1 + size].decode("utf-8", "replace")
                    pos = end + 1 + size + 1
            files = {p: self._text[sha] for p, sha in listing.items()}
            outlines, counts = {}, {}
            for p in sorted(files):
                key = (listing[p], p)
                if key not in self._outline:
                    self._outline[key] = outline_file(p, files[p])
                    self._counts[key] = term_counts(p, files[p])
                outlines[p], counts[p] = self._outline[key], self._counts[key]
            view = RepoView(files, outlines)
            view._lexical = LexicalIndex.build(files, counts)
        view.scan_s = time.perf_counter() - t0
        return view


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------
def score(ranked: list[str], gold: list[str]) -> dict[str, Any]:
    """All gold files within the first k (Lite has one gold file, so this is plain top-k accuracy)."""
    pos = [ranked.index(g) + 1 if g in ranked else None for g in gold]
    worst = max(pos, key=lambda x: x or 10**9) if pos and all(pos) else None
    out: dict[str, Any] = {f"acc@{k}": bool(worst and worst <= k) for k in KS}
    out["rank"] = worst
    out["rr"] = round(1.0 / worst, 4) if worst and worst <= max(KS) else 0.0
    return out


def summarize(runs: list[dict[str, Any]], arms: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm in arms:
        rs = [r for r in runs if r["arm"] == arm]
        if not rs:
            continue
        ok = [r for r in rs if not r.get("error")]
        row: dict[str, Any] = {"n": len(rs), "errors": len(rs) - len(ok)}
        for k in KS:
            row[f"acc@{k}"] = round(sum(1 for r in rs if r.get(f"acc@{k}")) / len(rs), 4)
        row["mrr@10"] = round(sum(r.get("rr", 0.0) for r in rs) / len(rs), 4)
        row["median_latency_s"] = round(st.median(r["latency_s"] for r in rs), 3)
        row["mean_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs) / len(rs), 6)
        row["total_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs), 4)
        row["mean_candidate_files"] = round(st.mean(r["files_total"] for r in rs), 1)
        if any(r.get("snap_input_tokens") for r in rs):  # what Snap read so that the agent did not have to
            row["mean_snap_input_tokens"] = int(st.mean(r.get("snap_input_tokens") or 0 for r in rs))
        if arm == "zerogrep_routed":
            row["routed_to_locate"] = round(sum(1 for r in rs if r.get("route") == "locate") / len(rs), 4)
            row["routes"] = dict(Counter(r.get("route") for r in rs))
        by_repo: dict[str, list[dict[str, Any]]] = {}
        for r in rs:
            by_repo.setdefault(r["repo"], []).append(r)
        row["by_repo"] = {repo: {"n": len(v), "acc@1": round(sum(1 for r in v if r.get("acc@1")) / len(v), 4),
                                 "acc@5": round(sum(1 for r in v if r.get("acc@5")) / len(v), 4)}
                          for repo, v in sorted(by_repo.items())}
        out[arm] = row
    return out


# --------------------------------------------------------------------------------------
# One instance
# --------------------------------------------------------------------------------------
def task_text(item: dict[str, Any]) -> str:
    issue = item["problem_statement"]
    if len(issue) > ISSUE_MAX_CHARS:
        issue = issue[:ISSUE_MAX_CHARS] + "\n… (issue text cut here)"
    return TASK_TEMPLATE.format(repo=item["repo"], issue=issue)


def run_instance(item: dict[str, Any], corpus: GitCorpus, arms: list[str], sweeper: Any,
                 hybrid: bool) -> list[dict[str, Any]]:
    from zerogrep.packer.canonical import PackConfig
    from zerogrep.tools.locate import Locator

    gold = gold_files(item["patch"])
    task = task_text(item)
    view = corpus.view(item["base_commit"])
    base = {"instance_id": item["instance_id"], "repo": item["repo"], "gold": gold,
            "gold_is_candidate": all(g in view.files for g in gold), "files_total": len(view.files),
            "scan_s": round(view.scan_s, 3)}
    out: list[dict[str, Any]] = []
    if "bm25" in arms:
        t0 = time.perf_counter()
        ranked = [p for p, _ in view.lexical.rank(task, max(KS))]
        out.append({**base, "arm": "bm25", "ranked": ranked, **score(ranked, gold),
                    "latency_s": round(time.perf_counter() - t0, 4), "cost_usd": 0.0, "error": None})
    if "zerogrep_locate" in arms:
        locator = Locator(PackConfig(root=REPO_ROOT, repo_name=item["repo"]), sweeper, None, hybrid=hybrid)
        locator.focus._view = view
        res = locator.locate(task, deep=False, refresh=False, tag=f"swe:{item['instance_id']}")
        ranked = [p for p, _ in res.candidates][: max(KS)]
        out.append({**base, "arm": "zerogrep_locate", "ranked": ranked, **score(ranked, gold),
                   "selected": res.paths, "latency_s": round(res.latency_s, 3), "cost_usd": round(res.cost_usd, 6),
                   "snap_calls": res.snap.snap_calls, "snap_input_tokens": res.snap.input_tokens,
                   "timings": {k: round(v, 3) for k, v in res.timings.items()},
                   "nominated_by": {f.path: list(f.nominated_by) for f in res.files},
                   "candidate_scores": [[p, round(v, 4)] for p, v in res.candidates[: max(KS)]],
                   "error": res.error or ("; ".join(res.snap.errors[:2]) or None)})
    return out


def routed_record(loc_rec: dict[str, Any], route: dict[str, Any]) -> dict[str, Any]:
    """The routed arm: the locate answer if the router chose `locate`, otherwise a miss."""
    miss = {f"acc@{k}": False for k in KS} | {"rank": None, "rr": 0.0}
    return {**loc_rec, **({} if route["route"] == "locate" else miss), "arm": "zerogrep_routed",
            "route": route["route"], "route_confidence": route["confidence"], "route_reason": route["reason"],
            "route_used_model": route["used_snap"],
            "latency_s": round(loc_rec["latency_s"] + route["latency_s"], 3)}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev", choices=["dev", "bigdev", "test"],
                    help="bigdev: single-file issues from full SWE-bench that are NOT in Lite (large repositories)")
    ap.add_argument("--limit", type=int, default=0, help="first N instances of the fixed shuffled order")
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--workers", type=int, default=3, help="instances in flight (Snap allows 6M input tokens/min)")
    ap.add_argument("--no-hybrid", action="store_true", help="ablation: skeleton leaders only, no lexical nominees")
    ap.add_argument("--reroute-only", action="store_true",
                    help="re-run ONLY zerogrep_routed over the stored public_swebench_lite.json (keeps stored bm25/locate)")
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tag", default="", help="free-form label (shows up in the process list)")
    args = ap.parse_args(argv)

    warnings.filterwarnings("ignore", category=SyntaxWarning)  # raised while outlining old repository code
    arms = [a for a in args.arms.split(",") if a in ARMS]
    items = load_split(args.split)
    if args.limit:
        items = items[: args.limit]
    require_key()
    from zerogrep.clients.snap import SnapClient
    from zerogrep.config import SNAP_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.sweep import SnapSweeper
    from zerogrep.verify.adjudicator import Adjudicator

    if args.reroute_only:
        from benchmarks.common import RESULTS_DIR

        stored_path = RESULTS_DIR / "public_swebench_lite.json"
        stored = json.loads(stored_path.read_text())
        by_iid = {r["instance_id"]: r for r in stored["runs"] if r["arm"] == "zerogrep_locate"}
        keep_runs = [r for r in stored["runs"] if r["arm"] != "zerogrep_routed"]
        ledger = Ledger(CACHE_DIR / "ledgers" / "public_swebench.jsonl")
        adjudicator = Adjudicator(SnapClient(Settings.from_env(REPO_ROOT), ledger=ledger))
        ck = Checkpoint(f"swebench_lite_reroute_{router_fingerprint()}", resume=args.resume)

        def reroute_one(item: dict[str, Any]) -> dict[str, Any]:
            iid = item["instance_id"]
            rkey = f"route@{router_fingerprint()}:{iid}"
            route = ck.get(rkey)
            if route is None:
                r = adjudicator.route_query(task_text(item), item["repo"])
                route = {"route": r.route, "confidence": r.confidence, "reason": r.reason,
                         "used_snap": r.used_snap, "latency_s": r.latency_s, "probabilities": r.probabilities}
                if r.used_snap or r.route != "savant_ram":
                    ck.put(rkey, route)
            return routed_record(by_iid[iid], route)

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            routed_runs = list(ex.map(reroute_one, items))
        all_runs = sorted(keep_runs + routed_runs, key=lambda r: (r["arm"], r["instance_id"]))
        all_arms = list(ARMS)
        summary = summarize(all_runs, all_arms)
        corpora = {repo: GitCorpus(repo) for repo in sorted({i["repo"] for i in items})}
        subset = {i["instance_id"] for i in items if edits_existing_function(i, corpora[i["repo"]])}
        for arm, row in summarize([r for r in all_runs if r["instance_id"] in subset], all_arms).items():
            summary[arm]["patch_edits_existing_function"] = {k: v for k, v in row.items() if k != "by_repo"}
        stored["config"]["router_fingerprint"] = router_fingerprint()
        stored["summary"] = summary
        stored["runs"] = all_runs
        stored["status"] = "measured"
        write_result("public_swebench_lite.json", stored)
        row = summary["zerogrep_routed"]
        log(f"rerouted {len(routed_runs)} issues: acc@1={row['acc@1']} acc@5={row['acc@5']} "
            f"routed_to_locate={row['routed_to_locate']} routes={row['routes']}")
        return

    ledger = Ledger(CACHE_DIR / "ledgers" / "public_swebench.jsonl")
    snap = SnapClient(Settings.from_env(REPO_ROOT), ledger=ledger)
    sweeper, adjudicator = SnapSweeper(snap), Adjudicator(snap)
    variant = "nohybrid" if args.no_hybrid else "hybrid"
    ck = Checkpoint(f"swebench_lite_{args.split}_{variant}_{harness_fingerprint()}", resume=args.resume)
    corpora = {repo: GitCorpus(repo) for repo in sorted({i["repo"] for i in items})}
    runs: list[dict[str, Any]] = []
    lock = threading.Lock()

    def one(item: dict[str, Any]) -> None:
        base_arms = [a for a in arms if a != "zerogrep_routed"]
        if "zerogrep_routed" in arms and "zerogrep_locate" not in base_arms:
            base_arms.append("zerogrep_locate")
        todo = [a for a in base_arms if ck.get(f"{a}:{item['instance_id']}") is None]
        got = [ck.get(f"{a}:{item['instance_id']}") for a in base_arms if a not in todo]
        if todo:
            try:
                fresh = run_instance(item, corpora[item["repo"]], todo, sweeper, not args.no_hybrid)
            except Exception as e:  # recorded as a miss, never dropped
                fresh = [{"instance_id": item["instance_id"], "repo": item["repo"], "arm": a,
                          "gold": gold_files(item["patch"]), "ranked": [], **score([], gold_files(item["patch"])),
                          "files_total": 0, "latency_s": 0.0, "cost_usd": 0.0,
                          "error": f"harness: {type(e).__name__}: {e}"[:300]} for a in todo]
            for rec in fresh:
                if rec["arm"] in todo:
                    if not rec.get("error"):  # a failed run is reported as a miss now and retried on --resume
                        ck.put(f"{rec['arm']}:{item['instance_id']}", rec)
                    got.append(rec)
                    if rec["arm"] != "bm25":
                        log(f"{rec['arm']} {item['instance_id']}: rank={rec['rank']} files={rec['files_total']} "
                            f"t={rec['latency_s']}s ${rec['cost_usd']} route={rec.get('route')} err={rec.get('error')}")
        if "zerogrep_routed" in arms:
            loc_rec = next((r for r in got if r and r["arm"] == "zerogrep_locate"), None)
            rkey = f"route@{router_fingerprint()}:{item['instance_id']}"
            route = ck.get(rkey)
            if route is None:
                r = adjudicator.route_query(task_text(item), item["repo"])
                route = {"route": r.route, "confidence": r.confidence, "reason": r.reason,
                         "used_snap": r.used_snap, "latency_s": r.latency_s, "probabilities": r.probabilities}
                if r.used_snap or r.route != "savant_ram":  # a router API failure falls back to savant_ram: retry it
                    ck.put(rkey, route)
            if loc_rec is not None:
                got.append(routed_record(loc_rec, route))
        with lock:
            runs.extend(r for r in got if r and r["arm"] in arms)

    log(f"{args.split}: {len(items)} instances, arms {arms}, {variant}, fingerprint {harness_fingerprint()}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, items))
    summary = summarize(runs, arms)
    if args.split == "test":  # the subset the published tables score, next to all 300
        subset = {i["instance_id"] for i in items if edits_existing_function(i, corpora[i["repo"]])}
        for arm, row in summarize([r for r in runs if r["instance_id"] in subset], arms).items():
            summary[arm]["patch_edits_existing_function"] = {k: v for k, v in row.items() if k != "by_repo"}
    complete = len(runs) == len(items) * len(arms) and not any(r.get("error") for r in runs)
    config = {"dataset": DATASET, "split": args.split, "instances": len(items), "limit": args.limit or None,
              "arms": arms, "variant": variant, "harness_fingerprint": harness_fingerprint(),
              "router_fingerprint": router_fingerprint(),
              "task_template": TASK_TEMPLATE, "issue_max_chars": ISSUE_MAX_CHARS, "ks": list(KS),
              "candidate_rule": "every .py file at base_commit that is not a test file (is_test_path) and <= 1 MB",
              "instances_in_flight": args.workers, "shuffle_seed": SHUFFLE_SEED, "snap_model": SNAP_MODEL}
    data = envelope("public_swebench_lite", "measured" if complete else "partial", args.split,
                    {"repos": sorted(corpora)}, config)
    data.update({"summary": summary, "runs": sorted(runs, key=lambda r: (r["arm"], r["instance_id"])),
                 "ledger": str(ledger.path)})
    name = "public_swebench_lite.json" if args.split == "test" else f"public_swebench_lite_{args.split}.json"
    if args.split != "test" or args.no_hybrid:  # dev and ablation runs never overwrite the published file
        out = CACHE_DIR / "scratch" / (name if not args.no_hybrid else name.replace(".json", "_nohybrid.json"))
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")
    else:
        write_result(name, data)
        log(f"wrote results/{name} ({data['status']})")
    for arm, row in summary.items():
        log(f"  {arm}: " + " ".join(f"acc@{k}={row[f'acc@{k}']}" for k in KS) + f" mrr={row['mrr@10']} "
            f"median={row['median_latency_s']}s mean=${row['mean_cost_usd']} errors={row['errors']}"
            + (f" routed_to_locate={row['routed_to_locate']}" if "routed_to_locate" in row else ""))


if __name__ == "__main__":
    main()
