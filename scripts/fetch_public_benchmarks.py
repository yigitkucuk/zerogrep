"""Download the data the public benchmarks read: task rows and bare git clones. Nothing is checked out or run.

    python scripts/fetch_public_benchmarks.py            # everything that is missing
    python scripts/fetch_public_benchmarks.py --only swebench
    python scripts/fetch_public_benchmarks.py --rows-only    # task rows, no clones

Writes under `.bench_cache/` (git-ignored):

    swebench/lite_dev.json, lite_test.json   SWE-bench Lite, as published
    swebench/lite_bigdev.json                34 single-file issues of full SWE-bench that are NOT in Lite (seed 7)
    swebench/repos/<owner>__<name>.git       bare clones, blobs over 1 MB left out
    contextbench/verified500.json            the 500-task `contextbench_verified` config (the test set)
    contextbench/dev30.json                  30 tasks of the full set that are NOT among those 500 (seed 7)
    contextbench/commits.json                repository URL -> base commits needed
    contextbench/repos/<owner>__<name>.git   one shallow fetch per base commit, blobs over 1 MB left out

A file that already exists is kept (pass --force to rebuild it), so a result can always be traced to the rows it
was scored on. The two dev sets are drawn with the fixed seeds and quotas below; they share no task with the
test sets. Rows come from the Hugging Face datasets server; if a dataset is changed upstream, the dev draws
change with it, which is why the drawn files are kept.

This script is the commands that built the data for the published results, collected in one place. It has not
been re-run from an empty cache.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import re
import subprocess
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".bench_cache"
SWE, CB = CACHE / "swebench", CACHE / "contextbench"
ROWS_API = "https://datasets-server.huggingface.co/rows"
SWE_KEEP = ("instance_id", "repo", "base_commit", "problem_statement", "patch", "created_at", "version")
CB_KEEP = ("instance_id", "original_inst_id", "repo", "repo_url", "base_commit", "language", "source",
           "problem_statement", "patch", "gold_context")
# Lite's own dev repositories are small, so a second dev set is drawn from the large repositories of full SWE-bench.
BIGDEV_OFFSETS = (150, 450, 750, 1300, 1700, 2100, 2194)  # 100 rows from each offset of the `test` split
BIGDEV_QUOTA = {"django/django": 14, "sympy/sympy": 10, "scikit-learn/scikit-learn": 4, "matplotlib/matplotlib": 4,
                "sphinx-doc/sphinx": 4, "pytest-dev/pytest": 2, "astropy/astropy": 2}
CB_DEV_QUOTA = {"python": 14, "typescript": 4, "javascript": 4, "go": 3, "c": 1, "rust": 2, "java": 1, "cpp": 1}
SEED = 7
GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def get_rows(dataset: str, config: str, split: str, offset: int, length: int) -> dict[str, Any]:
    q = urllib.parse.urlencode({"dataset": dataset, "config": config, "split": split, "offset": offset,
                                "length": length})
    req = urllib.request.Request(f"{ROWS_API}?{q}", headers={"User-Agent": "benchmark-client"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())
        except Exception as e:  # the datasets server is rate limited and sometimes slow
            log(f"retry {dataset} offset {offset} ({type(e).__name__})")
            time.sleep(5 * (attempt + 1))
    raise SystemExit(f"could not fetch {dataset} {config}/{split} at offset {offset}")


def all_rows(dataset: str, config: str, split: str, keep: tuple[str, ...], page: int = 100) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    total: int | None = None
    while total is None or len(items) < total:
        d = get_rows(dataset, config, split, len(items), page)
        total = d["num_rows_total"]
        if not d["rows"]:
            break
        items += [{k: r["row"].get(k) for k in keep} for r in d["rows"]]
    return items


def write_once(path: Path, build: Any, force: bool) -> list[dict[str, Any]]:
    if path.is_file() and not force:
        log(f"keep {path.relative_to(ROOT)}")
        return json.loads(path.read_text())
    data = build()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    log(f"wrote {path.relative_to(ROOT)} ({len(data)} rows)")
    return data


def slug(repo: str) -> str:
    owner, name = repo.removesuffix(".git").rstrip("/").split("/")[-2:]
    return f"{owner}__{name}"


# --------------------------------------------------------------------------------------------- SWE-bench Lite
def bigdev(lite_ids: set[str]) -> list[dict[str, Any]]:
    pool = []
    for off in BIGDEV_OFFSETS:
        for r in get_rows("princeton-nlp/SWE-bench", "default", "test", off, 100)["rows"]:
            row = r["row"]
            gold = re.findall(r"^diff --git a/(\S+) b/", row["patch"], re.M)
            if row["instance_id"] in lite_ids or len(gold) != 1 or not gold[0].endswith(".py"):
                continue
            pool.append({k: row[k] for k in SWE_KEEP})
    by: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for p in pool:
        by[p["repo"]].append(p)
    rng, dev = random.Random(SEED), []
    for repo, n in BIGDEV_QUOTA.items():
        xs = sorted(by.get(repo, []), key=lambda x: x["instance_id"])
        rng.shuffle(xs)
        dev += xs[:n]
    return dev


def clone_bare(repo: str, dest_dir: Path) -> str:
    dest = dest_dir / f"{slug(repo)}.git"
    if dest.is_dir():
        return f"have {repo}"
    tmp = dest.with_suffix(".tmp")
    r = subprocess.run(["git", "clone", "--quiet", "--bare", "--filter=blob:limit=1m",
                        f"https://github.com/{repo}.git", str(tmp)], capture_output=True, text=True, env=GIT_ENV)
    if r.returncode != 0:
        subprocess.run(["rm", "-rf", str(tmp)], check=False)
        return f"FAILED {repo}: {r.stderr.strip()[-160:]}"
    tmp.rename(dest)
    return f"cloned {repo}"


def swebench(force: bool, rows_only: bool) -> None:
    sets = {s: write_once(SWE / f"lite_{s}.json",
                          lambda s=s: all_rows("SWE-bench/SWE-bench_Lite", "default", s, SWE_KEEP), force)
            for s in ("dev", "test")}
    lite_ids = {i["instance_id"] for rows in sets.values() for i in rows}
    big = write_once(SWE / "lite_bigdev.json", lambda: bigdev(lite_ids), force)
    if rows_only:
        return
    repos = sorted({i["repo"] for rows in (*sets.values(), big) for i in rows})
    (SWE / "repos").mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=4) as ex:
        for line in ex.map(lambda r: clone_bare(r, SWE / "repos"), repos):
            log(line)


# ------------------------------------------------------------------------------------------------ ContextBench
def cb_dev(test_ids: set[str]) -> list[dict[str, Any]]:
    full = all_rows("Contextbench/ContextBench", "default", "train", CB_KEEP)
    rest = sorted((x for x in full if x["instance_id"] not in test_ids), key=lambda x: x["instance_id"])
    random.Random(SEED).shuffle(rest)
    dev, per_lang = [], collections.Counter()
    for x in rest:  # the first tasks of the shuffled order that fit the language quota
        if per_lang[x["language"]] < CB_DEV_QUOTA.get(x["language"], 0):
            dev.append(x)
            per_lang[x["language"]] += 1
    return dev


def has_commit(repo: Path, sha: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True,
                          env={**GIT_ENV, "GIT_NO_LAZY_FETCH": "1"}).returncode == 0


def fetch_commits(item: tuple[str, list[str]]) -> str:
    """One shallow fetch per base commit into a bare repository; a full SWE-bench clone is reused when it has them."""
    url, shas = item
    full = SWE / "repos" / f"{slug(url)}.git"
    if full.is_dir() and all(has_commit(full, s) for s in shas):
        return f"{slug(url)}: reuse the SWE-bench clone ({len(shas)} commits)"
    repo = CB / "repos" / f"{slug(url)}.git"
    if not repo.is_dir():
        subprocess.run(["git", "init", "--bare", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
    todo, failed = [s for s in shas if not has_commit(repo, s)], []
    fetch = ["git", "-C", str(repo), "fetch", "-q", "--depth", "1", "--filter=blob:limit=1m", "--no-tags", "origin"]
    for i in range(0, len(todo), 6):
        batch = todo[i:i + 6]
        if subprocess.run([*fetch, *batch], capture_output=True, env=GIT_ENV, timeout=3600).returncode != 0:
            for s in batch:  # one at a time, so one bad commit does not lose the batch
                if subprocess.run([*fetch, s], capture_output=True, env=GIT_ENV, timeout=3600).returncode != 0:
                    failed.append(s[:10])
    return f"{slug(url)}: fetched {len(todo) - len(failed)}/{len(todo)} of {len(shas)} commits, failed={failed}"


def contextbench(force: bool, rows_only: bool) -> None:
    test = write_once(CB / "verified500.json",
                      lambda: all_rows("Contextbench/ContextBench", "contextbench_verified", "train", CB_KEEP, 50),
                      force)
    dev = write_once(CB / "dev30.json", lambda: cb_dev({v["instance_id"] for v in test}), force)
    need: dict[str, set[str]] = collections.defaultdict(set)
    for x in (*test, *dev):
        need[x["repo_url"]].add(x["base_commit"])
    (CB / "commits.json").write_text(json.dumps({k: sorted(v) for k, v in sorted(need.items())}, indent=0))
    log(f"{len(need)} repositories, {sum(len(v) for v in need.values())} base commits")
    if rows_only:
        return
    (CB / "repos").mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=5) as ex:
        for line in ex.map(fetch_commits, sorted(((k, sorted(v)) for k, v in need.items()), key=lambda kv: len(kv[1]))):
            log(line)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=["swebench", "contextbench"], help="one benchmark instead of both")
    ap.add_argument("--rows-only", action="store_true", help="task rows only, no git clones")
    ap.add_argument("--force", action="store_true", help="rebuild row files that already exist")
    args = ap.parse_args(argv)
    if args.only != "contextbench":
        swebench(args.force, args.rows_only)
    if args.only != "swebench":
        contextbench(args.force, args.rows_only)


if __name__ == "__main__":
    main()
