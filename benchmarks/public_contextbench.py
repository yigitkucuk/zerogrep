"""Public benchmark - ContextBench (arXiv 2602.05892): given an issue, which files hold the context to resolve it?

Data      Contextbench/ContextBench on Hugging Face. `test` is its 500-task `contextbench_verified` config
          (58 repositories, 8 languages: Python 266, TypeScript 66, JavaScript 60, Go 40, C 23, Rust 20,
          Java 15, C++ 10). `dev` is 30 tasks drawn (seed 7) from the 636 tasks of the full set that are NOT
          among those 500; every choice was made on `dev`, and `test` is scored once.
Gold      `gold_context`: human-annotated {file, start_line, end_line} spans. This harness scores FILES: the
          gold set is the distinct files of those spans. Block- and line-level scores are not measured,
          because `locate` in fast mode returns files, not spans.
Task      The issue text, verbatim (cut at ISSUE_MAX_CHARS), wrapped in TASK_TEMPLATE. No hints, no patch.
Corpus    The repository at `base_commit`, read straight from git objects of a shallow bare clone - nothing is
          checked out and no repository code is ever executed. Candidates are exactly the files ZeroGrep
          itself would index: its own path rules (zerogrep.packer.secrets.skip_reason_for_path) and content
          rules (decode_text: text, at most 1 MiB, not minified). Tests, docs and config files are candidates,
          as they are for the product. A gold file those rules exclude counts as not found.
Arms      bm25             BM25 over file bodies, the first RETURN_K files: local, no model at all
          zerogrep_locate  the product's `locate` in fast mode (Snap only, no Savant call), behind the product's
                           large-repository gate (zerogrep.tools.scale.narrow_view). Its answer is the file
                           list it returns to an agent; `ranked` is its full ranked candidate list.
Metric    Per task, then averaged over tasks (macro), as ContextBench reports them:
            recall = |returned and gold| / |gold|   precision = |returned and gold| / |returned|   F1 of the two
          Also recall@5 / recall@10 over the ranked list and hit@1 (the first file is a gold file).
Order     Tasks run in a fixed seeded shuffle, so a completed prefix is an unbiased sample of the split.

Usage:
  python -m benchmarks.public_contextbench --split dev
  python -m benchmarks.public_contextbench --split test [--limit N] [--workers 2]
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import random
import re
import statistics as st
import subprocess
import threading
import time
import warnings
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from benchmarks.common import CACHE_DIR, REPO_ROOT, Checkpoint, envelope, log, require_key, write_result

DATASET = "Contextbench/ContextBench"
DATA_DIR = CACHE_DIR / "contextbench"
REPO_DIRS = (DATA_DIR / "repos", CACHE_DIR / "swebench" / "repos")
ISSUE_MAX_CHARS = 12_000
RETURN_K = 5
ARMS = ("bm25", "zerogrep_locate")
SHUFFLE_SEED = 0
TASK_TEMPLATE = "Resolve the GitHub issue below in the `{repo}` repository.\n\n<issue>\n{issue}\n</issue>"
_GIT_ENV = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}  # a run never downloads anything
_WORKSPACE = re.compile(r"^/workspace/[^/]+/")


def repo_slug(repo_url: str) -> str:
    owner, name = repo_url.removesuffix(".git").rstrip("/").split("/")[-2:]
    return f"{owner}__{name}"


def load_split(split: str) -> list[dict[str, Any]]:
    path = DATA_DIR / ("verified500.json" if split == "test" else "dev30.json")
    if not path.is_file():
        raise SystemExit(f"{path} is missing: fetch the {DATASET} rows first (see docs/PUBLIC_BENCHMARKS.md)")
    items = sorted(json.loads(path.read_text()), key=lambda i: i["instance_id"])
    random.Random(SHUFFLE_SEED).shuffle(items)
    return items


def gold_files(item: dict[str, Any]) -> list[str]:
    """Distinct gold files, repository-relative. Some tasks store the annotator's absolute sandbox path
    (/workspace/<checkout>/pkg/x.go): the sandbox prefix is dropped, nothing else is touched. A gold file that
    does not exist at `base_commit` stays in the gold set and can only count as not found."""
    gold = item["gold_context"]
    spans = json.loads(gold) if isinstance(gold, str) else gold
    return sorted({_WORKSPACE.sub("", s["file"]) for s in spans})


@functools.cache
def harness_fingerprint() -> str:
    """Hash of everything a run depends on besides the data: the locate code, the gate, the task text."""
    h = hashlib.sha256()
    for rel in ("zerogrep/tools/locate.py", "zerogrep/tools/sweep.py", "zerogrep/tools/scale.py",
                "zerogrep/index/lexical.py", "zerogrep/index/skeleton.py", "zerogrep/index/outline_code.py"):
        h.update((REPO_ROOT / rel).read_bytes())
    h.update(json.dumps([TASK_TEMPLATE, ISSUE_MAX_CHARS, RETURN_K, SHUFFLE_SEED, "product-file-rules-top32-v2"]).encode())
    return h.hexdigest()[:10]


class GitCorpus:
    """Reads every indexable file of a bare clone at any commit; texts, outlines and term counts cached by blob."""

    def __init__(self, repo_url: str) -> None:
        slug = repo_slug(repo_url)
        self.git_dir = next((d / f"{slug}.git" for d in REPO_DIRS if (d / f"{slug}.git").is_dir()), None)
        if self.git_dir is None:
            raise SystemExit(f"no clone of {repo_url}: run .bench_cache/contextbench/fetch_commits.py first")
        self._text: dict[str, str | None] = {}
        self._local: set[str] | None = None
        self._outline: dict[tuple[str, str], Any] = {}
        self._counts: dict[tuple[str, str], Counter[str]] = {}
        self._lock = threading.Lock()

    def _git(self, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(["git", "--git-dir", str(self.git_dir), *args], input=data, capture_output=True,
                              check=True, timeout=900, env=_GIT_ENV).stdout

    def listing(self, commit: str) -> dict[str, str]:
        """{path: blob id} of every file at `commit` that the product's path rules would index."""
        from zerogrep.packer.secrets import skip_reason_for_path

        out: dict[str, str] = {}
        for entry in self._git("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha = meta.split()
            path = raw.decode("utf-8", "replace")
            if kind == b"blob" and mode != b"120000" and skip_reason_for_path(path) is None:
                out[path] = sha.decode()
        return out

    def _load(self, shas: list[str]) -> None:
        """Read blobs into the cache. A blob the clone does not hold was filtered out at fetch time
        (blob:limit=1m), which is the product's own size limit, so it is skipped rather than fetched."""
        from zerogrep.packer.secrets import decode_text

        if self._local is None:
            listed = self._git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)",
                               "--unordered")
            self._local = {ln[:40].decode() for ln in listed.split(b"\n") if ln.endswith(b" blob")}
        for sha in shas:
            if sha not in self._local:
                self._text[sha] = None
        shas = [s for s in shas if s in self._local]
        if not shas:
            return
        raw = self._git("cat-file", "--batch", data=("\n".join(shas) + "\n").encode())
        pos = 0
        for sha in shas:
            end = raw.index(b"\n", pos)
            header = raw[pos:end].split()
            size = int(header[2])
            self._text[sha] = decode_text(raw[end + 1:end + 1 + size])[0]
            pos = end + 1 + size + 1

    def view(self, commit: str) -> Any:
        from zerogrep.index.lexical import LexicalIndex, term_counts
        from zerogrep.index.skeleton import outline_file
        from zerogrep.tools.locate import RepoView

        t0 = time.perf_counter()
        with self._lock:  # one reader per repository at a time: the caches are shared
            listing = self.listing(commit)
            missing = sorted({sha for sha in listing.values() if sha not in self._text})
            if missing:
                self._load(missing)
            files = {p: self._text[sha] for p, sha in listing.items() if self._text[sha] is not None}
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


def score(returned: list[str], ranked: list[str], gold: list[str]) -> dict[str, Any]:
    """File-level recall / precision / F1 of the returned set, plus recall over the ranked list."""
    g, a = set(gold), set(returned)
    hit = len(g & a)
    recall = hit / len(g) if g else 0.0
    precision = hit / len(a) if a else 0.0
    out: dict[str, Any] = {"recall": round(recall, 4), "precision": round(precision, 4),
                           "f1": round(2 * recall * precision / (recall + precision), 4) if hit else 0.0,
                           "returned_n": len(a), "gold_n": len(g)}
    for k in (5, 10):
        out[f"recall@{k}"] = round(len(g & set(ranked[:k])) / len(g), 4) if g else 0.0
    out["hit@1"] = bool(ranked and ranked[0] in g)
    return out


def summarize(runs: list[dict[str, Any]], arms: list[str]) -> dict[str, Any]:
    def block(rs: list[dict[str, Any]]) -> dict[str, Any]:
        row: dict[str, Any] = {"n": len(rs)}
        for m in ("recall", "precision", "f1", "recall@5", "recall@10"):
            row[m] = round(sum(r.get(m, 0.0) for r in rs) / len(rs), 4)
        row["hit@1"] = round(sum(1 for r in rs if r.get("hit@1")) / len(rs), 4)
        return row

    out: dict[str, Any] = {}
    for arm in arms:
        rs = [r for r in runs if r["arm"] == arm]
        if not rs:
            continue
        row = block(rs)
        row["errors"] = sum(1 for r in rs if r.get("error"))
        row["mean_returned_files"] = round(st.mean(r.get("returned_n", 0) for r in rs), 2)
        row["mean_gold_files"] = round(st.mean(r.get("gold_n", 0) for r in rs), 2)
        row["gold_files_indexable"] = round(st.mean(r.get("gold_indexable", 0.0) for r in rs), 4)
        row["median_latency_s"] = round(st.median(r["latency_s"] for r in rs), 3)
        row["mean_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs) / len(rs), 6)
        row["total_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs), 4)
        row["median_files_in_repo"] = int(st.median(r["files_total"] for r in rs))
        if any(r.get("snap_input_tokens") for r in rs):  # what Snap read so that the agent did not have to
            row["mean_snap_input_tokens"] = int(st.mean(r.get("snap_input_tokens") or 0 for r in rs))
        row["gated_tasks"] = sum(1 for r in rs if r.get("files_swept", r["files_total"]) < r["files_total"])
        for key in ("language", "source"):
            groups: dict[str, list[dict[str, Any]]] = {}
            for r in rs:
                groups.setdefault(r[key], []).append(r)
            row[f"by_{key}"] = {k: block(v) for k, v in sorted(groups.items())}
        out[arm] = row
    return out


def task_text(item: dict[str, Any]) -> str:
    issue = item["problem_statement"]
    if len(issue) > ISSUE_MAX_CHARS:
        issue = issue[:ISSUE_MAX_CHARS] + "\n… (issue text cut here)"
    return TASK_TEMPLATE.format(repo=item["repo"], issue=issue)


def run_instance(item: dict[str, Any], corpus: GitCorpus, arms: list[str], sweeper: Any) -> list[dict[str, Any]]:
    from zerogrep.packer.canonical import PackConfig
    from zerogrep.tools.locate import Locator
    from zerogrep.tools.scale import narrow_view

    gold = gold_files(item)
    task = task_text(item)
    view = corpus.view(item["base_commit"])
    base = {"instance_id": item["instance_id"], "repo": item["repo"], "language": item["language"],
            "source": item["source"], "gold": gold, "files_total": len(view.files), "scan_s": round(view.scan_s, 3),
            "gold_indexable": round(sum(1 for g in gold if g in view.files) / len(gold), 4) if gold else 0.0}
    out: list[dict[str, Any]] = []
    if "bm25" in arms:
        t0 = time.perf_counter()
        ranked = [p for p, _ in view.lexical.rank(task, 10)]
        out.append({**base, "arm": "bm25", "ranked": ranked, "returned": ranked[:RETURN_K],
                    **score(ranked[:RETURN_K], ranked, gold), "latency_s": round(time.perf_counter() - t0, 4),
                    "cost_usd": 0.0, "error": None})
    if "zerogrep_locate" in arms:
        t0 = time.perf_counter()
        narrowed = narrow_view(view, task)
        gate_s = time.perf_counter() - t0
        locator = Locator(PackConfig(root=REPO_ROOT, repo_name=item["repo"]), sweeper, None)
        locator.focus._view = narrowed
        res = locator.locate(task, deep=False, refresh=False, tag=f"cb:{item['instance_id'][-8:]}")
        ranked = [p for p, _ in res.candidates]
        out.append({**base, "arm": "zerogrep_locate", "ranked": ranked[:32], "returned": res.paths,
                    **score(res.paths, ranked, gold), "files_swept": len(narrowed.files),
                    "gold_swept": round(sum(1 for g in gold if g in narrowed.files) / len(gold), 4) if gold else 0.0,
                    "latency_s": round(res.latency_s + gate_s, 3), "cost_usd": round(res.cost_usd, 6),
                    "snap_calls": res.snap.snap_calls, "snap_input_tokens": res.snap.input_tokens,
                    "timings": {**{k: round(v, 3) for k, v in res.timings.items()}, "gate_s": round(gate_s, 3)},
                    "candidate_scores": [[p, round(v, 4)] for p, v in res.candidates[:32]],
                    "error": res.error or ("; ".join(res.snap.errors[:2]) or None)})
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="dev", choices=["dev", "test"])
    ap.add_argument("--limit", type=int, default=0, help="first N tasks of the fixed shuffled order")
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--workers", type=int, default=2, help="tasks in flight (Snap allows 6M input tokens/min)")
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tag", default="", help="free-form label (shows up in the process list)")
    args = ap.parse_args(argv)

    warnings.filterwarnings("ignore", category=SyntaxWarning)  # raised while outlining old repository code
    arms = [a for a in args.arms.split(",") if a in ARMS]
    items = load_split(args.split)
    if args.limit:
        items = items[: args.limit]
    if "zerogrep_locate" in arms:
        require_key()
    from zerogrep.clients.snap import SnapClient
    from zerogrep.config import SNAP_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.scale import SWEEP_MAX_FILES
    from zerogrep.tools.sweep import SnapSweeper

    ledger = Ledger(CACHE_DIR / "ledgers" / "public_contextbench.jsonl")
    sweeper = SnapSweeper(SnapClient(Settings.from_env(REPO_ROOT), ledger=ledger))
    ck = Checkpoint(f"contextbench_{args.split}_{harness_fingerprint()}", resume=args.resume)
    corpora = {url: GitCorpus(url) for url in sorted({i["repo_url"] for i in items})}
    runs: list[dict[str, Any]] = []
    lock = threading.Lock()

    def one(item: dict[str, Any]) -> None:
        todo = [a for a in arms if ck.get(f"{a}:{item['instance_id']}") is None]
        got = [ck.get(f"{a}:{item['instance_id']}") for a in arms if a not in todo]
        if todo:
            try:
                fresh = run_instance(item, corpora[item["repo_url"]], todo, sweeper)
            except Exception as e:  # recorded as a miss, never dropped
                gold = gold_files(item)
                fresh = [{"instance_id": item["instance_id"], "repo": item["repo"], "language": item["language"],
                          "source": item["source"], "arm": a, "gold": gold, "ranked": [], "returned": [],
                          **score([], [], gold), "files_total": 0, "latency_s": 0.0, "cost_usd": 0.0,
                          "error": f"harness: {type(e).__name__}: {e}"[:300]} for a in todo]
            for rec in fresh:
                if not rec.get("error"):  # a failed run is reported as a miss now and retried on --resume
                    ck.put(f"{rec['arm']}:{item['instance_id']}", rec)
                got.append(rec)
                if rec["arm"] != "bm25":
                    log(f"{rec['arm']} {item['repo']} {item['language']}: R={rec['recall']} P={rec['precision']} "
                        f"gold={rec['gold_n']} ret={rec['returned_n']} files={rec['files_total']} "
                        f"t={rec['latency_s']}s ${rec['cost_usd']} err={rec.get('error')}")
        with lock:
            runs.extend(got)

    log(f"{args.split}: {len(items)} tasks, arms {arms}, fingerprint {harness_fingerprint()}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(one, items))
    summary = summarize(runs, arms)
    complete = len(runs) == len(items) * len(arms) and not any(r.get("error") for r in runs)
    config = {"dataset": DATASET, "config": "contextbench_verified" if args.split == "test" else "default minus the 500",
              "split": args.split, "tasks": len(items), "limit": args.limit or None, "arms": arms,
              "harness_fingerprint": harness_fingerprint(), "task_template": TASK_TEMPLATE,
              "issue_max_chars": ISSUE_MAX_CHARS, "bm25_return_k": RETURN_K, "sweep_max_files": SWEEP_MAX_FILES,
              "candidate_rule": "every file at base_commit that ZeroGrep's own path and content rules index",
              "level": "file", "tasks_in_flight": args.workers, "shuffle_seed": SHUFFLE_SEED, "snap_model": SNAP_MODEL}
    data = envelope("public_contextbench", "measured" if complete else "partial", args.split,
                    {"repos": sorted(repo_slug(u) for u in corpora)}, config)
    data.update({"summary": summary, "runs": sorted(runs, key=lambda r: (r["arm"], r["instance_id"])),
                 "ledger": str(ledger.path)})
    if args.split == "test":
        write_result("public_contextbench.json", data)
    else:  # dev runs never overwrite the published file
        out = Path(CACHE_DIR / "scratch" / "public_contextbench_dev.json")
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")
    for arm, row in summary.items():
        log(f"  {arm}: R={row['recall']} P={row['precision']} F1={row['f1']} R@5={row['recall@5']} "
            f"R@10={row['recall@10']} hit@1={row['hit@1']} returned={row['mean_returned_files']} "
            f"median={row['median_latency_s']}s mean=${row['mean_cost_usd']} errors={row['errors']} "
            f"gated={row['gated_tasks']}")
        log("    by language: " + ", ".join(f"{k} n={v['n']} R={v['recall']} P={v['precision']} F1={v['f1']}"
                                            for k, v in row["by_language"].items()))


if __name__ == "__main__":
    main()
