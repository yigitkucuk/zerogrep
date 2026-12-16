"""Other ways to find files, on the same issues as ZeroGrep: SWE-bench Live, Multilingual and Pro (hard).

`public_swebench_live_loc`, `public_swebench_multilingual` and `public_swebench_pro_loc` compare ZeroGrep with
BM25 only. This script runs the FastAPI test's other setups (Pillar 2) on the same tasks:

  rg_agent          Savant 1.4 with rg / find_files / read_file, 8 search turns, 64K tokens of tool output
  structural_agent  rg_agent plus ast-grep and a symbol map; its first call must use one of them
  lsp_agent         rg_agent plus go-to-definition / find-references (jedi, Python only)
  repomap_agent     rg_agent with an Aider-style ranked repo map in its first message (Python only)
  rag_64k           BM25 + TF-IDF retrieval into 64K tokens, then one Savant 1.4 read
  zerogrep_precise  Multilingual only: the Savant 1.4 read over ZeroGrep's stored Snap top 10 that the other
                    two benchmarks already have. Same frozen policy (`savant_first`, `edit_context`).

Same for every arm: the task text ZeroGrep got, and the same candidates (every indexable non-test file at
`base_commit`). The setups search all of them, without the 1,500-file gate ZeroGrep uses. They are asked for up
to 10 files, most likely first, so Acc@5 is not limited by a short answer. Savant runs at high effort, as in
the FastAPI test. Nothing was tuned on these tasks and every answer is kept, whichever arm wins.

Usage:
  python -m benchmarks.public_rivals --arms rg_agent,structural_agent
  python -m benchmarks.public_rivals --report      # write results/public_rivals.json from the checkpoint
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import statistics as st
import tempfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from benchmarks import code_intel
from benchmarks import public_swebench_live_loc as live
from benchmarks import public_swebench_multilingual as multi
from benchmarks import public_swebench_pro_loc as pro
from benchmarks.common import CACHE_DIR, REPO_ROOT, Checkpoint, envelope, log, require_key, write_result
from benchmarks.pillar2_pr_localization import (
    LSP_TOOLS,
    REPO_MAP_TOKENS,
    SEARCH_BASE_TOOLS,
    STRUCTURAL_TOOLS,
    TOOL_CHOICE_HINT,
)
from benchmarks.rg_agent import (
    MAX_TOOL_OUTPUT_CHARS,
    JsonActionExecutor,
    RepoTools,
    ToolDef,
    first_call_rule,
    run_agent,
)

KS = (1, 3, 5, 10)
TOP_N = 10
EFFORT = "high"
SEARCH_TURNS = 8
CONTEXT_BUDGET_TOKENS = 64_000
BENCHES = ("live", "multilingual", "pro")
ARMS = ("zerogrep_precise", "rg_agent", "rag_64k", "structural_agent", "repomap_agent", "lsp_agent")  # run order
PYTHON_ONLY = ("lsp_agent", "repomap_agent")
RAG_DIR = CACHE_DIR / "rivals_rag"

ASK = (f"Find the files that have to be edited. Answer with up to {TOP_N} existing file paths, ranked: the file most "
       "likely to be edited first. Use paths relative to the repository root and never invent one.")
AGENT_ROLE = "You find the files to edit for an issue, in a repository checked out at the working directory. "
RAG_SYSTEM = ("You find the files to edit for an issue. You are given retrieved excerpts of the repository; each <chunk> "
              "shows its file path and line-numbered lines. Respond only with JSON matching the schema.")
SCHEMA = {"type": "object", "properties": {"files": {"type": "array", "items": {"type": "string"}}},
          "required": ["files"], "additionalProperties": False}
AST_LANG = {"c": "c", "c++": "cpp", "go": "go", "java": "java", "javascript": "javascript", "js": "javascript",
            "typescript": "typescript", "ts": "typescript", "php": "php", "ruby": "ruby", "rust": "rust", "python": "python"}


# --------------------------------------------------------------------------------------
# Tasks and files
# --------------------------------------------------------------------------------------
def load(bench: str) -> list[dict[str, Any]]:
    mod = {"live": live, "multilingual": multi, "pro": pro}[bench]
    raw = live.load_lite() if bench == "live" else multi.load_test() if bench == "multilingual" else pro.load_tasks("hard")
    out = []
    for i in raw:
        gold, created = mod.gold_files_from_patch(i.get("patch") or "")
        lang = {"live": "python", "multilingual": multi.REPO_LANGUAGE.get(i["repo"], ""),
                "pro": i.get("repo_language") or ""}[bench].lower()
        out.append({"bench": bench, "id": i["instance_id"], "repo": i["repo"], "commit": i["base_commit"], "language": lang,
                    "task": pro.task_text(i, "full") if bench == "pro" else mod.task_text(i), "gold": gold, "created": created})
    return out


_CORPORA: dict[tuple[str, str], Any] = {}
_CORPORA_LOCK = threading.Lock()


def candidates(item: dict[str, Any]) -> dict[str, str]:
    """{path: text} of every file ZeroGrep could have returned for this task."""
    key = (item["bench"], item["repo"])
    with _CORPORA_LOCK:
        if key not in _CORPORA:
            cls = {"live": live.LiveGitCorpus, "multilingual": multi.MultilingualGitCorpus, "pro": pro.BareCorpus}[item["bench"]]
            _CORPORA[key] = cls(item["repo"])
        corpus = _CORPORA[key]
    if item["bench"] == "pro":
        return corpus.files(item["commit"])
    with corpus._lock:
        if item["bench"] == "live":
            listing = corpus.listing(item["commit"])
            missing = sorted({s for s in listing.values() if s not in corpus._text})
            if missing:
                corpus._load(missing)
            files = {p: corpus._text[s] for p, s in listing.items()}
        else:
            git_dir = corpus._resolve_dir(item["commit"])
            listing = corpus.listing(git_dir, item["commit"])
            missing = sorted({s for s in listing.values() if (git_dir, s) not in corpus._text})
            if missing:
                corpus._load(git_dir, missing)
            files = {p: corpus._text[(git_dir, s)] for p, s in listing.items()}
        corpus._text.clear()  # 111 repositories do not fit in memory together
    return {p: t for p, t in files.items() if t is not None}


def _walk(root: Path, suffix: str = "") -> list[str]:
    root = Path(root)
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and p.name.endswith(suffix))


# The checked-out trees here are plain folders, not git clones, so files are listed from disk.
code_intel._py_files = lambda roots: {rel: base / rel for base in roots.values() for rel in _walk(base, ".py")}


class TreeTools(RepoTools):
    """The FastAPI test's tools on a plain folder, with ast-grep and the symbol map in the repository's language."""

    def __init__(self, root: Path, language: str) -> None:
        super().__init__(root)
        self.language = language
        self._files: list[str] | None = None

    def _all_files(self) -> list[str]:
        if self._files is None:
            self._files = _walk(self.root)
        return self._files

    def ast_grep(self, a: dict[str, Any]) -> str:
        return super().ast_grep({**a, "lang": a.get("lang") or AST_LANG.get(self.language, "python")})

    def symbol_map(self, a: dict[str, Any]) -> str:
        if self.language == "python":
            return super().symbol_map(a)
        import re

        from zerogrep.index.outline_code import definitions

        prefix, query = str(a.get("path") or "").strip().strip("/"), str(a.get("query") or "").strip()
        try:
            rx = re.compile(query, re.I) if query else None
        except re.error as e:
            return f"error: bad query regex: {e}"
        body = ""
        for f in self._all_files():
            if prefix and f != prefix and not f.startswith(prefix + "/"):
                continue
            syms = definitions(f, (self.root / f).read_text(errors="replace").split("\n"))
            rows = [f"  L{s[0]} {s[-1].strip()[:200]}" for s in syms if rx is None or rx.search(" ".join(map(str, s[1:])))]
            if rows:
                body += f + "\n" + "\n".join(rows) + "\n"
            if len(body) > MAX_TOOL_OUTPUT_CHARS:
                return body[:MAX_TOOL_OUTPUT_CHARS].rsplit("\n", 1)[0] + "\n…[map truncated: narrow it with a deeper path or a query regex]"
        return body or "no matching symbols"

    def defs(self, names: list[str]) -> list[ToolDef]:
        out = super().defs(names)
        if self.language != "python":
            for d in out:
                d.description = d.description.replace("every Python file", "every source file").replace(
                    "(e.g. 'def $F($$$ARGS): $$$BODY', '$APP.include_router($$$)')", "(e.g. '$OBJ.method($$$)')")
                if d.name == "ast_grep":
                    d.description += f" Patterns are parsed as {self.language}."
        return out


def clean(paths: Any, files: Any, root: str = "") -> list[str]:
    """Ranked, unique, existing paths from a model's answer."""
    out: list[str] = []
    for p in paths if isinstance(paths, list) else []:
        p = str(p.get("file") or p.get("path") or "") if isinstance(p, dict) else str(p)
        p = p.strip().strip("`").split(":")[0]
        if root and p.startswith(root + "/"):
            p = p[len(root) + 1:]
        for pre in ("./", "a/", "b/", "/"):
            if p not in files and p.startswith(pre) and p[len(pre):] in files:
                p = p[len(pre):]
        if p in files and p not in out:
            out.append(p)
    return out[:TOP_N]


# --------------------------------------------------------------------------------------
# Arms
# --------------------------------------------------------------------------------------
class Timed:
    """Savant client that adds up the time spent waiting for a free slot or a retry, so it is not timed as work."""

    def __init__(self, savant: Any) -> None:
        self.savant, self.wait_s = savant, 0.0

    def complete(self, *a: Any, **k: Any) -> Any:
        t0 = time.perf_counter()
        res = self.savant.complete(*a, **k)
        self.wait_s += max(0.0, time.perf_counter() - t0 - res.latency_s)
        return res


def run_search_agent(savant: Any, item: dict[str, Any], arm: str, root: Path, files: dict[str, str]) -> dict[str, Any]:
    tools = TreeTools(root, item["language"])
    extra = {"structural_agent": STRUCTURAL_TOOLS, "lsp_agent": LSP_TOOLS}.get(arm, ())
    defs = tools.defs([*SEARCH_BASE_TOOLS, *extra])
    defs.append(ToolDef("finish", f"Submit the answer: {{files: [up to {TOP_N} paths, most likely first]}}", SCHEMA["properties"],
                        ["files"], lambda a: "ok"))
    timed = Timed(savant)
    ex = JsonActionExecutor("subq", effort=EFFORT, savant=timed)
    t0 = time.perf_counter()
    user = item["task"] + "\n\n" + ASK
    if arm == "repomap_agent":
        rmap = code_intel.RepoMap(root).render(item["task"], REPO_MAP_TOKENS)
        user = ("<repo_map note=\"files ranked by PageRank over the reference graph, personalised to this request; "
                "signatures only\">\n" + rmap + "\n</repo_map>\n\n" + user)
        t0 = time.perf_counter()  # building the map is indexing; only answering is timed, as for every arm
    if extra:
        ex.first_tools = list(extra)
        user += "\n\n" + first_call_rule(list(extra))
    run = run_agent(ex, AGENT_ROLE + TOOL_CHOICE_HINT + " " + ASK, user, defs, max_turns=SEARCH_TURNS + 1,
                    context_budget_tokens=CONTEXT_BUDGET_TOKENS)
    ranked = clean((run.finish_args or {}).get("files"), files, str(root))
    return {"ranked": ranked, "latency_s": round(time.perf_counter() - t0 - timed.wait_s, 3), "cost_usd": round(run.cost_usd or 0.0, 6),
            "turns": run.turns, "tool_calls": run.tool_calls, "input_tokens": run.input_tokens, "answered": run.finish_args is not None,
            "error": run.error}


def rag_context(item: dict[str, Any]) -> float:
    """Build the BM25 + TF-IDF context in a worker process (pure CPU) and cache it."""
    from benchmarks.rag_baseline import HybridRAG

    out = RAG_DIR / item["bench"] / f"{hashlib.sha256(item['id'].encode()).hexdigest()[:20]}.json"
    if out.exists():
        return 0.0
    files = candidates(item)
    rag = HybridRAG(files)
    t0 = time.perf_counter()
    chunks = rag.retrieve(item["task"], CONTEXT_BUDGET_TOKENS)
    sec = time.perf_counter() - t0
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(f".{os.getpid()}")
    tmp.write_text(json.dumps({"context": rag.render_context(chunks), "paths": sorted(files), "retrieval_s": round(sec, 3)}))
    tmp.replace(out)
    return sec


def run_rag(savant: Any, item: dict[str, Any]) -> dict[str, Any]:
    got = json.loads((RAG_DIR / item["bench"] / f"{hashlib.sha256(item['id'].encode()).hexdigest()[:20]}.json").read_text())
    res = savant.complete([{"role": "system", "content": RAG_SYSTEM},
                           {"role": "user", "content": f"{got['context']}\n\n{item['task']}\n\n{ASK}"}],
                          schema=("ranked_files", SCHEMA), reasoning_effort=EFFORT, tag=f"rivals:rag:{item['id'][-12:]}")
    return {"ranked": clean((res.parsed or {}).get("files"), set(got["paths"])), "latency_s": round(res.latency_s + got["retrieval_s"], 3),
            "cost_usd": round(res.cost_usd, 6), "input_tokens": res.usage.prompt_tokens, "answered": res.parsed is not None, "error": None}


def run_precise(savant: Any, item: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

    cands = [(p, float(s)) for p, s in (base.get("candidate_scores") or [])[:NARROW_MAX_FILES]]
    files = candidates(item)
    n = narrow(savant, item["task"], {p: files[p] for p, _ in cands if p in files}, cands, tag=f"rivals:prec:{item['id'][-8:]}").to_dict()
    if n["error"] and not n["error"].startswith(("narrow read cut off", "the narrow read kept")):
        return {"error": n["error"]}
    edit, context = n.get("edit") or [], n.get("context") or []
    fell_back = bool(n["error"]) or not (edit or context)
    ranked = list(base["ranked"]) if fell_back else list(dict.fromkeys([*edit, *context, *base["ranked"]]))
    returned = list(base["returned"]) if fell_back else list(dict.fromkeys([*edit, *context]))
    return {"ranked": ranked[:TOP_N], "returned": returned, "latency_s": round(base["latency_s"] + n["latency_s"], 3),
            "cost_usd": round(base["cost_usd"] + n["cost_usd"], 6), "answered": True, "fell_back": fell_back, "error": None}


# --------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------
def wants(item: dict[str, Any], arm: str) -> bool:
    if arm == "zerogrep_precise":
        return item["bench"] == "multilingual"
    # Pro mixes languages: a Python-only setup could not answer 31 of its 51 tasks, so it is left out there.
    return arm not in PYTHON_ONLY or item["bench"] == "live"


def fingerprint() -> str:
    blob = [ASK, AGENT_ROLE, RAG_SYSTEM, SCHEMA, EFFORT, SEARCH_TURNS, CONTEXT_BUDGET_TOKENS, REPO_MAP_TOKENS, TOOL_CHOICE_HINT]
    return hashlib.sha256(json.dumps(blob, sort_keys=True).encode()).hexdigest()[:10]


def report(ck: Checkpoint) -> None:
    runs, summary = [], {}
    for bench in BENCHES:
        items = load(bench)
        for arm in ARMS:
            rs = []
            for it in items:
                r = ck.get(f"{bench}|{arm}|{it['id']}") if wants(it, arm) else None
                if r:
                    s = live.score(r.get("returned") or r["ranked"], r["ranked"], it["gold"])
                    rs.append({"bench": bench, "arm": arm, "instance_id": it["id"], "repo": it["repo"], "language": it["language"],
                               "gold": it["gold"], **r, **s})
            if not rs:
                continue
            runs += rs
            summary.setdefault(bench, {})[arm] = {
                "n": len(rs), "expected": len(items),
                **{f"acc@{k}": round(sum(r[f"acc@{k}"] for r in rs) / len(rs), 4) for k in KS},
                "mrr@10": round(st.mean(r["rr"] for r in rs), 4), "f1": round(st.mean(r["f1"] for r in rs), 4),
                "median_latency_s": round(st.median(r["latency_s"] for r in rs), 3),
                "mean_cost_usd": round(st.mean(r["cost_usd"] for r in rs), 6),
                "total_cost_usd": round(sum(r["cost_usd"] for r in rs), 4),
                "no_answer": sum(1 for r in rs if not r["ranked"])}
    done = all(a["n"] == a["expected"] for b in summary.values() for a in b.values())
    data = envelope("public_rivals", "measured" if done and summary else "partial", "all", {"benchmarks": list(BENCHES)},
                    {"fingerprint": fingerprint(), "effort": EFFORT, "search_turns": SEARCH_TURNS, "pro_input": "full task prompt",
                     "context_budget_tokens": CONTEXT_BUDGET_TOKENS, "model": "subq-savant-1.4"})
    write_result("public_rivals.json", {**data, "summary": summary, "runs": runs})
    for bench, arms in summary.items():
        for arm, s in arms.items():
            log(f"{bench:13s} {arm:17s} n={s['n']}/{s['expected']} Acc@1={s['acc@1']:.4f} Acc@5={s['acc@5']:.4f} F1={s['f1']:.4f} "
                f"med={s['median_latency_s']}s ${s['mean_cost_usd']:.5f} none={s['no_answer']}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--benches", default=",".join(BENCHES))
    ap.add_argument("--workers", type=int, default=10, help="tasks in flight (Savant allows 10 calls at once)")
    ap.add_argument("--cpu", type=int, default=4, help="processes building RAG contexts")
    ap.add_argument("--limit", type=int, default=0, help="tasks per benchmark, for a smoke test")
    ap.add_argument("--report", action="store_true", help="only write the result file")
    args = ap.parse_args(argv)
    ck = Checkpoint(f"public_rivals_{fingerprint()}")
    if args.report:
        return report(ck)
    require_key()

    from zerogrep.clients.savant import SavantClient
    from zerogrep.config import Settings
    from zerogrep.telemetry.ledger import Ledger

    savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=Ledger(CACHE_DIR / "ledgers" / "public_rivals.jsonl"))
    arms = [a for a in ARMS if a in args.arms.split(",")]
    items = [i for b in BENCHES if b in args.benches.split(",") for i in load(b)[:args.limit or None]]
    jobs = [(i, a) for a in arms for i in items if wants(i, a) and ck.get(f"{i['bench']}|{a}|{i['id']}") is None]
    stored = Checkpoint("swebench_multilingual") if "zerogrep_precise" in arms else None
    pool = ProcessPoolExecutor(args.cpu) if "rag_64k" in arms else None
    contexts = {i["id"]: pool.submit(rag_context, i) for i, a in jobs if a == "rag_64k"} if pool else {}
    log(f"{len(jobs)} runs, arms {arms}, {args.workers} in flight, fp={fingerprint()}")
    lock, n, spent = threading.Lock(), [0], [0.0]

    def one(job: tuple[dict[str, Any], str]) -> None:
        item, arm = job
        rec: dict[str, Any] = {"error": "not run"}
        root = None
        for _ in range(2):  # a failed call or a missing answer gets one more try
            try:
                if arm == "rag_64k":
                    contexts[item["id"]].result()
                    rec = run_rag(savant, item)
                elif arm == "zerogrep_precise":
                    base = stored.get(f"{item['id']}|zerogrep_locate") if stored else None
                    if base is None:
                        raise RuntimeError("no stored Snap ranking")
                    rec = run_precise(savant, item, base)
                else:
                    files = candidates(item)
                    if root is None:
                        root = Path(tempfile.mkdtemp(prefix="zgrivals_")).resolve()
                        for p, text in files.items():
                            (root / p).parent.mkdir(parents=True, exist_ok=True)
                            (root / p).write_text(text)
                    rec = run_search_agent(savant, item, arm, root, files)
            except Exception as e:
                rec = {"error": f"{type(e).__name__}: {e}"[:300]}
            if not rec.get("error") and rec.get("ranked"):
                break
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        if not rec.get("error"):  # failed runs are not stored: run the command again to repeat them
            ck.put(f"{item['bench']}|{arm}|{item['id']}", rec)
        with lock:
            n[0] += 1
            spent[0] += rec.get("cost_usd") or 0.0
            if rec.get("error") or n[0] <= 5 or n[0] % 25 == 0 or n[0] == len(jobs):
                first = bool(rec.get("ranked") and rec["ranked"][0] in item["gold"])
                log(f"[{n[0]}/{len(jobs)}] {item['bench']} {arm} {item['id'][:40]} hit@1={first} t={rec.get('latency_s')}s "
                    f"total=${spent[0]:.2f} err={rec.get('error')}")

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as tp:
        list(tp.map(one, jobs))
    if pool:
        pool.shutdown()


if __name__ == "__main__":
    main()
