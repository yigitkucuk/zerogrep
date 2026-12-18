"""Public benchmark - SWE-bench Multilingual (300 non-Python issues across 9 languages), Snap-only.

Evaluates ZeroGrep `locate` (SubQ Snap 1.3 fast mode, ZERO Savant calls) vs local BM25 on
`SWE-bench/SWE-bench_Multilingual` (`split="test"`, 300 tasks across 41 repositories and 9
non-Python languages: C, C++, Go, Java, JavaScript, TypeScript, PHP, Ruby, Rust).

Corpus    Each repository at `base_commit`, read strictly from bare git objects (zero checkout, zero
          execution, zero Docker, zero `test_patch`, `FAIL_TO_PASS`, or `hints_text` access).
          Candidates: every indexable non-test file (`skip_reason_for_path is None and not
          is_test_path`, <= 1 MiB), behind `narrow_view` for repositories > 1,500 files.
Arms      bm25             Local BM25 over file bodies (top 5 returned; ranked top 10).
          zerogrep_locate  ZeroGrep `locate` in fast mode (SubQ Snap 1.3 only, zero Savant calls).
Metrics   Overall and per-language Acc@1/3/5/10 (any gold file hit at k), All-Acc@1/3/5/10
          (strict: every gold file in top-k), MRR@10, Recall, Precision, F1, median latency, and
          mean cost per issue.

Usage:
  python -m benchmarks.public_swebench_multilingual --workers 2
  python -m benchmarks.public_swebench_multilingual --arms bm25 --limit 20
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
from benchmarks.public_swebench_loc import is_test_path

DATASET = "SWE-bench/SWE-bench_Multilingual"
DATA_DIR = CACHE_DIR / "swebench_multilingual"
REPO_DIRS = (DATA_DIR / "repos",)
ISSUE_MAX_CHARS = 12_000
RETURN_K = 5
KS = (1, 3, 5, 10)
ARMS = ("bm25", "zerogrep_locate")
SHUFFLE_SEED = 0
TASK_TEMPLATE = (
    "Resolve the GitHub issue below in the `{repo}` repository by editing its library/project source files "
    "(not its tests).\n\n<issue>\n{issue}\n</issue>"
)
_GIT_ENV = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}

REPO_LANGUAGE: dict[str, str] = {
    # C (30)
    "jqlang/jq": "C",
    "micropython/micropython": "C",
    "redis/redis": "C",
    "valkey-io/valkey": "C",
    # C++ (12)
    "fmtlib/fmt": "C++",
    "nlohmann/json": "C++",
    # Go (42)
    "caddyserver/caddy": "Go",
    "gin-gonic/gin": "Go",
    "gohugoio/hugo": "Go",
    "hashicorp/terraform": "Go",
    "prometheus/prometheus": "Go",
    # Java (43)
    "apache/druid": "Java",
    "apache/lucene": "Java",
    "google/gson": "Java",
    "javaparser/javaparser": "Java",
    "projectlombok/lombok": "Java",
    "reactivex/rxjava": "Java",
    # JavaScript (28)
    "axios/axios": "JavaScript",
    "immutable-js/immutable-js": "JavaScript",
    "mrdoob/three.js": "JavaScript",
    "preactjs/preact": "JavaScript",
    # TypeScript (15)
    "babel/babel": "TypeScript",
    "facebook/docusaurus": "TypeScript",
    "vuejs/core": "TypeScript",
    # PHP (43)
    "briannesbitt/carbon": "PHP",
    "laravel/framework": "PHP",
    "php-cs-fixer/php-cs-fixer": "PHP",
    "phpoffice/phpspreadsheet": "PHP",
    # Ruby (44)
    "faker-ruby/faker": "Ruby",
    "fastlane/fastlane": "Ruby",
    "fluent/fluentd": "Ruby",
    "jekyll/jekyll": "Ruby",
    "jordansissel/fpm": "Ruby",
    "rubocop/rubocop": "Ruby",
    # Rust (43)
    "astral-sh/ruff": "Rust",
    "burntsushi/ripgrep": "Rust",
    "nushell/nushell": "Rust",
    "sharkdp/bat": "Rust",
    "tokio-rs/axum": "Rust",
    "tokio-rs/tokio": "Rust",
    "uutils/coreutils": "Rust",
}


def load_test() -> list[dict[str, Any]]:
    path = DATA_DIR / "test.json"
    if not path.is_file():
        raise SystemExit(f"{path} missing — fetch SWE-bench/SWE-bench_Multilingual test rows first.")
    items = sorted(json.loads(path.read_text(encoding="utf-8")), key=lambda i: i["instance_id"])
    random.Random(SHUFFLE_SEED).shuffle(items)
    return items


def gold_files_from_patch(patch: str) -> tuple[list[str], list[str]]:
    all_files = list(dict.fromkeys(re.findall(r"^diff --git a/(\S+) b/", patch or "", re.M)))
    created = list(dict.fromkeys(re.findall(r"^--- /dev/null\n\+\+\+ b/(\S+)", patch or "", re.M)))
    return all_files, created


def task_text(item: dict[str, Any]) -> str:
    issue = item.get("problem_statement") or ""
    if len(issue) > ISSUE_MAX_CHARS:
        issue = issue[:ISSUE_MAX_CHARS] + "\n… (issue text cut here)"
    return TASK_TEMPLATE.format(repo=item["repo"], issue=issue)


@functools.cache
def locate_fingerprint() -> str:
    h = hashlib.sha256()
    for rel in (
        "zerogrep/tools/locate.py",
        "zerogrep/tools/sweep.py",
        "zerogrep/tools/scale.py",
        "zerogrep/index/lexical.py",
        "zerogrep/index/skeleton.py",
        "zerogrep/index/outline_code.py",
    ):
        h.update((REPO_ROOT / rel).read_bytes())
    h.update(json.dumps([TASK_TEMPLATE, ISSUE_MAX_CHARS, RETURN_K, SHUFFLE_SEED, "swebench-multilingual-v1"]).encode())
    return h.hexdigest()[:10]


def _has_commit(git_dir: Path, sha: str) -> bool:
    if not git_dir.is_dir():
        return False
    p = subprocess.run(
        ["git", "--git-dir", str(git_dir), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        env=_GIT_ENV,
    )
    return p.returncode == 0


class MultilingualGitCorpus:
    """Reads indexable non-test files of a bare clone at `base_commit` (cached by blob SHA)."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        self.slug = repo.replace("/", "__")
        self._dir_for_commit: dict[str, Path] = {}
        self._text: dict[tuple[Path, str], str | None] = {}
        self._local: dict[Path, set[str]] = {}
        self._outline: dict[tuple[Path, str, str], Any] = {}
        self._counts: dict[tuple[Path, str, str], Counter[str]] = {}
        self._lock = threading.Lock()

    def _resolve_dir(self, commit: str) -> Path:
        if commit in self._dir_for_commit:
            return self._dir_for_commit[commit]
        for root in REPO_DIRS:
            cand = root / f"{self.slug}.git"
            if _has_commit(cand, commit):
                self._dir_for_commit[commit] = cand
                return cand
        raise FileNotFoundError(f"Missing commit {commit} for {self.repo} in {REPO_DIRS}")

    def _git(self, git_dir: Path, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(
            ["git", "--git-dir", str(git_dir), *args],
            input=data,
            capture_output=True,
            check=True,
            timeout=900,
            env=_GIT_ENV,
        ).stdout

    def listing(self, git_dir: Path, commit: str) -> dict[str, str]:
        from zerogrep.packer.secrets import skip_reason_for_path

        out: dict[str, str] = {}
        for entry in self._git(git_dir, "ls-tree", "-r", "-z", commit).split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha = meta.split()
            path = raw.decode("utf-8", "replace")
            if kind == b"blob" and mode != b"120000" and not is_test_path(path) and skip_reason_for_path(path) is None:
                out[path] = sha.decode()
        return out

    def _load(self, git_dir: Path, shas: list[str]) -> None:
        from zerogrep.packer.secrets import decode_text

        if git_dir not in self._local:
            listed = self._git(git_dir, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)", "--unordered")
            self._local[git_dir] = {ln[:40].decode() for ln in listed.split(b"\n") if ln.endswith(b" blob")}
        local = self._local[git_dir]
        for sha in shas:
            if sha not in local:
                self._text[(git_dir, sha)] = None
        todo = [s for s in shas if s in local]
        if not todo:
            return
        raw = self._git(git_dir, "cat-file", "--batch", data=("\n".join(todo) + "\n").encode())
        pos = 0
        for sha in todo:
            end = raw.index(b"\n", pos)
            size = int(raw[pos:end].split()[2])
            self._text[(git_dir, sha)] = decode_text(raw[end + 1 : end + 1 + size])[0]
            pos = end + 1 + size + 1

    def view(self, commit: str) -> Any:
        from zerogrep.index.lexical import LexicalIndex, term_counts
        from zerogrep.index.skeleton import outline_file
        from zerogrep.tools.locate import RepoView

        t0 = time.perf_counter()
        with self._lock:
            git_dir = self._resolve_dir(commit)
            listing = self.listing(git_dir, commit)
            missing = sorted({sha for sha in listing.values() if (git_dir, sha) not in self._text})
            if missing:
                self._load(git_dir, missing)
            files = {p: self._text[(git_dir, sha)] for p, sha in listing.items() if self._text[(git_dir, sha)] is not None}
            outlines, counts = {}, {}
            for p in sorted(files):
                key = (git_dir, listing[p], p)
                if key not in self._outline:
                    self._outline[key] = outline_file(p, files[p])
                    self._counts[key] = term_counts(p, files[p])
                outlines[p], counts[p] = self._outline[key], self._counts[key]
            view = RepoView(files, outlines)
            view._lexical = LexicalIndex.build(files, counts)
        view.scan_s = time.perf_counter() - t0
        return view

    def clear(self) -> None:
        with self._lock:
            self._text.clear()
            self._outline.clear()
            self._counts.clear()
            self._local.clear()


def score(returned: list[str], ranked: list[str], gold: list[str]) -> dict[str, Any]:
    g = set(gold)
    a = set(returned)
    hit = len(g & a)
    recall = hit / len(g) if g else 0.0
    precision = hit / len(a) if a else 0.0
    f1 = (2 * recall * precision / (recall + precision)) if hit else 0.0

    positions = [ranked.index(f) + 1 for f in gold if f in ranked]
    first_rank = min(positions) if positions else None
    all_rank = max(positions) if len(positions) == len(gold) and gold else None

    out: dict[str, Any] = {
        "recall": round(recall, 4),
        "precision": round(precision, 4),
        "f1": round(f1, 4),
        "returned_n": len(a),
        "gold_n": len(g),
        "first_rank": first_rank,
        "all_rank": all_rank,
        "rr": round(1.0 / first_rank, 4) if first_rank and first_rank <= max(KS) else 0.0,
        "all_rr": round(1.0 / all_rank, 4) if all_rank and all_rank <= max(KS) else 0.0,
    }
    for k in KS:
        top_k = set(ranked[:k])
        out[f"acc@{k}"] = bool(first_rank and first_rank <= k)
        out[f"all_acc@{k}"] = bool(all_rank and all_rank <= k)
        out[f"recall@{k}"] = round(len(g & top_k) / len(g), 4) if g else 0.0
    return out


def summarize(runs: list[dict[str, Any]], arms: list[str]) -> dict[str, Any]:
    def block(rs: list[dict[str, Any]]) -> dict[str, Any]:
        row: dict[str, Any] = {"n": len(rs)}
        for k in KS:
            row[f"acc@{k}"] = round(sum(1 for r in rs if r.get(f"acc@{k}")) / len(rs), 4)
            row[f"all_acc@{k}"] = round(sum(1 for r in rs if r.get(f"all_acc@{k}")) / len(rs), 4)
        row["mrr@10"] = round(sum(r.get("rr", 0.0) for r in rs) / len(rs), 4)
        row["all_mrr@10"] = round(sum(r.get("all_rr", 0.0) for r in rs) / len(rs), 4)
        for m in ("recall", "precision", "f1", "recall@5", "recall@10"):
            row[m] = round(sum(r.get(m, 0.0) for r in rs) / len(rs), 4)
        row["median_latency_s"] = round(st.median(r["latency_s"] for r in rs), 3)
        row["mean_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs) / len(rs), 6)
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
        row["total_cost_usd"] = round(sum(r.get("cost_usd", 0.0) for r in rs), 4)
        row["mean_candidate_files"] = round(st.mean(r["files_total"] for r in rs), 1)
        row["gated_tasks"] = sum(1 for r in rs if r.get("files_swept", r["files_total"]) < r["files_total"])
        if any(r.get("snap_input_tokens") for r in rs):
            row["mean_snap_input_tokens"] = int(st.mean(r.get("snap_input_tokens") or 0 for r in rs))

        langs: dict[str, list[dict[str, Any]]] = {}
        for r in rs:
            langs.setdefault(str(r.get("language") or "Unknown"), []).append(r)
        row["by_language"] = {k: block(v) for k, v in sorted(langs.items())}

        single = [r for r in rs if r.get("gold_n") == 1]
        multi = [r for r in rs if (r.get("gold_n") or 0) > 1]
        if single:
            row["single_file_subset"] = block(single)
        if multi:
            row["multi_file_subset"] = block(multi)
        out[arm] = row
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--workers", type=int, default=2, help="Snap issues in flight (2 respects 6M input TPM)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    want_arms = [a for a in args.arms.split(",") if a in ARMS]
    items = load_test()
    if args.limit:
        items = items[: args.limit]

    dates = sorted(str(i.get("created_at") or "") for i in items if i.get("created_at"))
    repos = sorted({i["repo"] for i in items})
    corpora = {r: MultilingualGitCorpus(r) for r in repos}

    ledger_path = CACHE_DIR / "ledgers" / "public_swebench_multilingual.jsonl"
    ck = Checkpoint(f"swebench_multilingual_{locate_fingerprint()}", resume=args.resume)

    need_snap = "zerogrep_locate" in want_arms
    if need_snap:
        require_key()

    from zerogrep.config import SNAP_MODEL, Settings
    from zerogrep.packer.canonical import PackConfig
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tools.locate import Locator
    from zerogrep.tools.scale import narrow_view
    from zerogrep.tools.sweep import SnapSweeper

    ledger = Ledger(ledger_path)
    settings = Settings.from_env(REPO_ROOT)
    sweeper = None
    if need_snap:
        from zerogrep.clients.snap import SnapClient

        sweeper = SnapSweeper(SnapClient(settings, ledger=ledger, timeout_s=180), max_workers=32)

    done_n = [0]
    lock = threading.Lock()
    remaining_by_repo = Counter(i["repo"] for i in items)

    def _release_if_done(repo: str) -> None:
        with lock:
            remaining_by_repo[repo] -= 1
            done_repo = remaining_by_repo[repo] <= 0
        if done_repo:
            corpora[repo].clear()

    def run_one(item: dict[str, Any]) -> None:
        iid = item["instance_id"]
        todo = [a for a in want_arms if ck.get(f"{iid}|{a}") is None]
        if not todo:
            with lock:
                done_n[0] += 1
            _release_if_done(item["repo"])
            return
        gold_all, created = gold_files_from_patch(item.get("patch") or "")
        lang = REPO_LANGUAGE.get(item["repo"], "Unknown")
        task = task_text(item)
        try:
            view = corpora[item["repo"]].view(item["base_commit"])
        except Exception as e:
            err_msg = f"git: {type(e).__name__}: {e}"[:260]
            for arm in todo:
                ck.put(
                    f"{iid}|{arm}",
                    {
                        "instance_id": iid,
                        "repo": item["repo"],
                        "language": lang,
                        "created_at": item.get("created_at"),
                        "gold": gold_all,
                        "gold_created": created,
                        "arm": arm,
                        "ranked": [],
                        "returned": [],
                        "files_total": 0,
                        "files_swept": 0,
                        "scan_s": 0.0,
                        "gold_indexable": 0.0,
                        **score([], [], gold_all),
                        "latency_s": 0.0,
                        "cost_usd": 0.0,
                        "error": err_msg,
                    },
                )
            with lock:
                done_n[0] += 1
            log(f"[ERR] {iid}: {err_msg}")
            return

        existing_gold = [g for g in gold_all if g not in set(created)]
        base = {
            "instance_id": iid,
            "repo": item["repo"],
            "language": lang,
            "created_at": item.get("created_at"),
            "gold": gold_all,
            "gold_created": created,
            "files_total": len(view.files),
            "scan_s": round(view.scan_s, 3),
            "gold_indexable": round(sum(1 for g in gold_all if g in view.files) / len(gold_all), 4) if gold_all else 0.0,
            "gold_existing_indexable": round(sum(1 for g in existing_gold if g in view.files) / len(existing_gold), 4)
            if existing_gold else 1.0,
        }
        if "bm25" in todo:
            t0 = time.perf_counter()
            ranked = [p for p, _ in view.lexical.rank(task, 10)]
            rec = {
                **base,
                "arm": "bm25",
                "ranked": ranked,
                "returned": ranked[:RETURN_K],
                **score(ranked[:RETURN_K], ranked, gold_all),
                "latency_s": round(time.perf_counter() - t0, 3),
                "cost_usd": 0.0,
                "error": None,
            }
            ck.put(f"{iid}|bm25", rec)
        if "zerogrep_locate" in todo and sweeper is not None:
            gated = narrow_view(view, task)
            loc = Locator(PackConfig(root=REPO_ROOT, repo_name=item["repo"]), sweeper, None)
            loc.focus._view = gated
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                res = loc.locate(task, deep=False, refresh=False, tag=f"sweml:{iid[-10:]}")
            ranked = [p for p, _ in res.candidates[:10]]
            returned = list(res.paths)
            rec = {
                **base,
                "arm": "zerogrep_locate",
                "ranked": ranked,
                "returned": returned,
                **score(returned, ranked, gold_all),
                "files_swept": len(gated.files),
                "gold_swept": round(sum(1 for g in gold_all if g in gated.files) / len(gold_all), 4) if gold_all else 0.0,
                "candidate_scores": [[p, round(s, 4)] for p, s in res.candidates[:12]],
                "snap_input_tokens": res.snap.input_tokens,
                "snap_calls": res.snap.snap_calls,
                "latency_s": round(res.latency_s, 3),
                "cost_usd": round(res.cost_usd, 6),
                "error": res.error,
            }
            if not rec["error"]:
                ck.put(f"{iid}|zerogrep_locate", rec)

        with lock:
            done_n[0] += 1
            nd = done_n[0]
        _release_if_done(item["repo"])
        if nd <= 8 or nd % 20 == 0 or nd == len(items):
            loc_r = ck.get(f"{iid}|zerogrep_locate")
            bm_r = ck.get(f"{iid}|bm25")
            msg = f"[{nd}/{len(items)}] {item['repo']} ({lang}, gold={len(gold_all)})"
            if bm_r:
                msg += f" bm25@1={bm_r['acc@1']}"
            if loc_r:
                msg += f" loc@1={loc_r['acc@1']} @5={loc_r['acc@5']} F1={loc_r['f1']} t={loc_r['latency_s']}s ${loc_r['cost_usd']:.4f}"
            log(msg)

    log(f"SWE-bench Multilingual ({','.join(want_arms)}): {len(items)} tasks, workers={args.workers}, fp={locate_fingerprint()}")
    threading.stack_size(8 * 1024 * 1024)
    with ThreadPoolExecutor(max_workers=max(1, args.workers if need_snap else 8)) as ex:
        list(ex.map(run_one, items))

    all_runs: list[dict[str, Any]] = []
    for item in items:
        iid = item["instance_id"]
        for arm in ARMS:
            r = ck.get(f"{iid}|{arm}")
            if r is not None:
                all_runs.append(r)

    present_arms = [a for a in ARMS if any(r["arm"] == a for r in all_runs)]
    summary = summarize(all_runs, present_arms)
    complete = len(present_arms) == len(ARMS) and all(
        summary[a]["n"] == len(items) and summary[a]["errors"] == 0 for a in ARMS
    )
    cfg = {
        "dataset": DATASET,
        "split": "test",
        "instances": len(items),
        "distinct_repos": len(repos),
        "languages": dict(sorted(Counter(REPO_LANGUAGE.get(i["repo"], "Unknown") for i in items).items())),
        "created_at_min": dates[0] if dates else None,
        "created_at_max": dates[-1] if dates else None,
        "single_file_issues": sum(1 for i in items if len(gold_files_from_patch(i.get("patch") or "")[0]) == 1),
        "multi_file_issues": sum(1 for i in items if len(gold_files_from_patch(i.get("patch") or "")[0]) > 1),
        "candidate_rule": "every indexable non-test file (skip_reason_for_path is None, not is_test_path, <= 1 MiB); gated at 1,500 files",
        "locate_fingerprint": locate_fingerprint(),
        "snap_model": SNAP_MODEL,
        "savant_calls": 0,
    }
    data = envelope("public_swebench_multilingual", "measured" if complete else "partial", "test", {"repos": repos}, cfg)
    data.update(
        {
            "summary": summary,
            "runs": sorted(all_runs, key=lambda r: (r["instance_id"], r["arm"])),
            "ledger": str(ledger_path.relative_to(REPO_ROOT)),
        }
    )
    if not args.limit:
        write_result("public_swebench_multilingual.json", data)
    else:
        out_p = CACHE_DIR / "scratch" / f"public_swebench_multilingual_limit{args.limit}.json"
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {out_p}")

    for arm in present_arms:
        s = summary[arm]
        log(
            f"  {arm:16s}: Acc@1={s['acc@1']:.4f} Acc@3={s['acc@3']:.4f} Acc@5={s['acc@5']:.4f} "
            f"Acc@10={s['acc@10']:.4f} | All@5={s['all_acc@5']:.4f} | MRR={s['mrr@10']:.4f} "
            f"R={s['recall']:.4f} P={s['precision']:.4f} F1={s['f1']:.4f} | med={s['median_latency_s']}s "
            f"${s['mean_cost_usd']:.5f} err={s['errors']}"
        )


if __name__ == "__main__":
    main()
