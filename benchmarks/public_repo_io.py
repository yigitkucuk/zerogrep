"""Shared read-only plumbing for the SWE-bench Pro, LongBench v2 and SWE-Atlas QnA benchmarks.

    hf_rows        task rows from the Hugging Face datasets server, kept on disk once fetched
    ensure_commit  lock-safe shallow fetch of one commit into a bare repository under `.bench_cache/repos/`
    BareCorpus     file texts of a repository at a commit, read from bare git objects

Nothing is checked out, built or run: no Docker, no `test_patch`, no commit after the pinned one. A bare
clone another benchmark already fetched (SWE-bench Lite, SWE-bench-Live, ContextBench) is reused read-only
when it holds the commit; this module only ever writes to `.bench_cache/repos/<owner>__<name>.git`.

    python -m benchmarks.public_repo_io --fetch pro_hard,atlas     # fetch every commit those benchmarks need
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any

from benchmarks.common import CACHE_DIR, REPOS_DIR, log

ROWS_API = "https://datasets-server.huggingface.co/rows"
# Bare clones other benchmarks keep; read-only here.
SHARED_REPO_DIRS = (CACHE_DIR / "swebench_live" / "repos", CACHE_DIR / "swebench" / "repos",
                    CACHE_DIR / "contextbench" / "repos")
_GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
_READ_ENV = {**_GIT_ENV, "GIT_NO_LAZY_FETCH": "1"}  # a blob left out of a partial clone is never fetched on read
_TEST_DIR_NAMES = frozenset({"tests", "test", "testing", "__tests__", "spec", "specs", "testdata", "e2e"})
_TEST_FILE = re.compile(
    r"^(test_.*\.py|.*_test\.py|conftest\.py|.*_test\.go|.*\.(test|spec)\.[cm]?[jt]sx?|.*Tests?\.java|.*_spec\.rb)$")


# ------------------------------------------------------------------------------------------------- task rows
def _get_rows(dataset: str, config: str, split: str, offset: int, length: int) -> dict[str, Any]:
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


def hf_rows(dataset: str, config: str, split: str, cache_path: Path, page: int = 50) -> list[dict[str, Any]]:
    """Every row of one split, as published. A file that already exists is kept, so a result can always be
    traced to the rows it was scored on. Stops if the server truncated any cell."""
    if cache_path.is_file():
        return json.loads(cache_path.read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = []
    total: int | None = None
    while total is None or len(items) < total:
        d = _get_rows(dataset, config, split, len(items), page)
        total = d["num_rows_total"]
        if not d["rows"]:
            break
        for r in d["rows"]:
            if r.get("truncated_cells"):
                raise SystemExit(f"{dataset}: the datasets server truncated {r['truncated_cells']}")
            items.append(r["row"])
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(items), encoding="utf-8")
    log(f"wrote {cache_path.relative_to(CACHE_DIR.parent)} ({len(items)} rows)")
    return items


# ------------------------------------------------------------------------------------------------ bare clones
def slug(repo: str) -> str:
    owner, name = repo.removesuffix(".git").rstrip("/").split("/")[-2:]
    return f"{owner}__{name}"


def has_commit(git_dir: Path, sha: str) -> bool:
    return git_dir.is_dir() and subprocess.run(
        ["git", "--git-dir", str(git_dir), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True,
        env=_READ_ENV).returncode == 0


def find_commit(repo: str, sha: str) -> Path | None:
    """The bare repository that already holds `sha`: ours first, then the other benchmarks' clones."""
    for base in (REPOS_DIR, *SHARED_REPO_DIRS):
        git_dir = base / f"{slug(repo)}.git"
        if has_commit(git_dir, sha):
            return git_dir
    return None


def ensure_commits(repo: str, shas: list[str]) -> dict[str, Path]:
    """{sha: bare repository holding it}. Missing commits are fetched shallow (depth 1, blobs over 1 MiB left
    out) into `.bench_cache/repos/<owner>__<name>.git` under an exclusive file lock, so two processes that
    want the same repository never fetch into it at once."""
    out: dict[str, Path] = {}
    todo = []
    for sha in dict.fromkeys(shas):
        hit = find_commit(repo, sha)
        if hit is not None:
            out[sha] = hit
        else:
            todo.append(sha)
    if not todo:
        return out
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    dest = REPOS_DIR / f"{slug(repo)}.git"
    with open(REPOS_DIR / f"{slug(repo)}.git.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not dest.is_dir():
                tmp = dest.with_suffix(".tmp")
                subprocess.run(["rm", "-rf", str(tmp)], check=False)
                subprocess.run(["git", "init", "--bare", "-q", str(tmp)], check=True)
                subprocess.run(["git", "--git-dir", str(tmp), "remote", "add", "origin",
                                f"https://github.com/{repo}.git"], check=True)
                tmp.rename(dest)
            todo = [s for s in todo if not has_commit(dest, s)]  # another process may have fetched meanwhile
            fetch = ["git", "--git-dir", str(dest), "fetch", "-q", "--depth", "1", "--filter=blob:limit=1m",
                     "--no-tags", "origin"]
            for i in range(0, len(todo), 6):
                batch = todo[i:i + 6]
                if subprocess.run([*fetch, *batch], capture_output=True, env=_GIT_ENV, timeout=3600).returncode != 0:
                    for s in batch:  # one at a time, so one bad commit does not lose the batch
                        subprocess.run([*fetch, s], capture_output=True, env=_GIT_ENV, timeout=3600)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    for sha in shas:
        if sha not in out and has_commit(dest, sha):
            out[sha] = dest
    return out


def ensure_commit(repo: str, sha: str) -> Path:
    hit = ensure_commits(repo, [sha]).get(sha)
    if hit is None:
        raise SystemExit(f"could not fetch {repo}@{sha[:12]}")
    return hit


def is_test_path(path: str) -> bool:
    """A test file in any of the benchmark languages: a tests/test/testing/__tests__/spec/testdata/e2e
    directory, or a test_*.py / *_test.py / conftest.py / *_test.go / *.test.ts / *.spec.js / *Test.java name."""
    pp = PurePosixPath(path)
    return any(part.lower() in _TEST_DIR_NAMES for part in pp.parts[:-1]) or bool(_TEST_FILE.match(pp.name))


class BareCorpus:
    """Indexable text files of one repository at a commit, read from bare git objects (cached by blob SHA)."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self._text: dict[str, str | None] = {}
        self._local: dict[Path, set[str]] = {}
        self._fetched_commits: set[tuple[Path, str]] = set()
        self._outline: dict[tuple[str, str], Any] = {}
        self._counts: dict[tuple[str, str], Counter[str]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _git(git_dir: Path, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(["git", "--git-dir", str(git_dir), *args], input=data, capture_output=True, check=True,
                              timeout=900, env=_READ_ENV).stdout

    def listing(self, commit: str, keep_tests: bool = False) -> dict[str, str]:
        """{path: blob sha} of every file the product's path rules would index (tests optional)."""
        from zerogrep.packer.secrets import skip_reason_for_path

        git_dir = ensure_commit(self.repo, commit)
        out: dict[str, str] = {}
        for entry in self._git(git_dir, "ls-tree", "-r", "-z", commit).split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha = meta.split()
            path = raw.decode("utf-8", "replace")
            if kind != b"blob" or mode == b"120000" or skip_reason_for_path(path) is not None:
                continue
            if keep_tests or not is_test_path(path):
                out[path] = sha.decode()
        return out

    def _load(self, git_dir: Path, shas: list[str], commit: str | None = None) -> None:
        from zerogrep.packer.secrets import decode_text

        if git_dir not in self._local:
            listed = self._git(git_dir, "cat-file", "--batch-all-objects",
                               "--batch-check=%(objectname) %(objecttype)", "--unordered")
            self._local[git_dir] = {ln[:40].decode() for ln in listed.split(b"\n") if ln.endswith(b" blob")}
        local = self._local[git_dir]
        # Partial clone may hold a commit's tree without its <=1 MiB blobs (e.g. if fetched earlier with blob:none).
        if commit and (git_dir, commit) not in self._fetched_commits and any(s not in local for s in shas):
            self._fetched_commits.add((git_dir, commit))
            proc = subprocess.run(
                ["git", "--git-dir", str(git_dir), "fetch", "--no-tags", "--quiet",
                 "--depth=1", "--filter=blob:limit=1048576", "origin", commit],
                capture_output=True, timeout=300, env=_GIT_ENV,
            )
            if proc.returncode == 0:
                listed = self._git(git_dir, "cat-file", "--batch-all-objects",
                                   "--batch-check=%(objectname) %(objecttype)", "--unordered")
                local = {ln[:40].decode() for ln in listed.split(b"\n") if ln.endswith(b" blob")}
                self._local[git_dir] = local
        for sha in shas:
            if sha not in local:
                self._text[sha] = None  # truly >1 MiB (or unreachable) after filtered fetch
        todo = [s for s in shas if s in local]
        if not todo:
            return
        raw = self._git(git_dir, "cat-file", "--batch", data=("\n".join(todo) + "\n").encode())
        pos = 0
        for sha in todo:
            end = raw.index(b"\n", pos)
            size = int(raw[pos:end].split()[2])
            self._text[sha] = decode_text(raw[end + 1:end + 1 + size])[0]
            pos = end + 1 + size + 1

    def files(self, commit: str, keep_tests: bool = False, paths: list[str] | None = None) -> dict[str, str]:
        """{path: text} of the indexable files (all of them, or just `paths`)."""
        with self._lock:
            listing = self.listing(commit, keep_tests)
            want = listing if paths is None else {p: listing[p] for p in paths if p in listing}
            missing = sorted({sha for sha in want.values() if sha not in self._text})
            if missing:
                self._load(ensure_commit(self.repo, commit), missing, commit=commit)
            return {p: self._text[sha] for p, sha in want.items() if self._text[sha] is not None}

    def view(self, commit: str, keep_tests: bool = False) -> Any:
        """A `RepoView` (texts, outlines, BM25 index) of the repository at `commit`."""
        from zerogrep.index.lexical import LexicalIndex, term_counts
        from zerogrep.index.skeleton import outline_file
        from zerogrep.tools.locate import RepoView

        t0 = time.perf_counter()
        files = self.files(commit, keep_tests)
        with self._lock:
            listing = self.listing(commit, keep_tests)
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


# ------------------------------------------------------------------------------------------------------- CLI
def needed_commits(which: str) -> dict[str, list[str]]:
    need: dict[str, list[str]] = defaultdict(list)
    if which in ("pro_hard", "pro_default"):
        config = which.removeprefix("pro_")
        rows = hf_rows("ScaleAI/SWE-bench_Pro", config, "test", CACHE_DIR / "swebench_pro" / f"{config}.json")
        for r in rows:
            need[r["repo"]].append(r["base_commit"])
    elif which == "atlas":
        rows = hf_rows("ArtificialAnalysis/SWE-Atlas-QnA-AA", "default", "test", CACHE_DIR / "swe_atlas" / "test.json")
        for r in rows:
            need[r["repository_url"]].append(r["repository_base_commit"])
    else:
        raise SystemExit(f"unknown fetch target {which!r} (pro_hard, pro_default, atlas)")
    return {repo: list(dict.fromkeys(shas)) for repo, shas in need.items()}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fetch", default="pro_hard,atlas", help="comma list of pro_hard, pro_default, atlas")
    ap.add_argument("--workers", type=int, default=4, help="repositories fetched at once")
    args = ap.parse_args(argv)
    need: dict[str, list[str]] = defaultdict(list)
    for which in args.fetch.split(","):
        for repo, shas in needed_commits(which.strip()).items():
            need[repo] += [s for s in shas if s not in need[repo]]

    def one(item: tuple[str, list[str]]) -> str:
        repo, shas = item
        t0 = time.perf_counter()
        got = ensure_commits(repo, shas)
        missing = [s[:10] for s in shas if s not in got]
        return f"{repo}: {len(got)}/{len(shas)} commits in {time.perf_counter() - t0:.0f}s" + (
            f" MISSING {missing}" if missing else "")

    log(f"fetching {sum(map(len, need.values()))} commits of {len(need)} repositories, {args.workers} at once")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for line in ex.map(one, sorted(need.items())):
            log(line)


if __name__ == "__main__":
    main()
