"""Public benchmark - SWE-bench-Live (fresh 2024-2025 issues) file localization.

Directly addresses the SWE-bench Lite (2013-2023) contamination/saturation critique by evaluating on
`SWE-bench-Live/SWE-bench-Live` (`lite` split: 300 issues across 70 repositories, created 2024-10-01
to 2025-03-30, mixing 117 single-file and 183 multi-file patches).

Corpus    Each repository at `base_commit`, read strictly from bare git objects (zero checkout, zero
          execution, zero Docker, zero `test_patch` or future commit access). Candidates are every
          indexable non-test file under ZeroGrep's product path/content rules (`skip_reason_for_path`
          + `not is_test_path` + `decode_text` <= 1 MiB, covering 99.6% of existing gold patch files),
          behind `narrow_view` for repositories > 1,500 files.
Arms      bm25             Local BM25 over file bodies (top 5 returned; ranked top 10).
          zerogrep_locate  ZeroGrep `locate` in fast mode (Snap 1.3 only, no Savant call).
          zerogrep_precise Stored Snap top-10 reranked & narrowed with one low-effort Savant 1.4 call
                           (`zerogrep/tools/narrow.py`: `savant_first` ranking for Acc@k/MRR@10 and
                           `edit_context` returned set for Recall/Precision/F1).
Metrics   - File Acc@1/3/5/10 & MRR@10 (any gold file hit at k, plus exact all-gold Acc@k and the
            117-issue single-file subset for direct comparison with SWE-bench Lite).
          - Multi-file Recall, Precision, F1, Recall@5, Recall@10 (macro across all 300 issues).
          - Median latency (s/issue) and mean cost ($/issue).

Usage:
  python -m benchmarks.public_swebench_live_loc --arms bm25,zerogrep_locate --workers 2
  python -m benchmarks.public_swebench_live_loc --arms zerogrep_precise --savant-workers 8
  python -m benchmarks.public_swebench_live_loc  # runs all 3 arms in order (checkpointed, resumable)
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
from typing import Any

from benchmarks.common import CACHE_DIR, REPO_ROOT, Checkpoint, envelope, log, require_key, write_result
from benchmarks.public_swebench_loc import is_test_path

DATASET = "SWE-bench-Live/SWE-bench-Live"
DATA_DIR = CACHE_DIR / "swebench_live"
REPO_DIRS = (DATA_DIR / "repos", CACHE_DIR / "swebench" / "repos", CACHE_DIR / "contextbench" / "repos")
ISSUE_MAX_CHARS = 12_000
RETURN_K = 5
KS = (1, 3, 5, 10)
ARMS = ("bm25", "zerogrep_locate", "zerogrep_precise")
SHUFFLE_SEED = 0
TASK_TEMPLATE = (
    "Resolve the GitHub issue below in the `{repo}` repository by editing its library/project source files "
    "(not its tests).\n\n<issue>\n{issue}\n</issue>"
)
_GIT_ENV = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}


def load_lite() -> list[dict[str, Any]]:
    path = DATA_DIR / "lite.json"
    if not path.is_file():
        raise SystemExit(f"{path} missing — fetch SWE-bench-Live lite rows first.")
    items = sorted(json.loads(path.read_text(encoding="utf-8")), key=lambda i: i["instance_id"])
    random.Random(SHUFFLE_SEED).shuffle(items)
    return items


def gold_files_from_patch(patch: str) -> tuple[list[str], list[str]]:
    """Return (all_gold_files, newly_created_files) from unified git diff."""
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
    h.update(json.dumps([TASK_TEMPLATE, ISSUE_MAX_CHARS, RETURN_K, SHUFFLE_SEED, "swebench-live-v1"]).encode())
    return h.hexdigest()[:10]


@functools.cache
def precise_fingerprint() -> str:
    h = hashlib.sha256((REPO_ROOT / "zerogrep/tools/narrow.py").read_bytes())
    h.update(locate_fingerprint().encode())
    return h.hexdigest()[:10]


class LiveGitCorpus:
    """Reads indexable non-test files of a bare clone at `base_commit` (cached by blob SHA)."""

    def __init__(self, repo: str) -> None:
        self.repo = repo
        slug = repo.replace("/", "__")
        self.git_dir = next((d / f"{slug}.git" for d in REPO_DIRS if (d / f"{slug}.git").is_dir()), None)
        if self.git_dir is None:
            raise SystemExit(f"Missing bare clone for {repo} under {REPO_DIRS}")
        self._text: dict[str, str | None] = {}
        self._local: set[str] | None = None
        self._outline: dict[tuple[str, str], Any] = {}
        self._counts: dict[tuple[str, str], Counter[str]] = {}
        self._lock = threading.Lock()

    def _git(self, *args: str, data: bytes | None = None) -> bytes:
        return subprocess.run(
            ["git", "--git-dir", str(self.git_dir), *args],
            input=data,
            capture_output=True,
            check=True,
            timeout=900,
            env=_GIT_ENV,
        ).stdout

    def listing(self, commit: str) -> dict[str, str]:
        from zerogrep.packer.secrets import skip_reason_for_path

        out: dict[str, str] = {}
        for entry in self._git("ls-tree", "-r", "-z", commit).split(b"\0"):
            if not entry:
                continue
            meta, _, raw = entry.partition(b"\t")
            mode, kind, sha = meta.split()
            path = raw.decode("utf-8", "replace")
            if kind == b"blob" and mode != b"120000" and not is_test_path(path) and skip_reason_for_path(path) is None:
                out[path] = sha.decode()
        return out

    def _load(self, shas: list[str]) -> None:
        from zerogrep.packer.secrets import decode_text

        if self._local is None:
            listed = self._git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)", "--unordered")
            self._local = {ln[:40].decode() for ln in listed.split(b"\n") if ln.endswith(b" blob")}
        for sha in shas:
            if sha not in self._local:
                self._text[sha] = None
        todo = [s for s in shas if s in self._local]
        if not todo:
            return
        raw = self._git("cat-file", "--batch", data=("\n".join(todo) + "\n").encode())
        pos = 0
        for sha in todo:
            end = raw.index(b"\n", pos)
            size = int(raw[pos:end].split()[2])
            self._text[sha] = decode_text(raw[end + 1 : end + 1 + size])[0]
            pos = end + 1 + size + 1

    def texts_for(self, commit: str, paths: list[str]) -> dict[str, str]:
        with self._lock:
            listing = self.listing(commit)
            missing = sorted({listing[p] for p in paths if p in listing and listing[p] not in self._text})
            if missing:
                self._load(missing)
            return {p: self._text[listing[p]] for p in paths if p in listing and self._text[listing[p]] is not None}

    def view(self, commit: str) -> Any:
        from zerogrep.index.lexical import LexicalIndex, term_counts
        from zerogrep.index.skeleton import outline_file
        from zerogrep.tools.locate import RepoView

        t0 = time.perf_counter()
        with self._lock:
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
    """Score both ranking metrics (Acc@k, All-Found@k, MRR@10) and multi-file set metrics (R/P/F1)."""
    g = set(gold)
    a = set(returned)
    hit = len(g & a)
    recall = hit / len(g) if g else 0.0
    precision = hit / len(a) if a else 0.0
    f1 = (2 * recall * precision / (recall + precision)) if hit else 0.0

    # First gold hit rank (for Hit@k / MRR@10) and worst gold rank (for All-Found Acc@k)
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
        row["mean_candidate_files"] = round(st.mean(r["files_total"] for r in rs), 1)
        row["gated_tasks"] = sum(1 for r in rs if r.get("files_swept", r["files_total"]) < r["files_total"])
        if any(r.get("snap_input_tokens") for r in rs):
            row["mean_snap_input_tokens"] = int(st.mean(r.get("snap_input_tokens") or 0 for r in rs))
        if arm == "zerogrep_precise":
            row["fell_back"] = sum(1 for r in rs if r.get("fell_back"))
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
    ap.add_argument("--savant-workers", type=int, default=8, help="Savant precise reads in flight (max 10)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    want_arms = [a for a in args.arms.split(",") if a in ARMS]
    items = load_lite()
    if args.limit:
        items = items[: args.limit]
    dates = sorted(str(i.get("created_at") or "") for i in items if i.get("created_at"))
    repos = sorted({i["repo"] for i in items})
    corpora = {r: LiveGitCorpus(r) for r in repos}

    ledger_path = CACHE_DIR / "ledgers" / "public_swebench_live.jsonl"
    ck = Checkpoint(f"swebench_live_lite_{locate_fingerprint()}", resume=args.resume)
    ck_prec = Checkpoint(f"swebench_live_precise_{precise_fingerprint()}", resume=args.resume)

    need_snap = "zerogrep_locate" in want_arms
    need_savant = "zerogrep_precise" in want_arms
    if need_snap or need_savant:
        require_key()

    from zerogrep.config import SAVANT_MODEL, SNAP_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger

    ledger = Ledger(ledger_path)
    settings = Settings.from_env(REPO_ROOT)

    # Stage 1: BM25 + Snap-only locate
    if "bm25" in want_arms or need_snap:
        from zerogrep.packer.canonical import PackConfig
        from zerogrep.tools.locate import Locator
        from zerogrep.tools.scale import narrow_view
        from zerogrep.tools.sweep import SnapSweeper

        sweeper = None
        if need_snap:
            from zerogrep.clients.snap import SnapClient

            sweeper = SnapSweeper(SnapClient(settings, ledger=ledger, timeout_s=180), max_workers=32)

        stage1_arms = [a for a in ("bm25", "zerogrep_locate") if a in want_arms]
        done_n = [0]
        lock = threading.Lock()

        def run_stage1(item: dict[str, Any]) -> None:
            iid = item["instance_id"]
            todo = [a for a in stage1_arms if ck.get(f"{iid}|{a}") is None]
            if not todo:
                with lock:
                    done_n[0] += 1
                return
            gold_all, created = gold_files_from_patch(item.get("patch") or "")
            task = task_text(item)
            view = corpora[item["repo"]].view(item["base_commit"])
            existing_gold = [g for g in gold_all if g not in set(created)]
            base = {
                "instance_id": iid,
                "repo": item["repo"],
                "created_at": item.get("created_at"),
                "difficulty": item.get("difficulty"),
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
                    res = loc.locate(task, deep=False, refresh=False, tag=f"swelive:{iid[-10:]}")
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
            if nd <= 8 or nd % 20 == 0 or nd == len(items):
                loc_r = ck.get(f"{iid}|zerogrep_locate")
                bm_r = ck.get(f"{iid}|bm25")
                msg = f"[{nd}/{len(items)}] {item['repo']} (gold={len(gold_all)})"
                if bm_r:
                    msg += f" bm25@1={bm_r['acc@1']}"
                if loc_r:
                    msg += f" loc@1={loc_r['acc@1']} F1={loc_r['f1']} t={loc_r['latency_s']}s ${loc_r['cost_usd']:.4f}"
                log(msg)

        log(f"SWE-bench-Live stage 1 ({','.join(stage1_arms)}): {len(items)} issues, workers={args.workers}, fp={locate_fingerprint()}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers if need_snap else 8)) as ex:
            list(ex.map(run_stage1, items))

    # Stage 2: Savant 1.4 `--precise` rerank over stored Snap top-10
    if need_savant:
        from zerogrep.clients.savant import SavantClient
        from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

        savant = SavantClient(settings, ledger=ledger)
        done_p = [0]
        lock_p = threading.Lock()

        def run_precise(item: dict[str, Any]) -> None:
            iid = item["instance_id"]
            if ck_prec.get(iid) is not None:
                with lock_p:
                    done_p[0] += 1
                return
            base = ck.get(f"{iid}|zerogrep_locate")
            if base is None:
                return
            cands = [(p, float(s)) for p, s in (base.get("candidate_scores") or [])[:NARROW_MAX_FILES]]
            if not cands:
                cands = [(p, 1.0 / (idx + 1)) for idx, p in enumerate(base.get("ranked") or [])[:NARROW_MAX_FILES]]
            try:
                texts = corpora[item["repo"]].texts_for(item["base_commit"], [p for p, _ in cands])
                nres = narrow(savant, task_text(item), texts, cands, tag=f"swelivep:{iid[-8:]}")
                rec_n = nres.to_dict()
            except Exception as e:
                rec_n = {
                    "edit": [],
                    "context": [],
                    "why": {},
                    "shown": [],
                    "listed": [],
                    "usage": {},
                    "cost_usd": 0.0,
                    "latency_s": 0.0,
                    "cut_off": 0,
                    "error": f"harness: {type(e).__name__}: {e}"[:300],
                }
            if not rec_n["error"] or rec_n["error"].startswith(("narrow read cut off", "the narrow read kept")):
                ck_prec.put(iid, rec_n)
            with lock_p:
                done_p[0] += 1
                nd = done_p[0]
            if nd <= 8 or nd % 20 == 0 or nd == len(items):
                log(f"[precise {nd}/{len(items)}] {item['repo']}: edit={len(rec_n['edit'])} "
                    f"ctx={len(rec_n['context'])} t={rec_n['latency_s']}s ${rec_n['cost_usd']:.5f} err={rec_n['error']}")

        log(f"SWE-bench-Live stage 2 (zerogrep_precise): {len(items)} issues, workers={args.savant_workers}, fp={precise_fingerprint()}")
        with ThreadPoolExecutor(max_workers=max(1, args.savant_workers)) as ex:
            list(ex.map(run_precise, items))

    # Assemble all completed arms from checkpoints
    all_runs: list[dict[str, Any]] = []
    for item in items:
        iid = item["instance_id"]
        for arm in ("bm25", "zerogrep_locate"):
            r = ck.get(f"{iid}|{arm}")
            if r is not None:
                all_runs.append(r)
        base = ck.get(f"{iid}|zerogrep_locate")
        nr = ck_prec.get(iid)
        if base is not None and nr is not None:
            fell_back = bool(nr.get("error")) or not (nr.get("edit") or nr.get("context"))
            if fell_back:
                ranked_p = list(base["ranked"])
                returned_p = list(base["returned"])
            else:
                # savant_first ordering for Acc@k / MRR@10; edit_context set for multi-file R/P/F1
                seen: set[str] = set()
                ranked_p = []
                for grp in (nr.get("edit") or [], nr.get("context") or [], base["ranked"]):
                    for p in grp:
                        if p not in seen:
                            seen.add(p)
                            ranked_p.append(p)
                keep = set(nr.get("edit") or []) | set(nr.get("context") or [])
                returned_p = [p for p in ranked_p if p in keep] or list(base["returned"])
            keep_meta = {
                k: base[k]
                for k in (
                    "instance_id",
                    "repo",
                    "created_at",
                    "difficulty",
                    "gold",
                    "gold_created",
                    "files_total",
                    "files_swept",
                    "gold_indexable",
                    "gold_existing_indexable",
                )
                if k in base
            }
            all_runs.append(
                {
                    **keep_meta,
                    "arm": "zerogrep_precise",
                    "ranked": ranked_p[:10],
                    "returned": returned_p,
                    **score(returned_p, ranked_p[:10], base["gold"]),
                    "latency_s": round(base["latency_s"] + nr.get("latency_s", 0.0), 3),
                    "cost_usd": round(base["cost_usd"] + nr.get("cost_usd", 0.0), 6),
                    "locate_latency_s": base["latency_s"],
                    "narrow_latency_s": nr.get("latency_s", 0.0),
                    "fell_back": fell_back,
                    "narrow_error": nr.get("error"),
                    "error": None,
                }
            )

    present_arms = [a for a in ARMS if any(r["arm"] == a for r in all_runs)]
    summary = summarize(all_runs, present_arms)
    complete = len(present_arms) == len(ARMS) and all(summary[a]["n"] == len(items) and summary[a]["errors"] == 0 for a in ARMS)
    cfg = {
        "dataset": DATASET,
        "split": "lite",
        "instances": len(items),
        "distinct_repos": len(repos),
        "created_at_min": dates[0] if dates else None,
        "created_at_max": dates[-1] if dates else None,
        "single_file_issues": sum(1 for i in items if len(gold_files_from_patch(i.get("patch") or "")[0]) == 1),
        "multi_file_issues": sum(1 for i in items if len(gold_files_from_patch(i.get("patch") or "")[0]) > 1),
        "candidate_rule": "every indexable non-test file (skip_reason_for_path is None, not is_test_path, <= 1 MiB); gated at 1,500 files",
        "locate_fingerprint": locate_fingerprint(),
        "precise_fingerprint": precise_fingerprint(),
        "snap_model": SNAP_MODEL,
        "savant_model": SAVANT_MODEL,
        "policy_ranking": "savant_first",
        "policy_set": "edit_context",
    }
    data = envelope("public_swebench_live", "measured" if complete else "partial", "lite", {"repos": repos}, cfg)
    data.update({"summary": summary, "runs": sorted(all_runs, key=lambda r: (r["instance_id"], r["arm"])),
                 "ledger": str(ledger_path.relative_to(REPO_ROOT))})
    if not args.limit:
        write_result("public_swebench_live.json", data)
    else:
        out_p = CACHE_DIR / "scratch" / f"public_swebench_live_limit{args.limit}.json"
        out_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {out_p}")
    for arm in present_arms:
        s = summary[arm]
        sf = s.get("single_file_subset") or {}
        log(f"  {arm:17s}: Acc@1={s['acc@1']:.4f} Acc@5={s['acc@5']:.4f} MRR={s['mrr@10']:.4f} | "
            f"All@1={s['all_acc@1']:.4f} | R={s['recall']:.4f} P={s['precision']:.4f} F1={s['f1']:.4f} | "
            f"1-file@1={sf.get('acc@1', 0):.4f} | med={s['median_latency_s']}s ${s['mean_cost_usd']:.5f}")


if __name__ == "__main__":
    main()
