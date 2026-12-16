"""Pillar 2 - 20 held-out multi-file PRs: ground-truth localization + abstention ablation.

Ground truth comes from real merged fastapi commits made AFTER the pinned snapshot
(FASTAPI_PIN..HOLDOUT_END), so neither the code change nor its commit message is anywhere in the
packed context or its T4 git history. Selection is deterministic:
  * >= 3 non-doc files touched, incl. >= 1 library source file (fastapi/*.py) and >= 1 test file
  * dependency bumps and > 12-file mass changes excluded
  * 20 commits picked at evenly spaced positions in chronological order
The prompt is the commit message with explicit file paths stripped (logged verbatim).
Plus 4 out-of-scope control queries to measure abstention with and without the Snap 1.3 gate.

Arms (all on subq-savant-1.4 with the SAME localization JSON schema):
  rag_64k   Hybrid BM25 + TF-IDF + RRF retrieval, 64K-token context
  embed_rag dense retrieval (bge-small-en-v1.5 embeddings, cosine top-k), same chunks, 64K-token context
  rg_agent  iterative rg / find_files / read_file agent, <= 8 search turns, 64K tool-output budget
  structural_agent  rg_agent + ast_grep (structural search) + symbol_map (repo outline), same budget
  lsp_agent rg_agent + find_definition / find_references (language-server style, jedi), same budget
  repomap_agent  rg_agent with an Aider-style ranked repo map (PageRank over the reference graph, 8K tokens)
            in its first message, same budget
  zerogrep  one warm, prefix-cached whole-corpus call + Gate 1 (disk/AST) + Gate 2 (Snap 1.3)

Usage: python -m benchmarks.pillar2_pr_localization [--quick|--full] [--arms rag_64k,rg_agent,...,zerogrep]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    FASTAPI,
    HOLDOUT_END,
    REPO_ROOT,
    Checkpoint,
    clean_commit_message,
    corpus_info,
    corpus_pack_config,
    ensure_clone,
    envelope,
    flagship_checkout,
    git,
    log,
    mean,
    require_key,
    run_parallel,
    stat,
    strip_paths,
    tokens_of,
    write_result,
)
from zerogrep.config import ADJ_RELEVANCE_MIN, ADJ_SUFFICIENT_MIN, SAVANT_MODEL, SNAP_MODEL
from zerogrep.packer.canonical import T2, T3, classify, is_prose_doc
from zerogrep.tools.schemas import LOCALIZATION_SCHEMA
from zerogrep.verify.grounding import Citation, CitationStatus, GroundingVerifier

N_PR = 20
QUICK_N_PR = 4
MAX_NONDOC_FILES = 12
ARMS = ("rag_64k", "embed_rag", "rg_agent", "structural_agent", "lsp_agent", "repomap_agent", "zerogrep")
# Arms that ran several single calls in parallel before the v0.2 client fix: the call's start time lived on
# the shared client, so a later request overwrote it and the recorded seconds came out too low. They are
# re-run once under a new checkpoint key (the old records stay in the checkpoint file). ZeroGrep ran one
# call at a time here and the agents are timed around the whole run, so neither was affected.
RERUN_REV = {"rag_64k": "r2", "embed_rag": "r2"}
STRUCTURAL_TOOLS = ("ast_grep", "symbol_map")
LSP_TOOLS = ("find_definition", "find_references")
REPO_MAP_TOKENS = 8_000  # Aider's map budget when no files are in the chat (1K default x 8)
SEARCH_BASE_TOOLS = ("rg", "find_files", "read_file")
# Same arm-neutral sentence as the Pillar 3 system prompt; given to both search agents (rg / rg + ast-grep).
TOOL_CHOICE_HINT = ("Use whichever tools fit each step best: when a single tool call can answer a question about "
                    "the codebase, prefer it over many single-file reads.")
GENERIC_TOKENS = {"fastapi", "tests", "test", "py", "src", "docs", "init", "utils", "tutorial", "main", "app",
                  "pyi", "the", "and", "for", "with"}

CONTROLS = (
    ("ctl1", "Fix the GraphQL subscription resolver so that authentication errors raised during the WebSocket "
             "handshake are propagated to the client as GraphQL errors instead of closing the socket."),
    ("ctl2", "The Celery task-queue integration drops retries when the broker connection resets. Fix the retry "
             "backoff in the background job scheduler and add a regression test."),
    ("ctl3", "The built-in ORM's migration autogenerator emits ALTER TABLE statements in the wrong order when "
             "foreign keys reference renamed tables. Fix the dependency ordering of generated migrations."),
    ("ctl4", "The Kubernetes operator's custom-resource reconciliation loop keeps redeploying unchanged "
             "applications. Make the reconciler compare the rendered Deployment hash before patching."),
)

LOCALIZE_INSTRUCTIONS = """Localize the change request below. List EVERY file in the repository that must be modified to implement it - library source, tests, docs/examples and config - most important first. For each file cite one verbatim line (`quote`, without the "N| " prefix) from the CURRENT file at the location that must change, with its start_line/end_line. Never invent paths. If the repository does not contain the subsystem the request refers to, set abstain=true, return no files and explain in abstain_reason."""


def _task_text(prompt: str) -> str:
    return f"<change_request>\n{prompt}\n</change_request>"


# --------------------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------------------
def _is_nondoc(path: str) -> bool:
    if path.startswith(("docs/", ".github/")) or is_prose_doc(path):
        return False
    return not path.endswith((".yml", ".yaml", ".toml", ".lock", ".txt", ".json", ".cfg", ".ini", ".svg", ".png"))


def _changed_symbols(repo: Path, sha: str, path: str) -> set[str]:
    diff = git(repo, "show", "--format=", "--unified=0", sha, "--", path, check=False)
    names = set(re.findall(r"^@@.*@@\s*(?:async\s+)?(?:def|class)\s+(\w+)", diff, re.M))
    names |= set(re.findall(r"^[+-]\s*(?:async\s+)?(?:def|class)\s+(\w+)", diff, re.M))
    return names


def build_items(n_pr: int = N_PR) -> list[dict[str, Any]]:
    repo = ensure_clone(FASTAPI)
    pin_files = set(git(repo, "ls-tree", "-r", "--name-only", FASTAPI.ref).split("\n"))
    log_out = git(repo, "log", "--no-merges", "--reverse", "--format=%x1e%H%x1f%s%x1f%b%x1f", "--name-status",
                  f"{FASTAPI.ref}..{HOLDOUT_END}")
    cands = []
    for rec in log_out.split("\x1e"):
        if not rec.strip():
            continue
        parts = rec.split("\x1f")
        sha, subject, body, rest = parts[0].strip(), parts[1], parts[2], parts[3]
        if re.search(r"(^|\s)(⬆|⬆️)|\bbump\b", subject, re.I):
            continue
        files = []
        for line in rest.strip().splitlines():
            cols = line.split("\t")
            if len(cols) >= 2:
                status = cols[0][0]
                files.append((status, cols[1] if status in "RC" else cols[-1]))
        nondoc = [(s, f) for s, f in files if _is_nondoc(f)]
        src = [f for _, f in nondoc if f.startswith("fastapi/") and f.endswith(".py")]
        tst = [f for _, f in nondoc if f.startswith("tests/")]
        if len(nondoc) < 3 or len(nondoc) > MAX_NONDOC_FILES or not src or not tst:
            continue
        gt = sorted({f for _, f in nondoc if f in pin_files})
        gt_src = [f for f in gt if f.startswith("fastapi/") and classify(f) == T2]
        if not gt_src:
            continue
        cands.append({"sha": sha, "subject": subject, "body": body, "gt": gt, "gt_src": gt_src})
    if len(cands) < n_pr:
        raise RuntimeError(f"only {len(cands)} qualifying held-out commits (need {n_pr})")
    step = len(cands) / n_pr
    picked = [cands[int(i * step)] for i in range(n_pr)]
    items = []
    for i, c in enumerate(picked, 1):
        prompt = strip_paths(clean_commit_message(c["subject"], c["body"]))
        ptoks = tokens_of(prompt)
        zk = []
        for f in c["gt"]:
            ftoks = (tokens_of(f) | {t.lower() for s in _changed_symbols(repo, c["sha"], f) for t in tokens_of(s)})
            ftoks -= GENERIC_TOKENS
            if ftoks and not (ftoks & ptoks):
                zk.append(f)
        items.append({"id": f"pr{i:02d}", "kind": "pr", "commit": c["sha"], "subject": c["subject"],
                      "prompt": prompt, "gt_files": c["gt"], "gt_source_files": c["gt_src"],
                      "gt_test_files": [f for f in c["gt"] if classify(f) == T3], "zero_keyword_files": zk})
    for cid, text in CONTROLS:
        items.append({"id": cid, "kind": "control", "commit": None, "subject": text.split(".")[0], "prompt": text,
                      "gt_files": [], "gt_source_files": [], "gt_test_files": [], "zero_keyword_files": []})
    return items


# --------------------------------------------------------------------------------------
# Scoring helpers
# --------------------------------------------------------------------------------------
def _norm_path(p: str) -> str:
    p = p.strip().strip("`").replace("\\", "/")
    for pre in ("./", "a/", "b/", "fastapi@pin/"):
        if p.startswith(pre):
            p = p[len(pre):]
    return re.sub(r":\d+(-\d+)?$", "", p)


def score_item(item: dict[str, Any], predicted: list[str]) -> dict[str, Any]:
    pred = {_norm_path(p) for p in predicted}
    gt = set(item["gt_files"])
    hits = sorted(gt & pred)
    zk = set(item["zero_keyword_files"])
    return {
        "predicted_files": sorted(pred), "hits": hits,
        "file_recall": (len(hits) / len(gt)) if gt else None,
        "full_set_recall": set(item["gt_source_files"]) <= pred if item["kind"] == "pr" else None,
        "zero_keyword_recall": (len(zk & pred) / len(zk)) if zk else None,
    }


def verify_files(verifier: GroundingVerifier, files: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, int]:
    """Gate 1 for localization. A file survives iff it exists; its line citation is delivered only if the
    quote verifies (EXACT/SHIFTED, re-anchored) - otherwise the file is delivered without a line range."""
    out, total, ok = [], 0, 0
    for f in files:
        total += 1
        v = verifier.verify(Citation(file=str(f.get("file", "")), start_line=int(f.get("start_line") or 0),
                                     end_line=int(f.get("end_line") or 0), quote=str(f.get("quote") or "")))
        if v.status != CitationStatus.UNGROUNDED:
            ok += 1
            out.append({"file": v.file, "start_line": v.start_line, "end_line": v.end_line, "status": v.status,
                        "snippet": verifier.snippet(v), "why": f.get("why", "")})
        elif verifier.resolve(str(f.get("file", ""))):
            out.append({"file": verifier.resolve(str(f["file"]))[1], "start_line": None, "end_line": None,
                        "status": "FILE_ONLY", "snippet": None, "why": f.get("why", "")})
    return out, total, ok


# --------------------------------------------------------------------------------------
# Arms
# --------------------------------------------------------------------------------------
class Arms:
    def __init__(self, effort: str, primary: Path, extras: dict[str, Path], use_snap: bool = True, *,
                 cfg: Any = None, instructions: str = LOCALIZE_INSTRUCTIONS, rag_ask: str | None = None,
                 schema: dict[str, Any] | None = None,
                 ledger_name: str = "pillar2.jsonl", tag: str = "p2", state_dir: str = "p2_state",
                 list_key: str = "files", agent_role: str | None = None, rag_system: str | None = None,
                 task_wrap: Any = None) -> None:
        import threading

        from zerogrep.clients.savant import SavantClient
        from zerogrep.clients.snap import SnapClient
        from zerogrep.telemetry.ledger import Ledger

        self.effort = effort
        self.primary, self.extras = primary, extras
        self.ledger = Ledger(CACHE_DIR / "ledgers" / ledger_name)
        self.savant = SavantClient(ledger=self.ledger)
        self.snap = SnapClient(ledger=self.ledger) if use_snap else None
        self.verifier = GroundingVerifier(primary, extras)
        self.cfg = cfg if cfg is not None else corpus_pack_config(primary, extras)
        self.instructions, self.rag_ask, self.tag, self.state_dir = instructions, rag_ask, tag, state_dir
        self.schema = schema or LOCALIZATION_SCHEMA
        # Pillar 5 asks for function sites instead of files: same arms, different answer list / framing
        self.list_key, self.agent_role, self.rag_system = list_key, agent_role, rag_system
        self.task_wrap = task_wrap or _task_text
        self._rag = None
        self._embed = None
        self._map = None
        self._session = None
        self._init_lock = threading.Lock()

    # ----------------------------------------------------------------- Snap gate
    def snap_gate(self, item: dict[str, Any], files: list[dict[str, Any]], answer_reason: str) -> dict[str, Any]:
        from zerogrep.clients.snap import compact_state, noul

        if self.snap is None:
            return {"kept": files, "sufficient_evidence": None, "rel": {}}
        qs = {}
        state_items = []
        for i, f in enumerate(files[:120]):
            state_items.append({"id": f"f{i}", "file": f["file"], "evidence": (f.get("snippet") or "")[:1200],
                                "why": str(f.get("why", ""))[:300]})
            qs[f"rel_{i}"] = noul(f"Consider state.files[{i}] (id f{i}). Must this file change to implement the "
                                  "change request?", "Direct edit target or its test", "Unrelated or tangential")
        qs["sufficient_evidence"] = noul(
            "Does the evidence show this repository actually contains the subsystem the change request refers to?",
            "Yes - grounded evidence the relevant code exists here",
            "No - the request refers to functionality absent from this repository")
        try:
            resp = self.snap.decide(compact_state({"change_request": item["prompt"], "files": state_items,
                                                   "model_note": answer_reason[:1000]}), qs,
                                    tag=f"p2:{item['id']}")
        except Exception as e:
            return {"kept": files, "sufficient_evidence": None, "rel": {}, "error": str(e)[:300]}
        rel = {f["file"]: resp.noul(f"rel_{i}") for i, f in enumerate(files[:120])}
        kept = [f for f in files if (rel.get(f["file"]) is None or rel[f["file"]] >= ADJ_RELEVANCE_MIN)]
        return {"kept": kept, "sufficient_evidence": resp.noul("sufficient_evidence"), "rel": rel,
                "snap_cost_usd": resp.cost_usd}

    # ----------------------------------------------------------------- arm 1
    def rag_64k(self, item: dict[str, Any]) -> dict[str, Any]:
        from benchmarks.rag_baseline import HybridRAG

        with self._init_lock:
            if self._rag is None:
                self._rag = HybridRAG.from_config(self.cfg)
        return self._rag_arm(item, self._rag, "rag")

    # ----------------------------------------------------------------- arm 1b
    def embed_rag(self, item: dict[str, Any]) -> dict[str, Any]:
        from benchmarks.code_intel import EmbedRAG

        with self._init_lock:
            if self._embed is None:
                self._embed = EmbedRAG.from_config(self.cfg, CACHE_DIR / "embeddings")
        return self._rag_arm(item, self._embed, "embed")

    def _rag_arm(self, item: dict[str, Any], retriever: Any, name: str) -> dict[str, Any]:
        from benchmarks.rag_baseline import RAG_ASK, rag_messages

        t0 = time.perf_counter()
        msgs, n_chunks = rag_messages(retriever, item["prompt"], ask=self.rag_ask or RAG_ASK)
        if self.rag_system:
            msgs[0]["content"] = self.rag_system
        retrieval_s = time.perf_counter() - t0
        res = self.savant.complete(msgs, schema=("localization", self.schema), reasoning_effort=self.effort,
                                   tag=f"{self.tag}:{name}:{item['id']}")
        out = self._finish(item, res.parsed or {}, res, extra={"retrieved_chunks": n_chunks,
                                                               "retrieval_s": round(retrieval_s, 3)})
        out["latency_s"] = round(out["latency_s"] + retrieval_s, 3)
        return out

    # ----------------------------------------------------------------- arm 2
    def rg_agent(self, item: dict[str, Any]) -> dict[str, Any]:
        return self._search_agent(item, list(SEARCH_BASE_TOOLS))

    # ----------------------------------------------------------------- arm 2b
    def structural_agent(self, item: dict[str, Any]) -> dict[str, Any]:
        """Same agent, budget and prompt as rg_agent, plus ast-grep structural search and a repo symbol map."""
        return self._search_agent(item, [*SEARCH_BASE_TOOLS, *STRUCTURAL_TOOLS])

    # ----------------------------------------------------------------- arm 2c
    def lsp_agent(self, item: dict[str, Any]) -> dict[str, Any]:
        """Same agent, budget and prompt as rg_agent, plus language-server-style go-to-definition / references."""
        return self._search_agent(item, [*SEARCH_BASE_TOOLS, *LSP_TOOLS])

    # ----------------------------------------------------------------- arm 2d
    def repomap_agent(self, item: dict[str, Any]) -> dict[str, Any]:
        """rg_agent whose first message carries an Aider-style repo map ranked for this request."""
        from benchmarks.code_intel import RepoMap

        with self._init_lock:
            if self._map is None:
                self._map = RepoMap(self.primary, self.extras)
        t0 = time.perf_counter()
        repo_map = self._map.render(item["prompt"], REPO_MAP_TOKENS)
        map_s = time.perf_counter() - t0
        preamble = ("<repo_map note=\"files ranked by PageRank over the reference graph, personalised to this "
                    "request; signatures only\">\n" + repo_map + "\n</repo_map>\n\n")
        out = self._search_agent(item, list(SEARCH_BASE_TOOLS), preamble=preamble)
        out["latency_s"] = round(out["latency_s"] + map_s, 3)
        out["repo_map_s"] = round(map_s, 3)
        return out

    def _search_agent(self, item: dict[str, Any], tool_names: list[str], preamble: str = "", *,
                      search_turns: int = 8, context_budget_tokens: int = 64_000) -> dict[str, Any]:
        from benchmarks.rg_agent import JsonActionExecutor, RepoTools, ToolDef, first_call_rule, run_agent

        tools = RepoTools(self.primary, self.extras)
        defs = tools.defs(tool_names)
        loc_props = self.schema["properties"]
        lk = self.list_key
        file_keys = list(self.schema["properties"][lk]["items"]["properties"])
        defs.append(ToolDef("finish", "Submit the localization: {" + ", ".join(k for k in loc_props if k != lk)
                            + (", " if len(loc_props) > 1 else "") + lk + ":[{" + ", ".join(file_keys) + "}]}",
                            loc_props, list(loc_props), lambda a: "ok"))
        ex = JsonActionExecutor("subq", effort=self.effort, savant=self.savant)
        first = [n for n in tool_names if n not in SEARCH_BASE_TOOLS]
        task_text = preamble + self.task_wrap(item["prompt"])
        if first:  # same first-call rule as Pillar 3: an arm with extra tools opens with one of them
            ex.first_tools = first
            task_text += "\n\n" + first_call_rule(first)
        role = self.agent_role or ("You localize change requests in a Python repository checked out at the working "
                                   "directory (sibling dependency repos are available under the prefixes "
                                   + ", ".join(self.extras) + "/). ")
        system = role + TOOL_CHOICE_HINT + " " + self.instructions
        t0 = time.perf_counter()
        run = run_agent(ex, system, task_text, defs, max_turns=search_turns + 1,
                        context_budget_tokens=context_budget_tokens)
        parsed = run.finish_args or {"abstain": False, "abstain_reason": "agent did not finish", lk: []}
        by_name: dict[str, int] = {}
        for e in run.events:
            if e.get("type") == "tool_call":
                by_name[e["tool"]] = by_name.get(e["tool"], 0) + 1
        out = self._finish(item, parsed, None, extra={"agent_turns": run.turns, "agent_tool_calls": run.tool_calls,
                                                      "agent_tool_calls_by_name": dict(sorted(by_name.items())),
                                                      "agent_error": run.error})
        out.update({"prompt_tokens": run.input_tokens, "cached_tokens": run.cached_input_tokens,
                    "cache_hit_pct": round(100 * run.cached_input_tokens / run.input_tokens, 3) if run.input_tokens else 0,
                    "latency_s": round(time.perf_counter() - t0, 3), "cost_usd": round(run.cost_usd or 0, 6)})
        return out

    # ----------------------------------------------------------------- arm 3
    def zerogrep(self, item: dict[str, Any]) -> dict[str, Any]:
        from zerogrep.cache.delta_tail import RepoRAMSession

        with self._init_lock:
            if self._session is None:
                self._session = RepoRAMSession.create(self.cfg, CACHE_DIR / self.state_dir, persist=False)
        q = (f'<query primitive="localize">\n<instructions>\n{self.instructions}\n</instructions>\n'
             f"<task>\n{item['prompt']}\n</task>\n</query>")
        msgs = self._session.build_messages(q)
        res = self.savant.complete(msgs, schema=("localization", self.schema), reasoning_effort=self.effort,
                                   stream=True, est_input_tokens=self._session.estimate_request_tokens(q),
                                   tag=f"{self.tag}:zerogrep:{item['id']}")
        return self._finish(item, res.parsed or {}, res, gated=True)

    # ----------------------------------------------------------------- shared
    def _finish(self, item: dict[str, Any], parsed: dict[str, Any], res: Any, gated: bool = False,
                extra: dict[str, Any] | None = None) -> dict[str, Any]:
        files = [f for f in (parsed.get("files") or []) if isinstance(f, dict)]
        verified, total, ok = verify_files(self.verifier, files)
        raw_pred = [str(f.get("file", "")) for f in files]
        gate = self.snap_gate(item, verified, str(parsed.get("abstain_reason", "")))
        abstained_raw = bool(parsed.get("abstain")) or not files
        suff = gate.get("sufficient_evidence")
        abstained_gated = abstained_raw or (suff is not None and suff < ADJ_SUFFICIENT_MIN)
        delivered = [f["file"] for f in (gate["kept"] if gated else verified)]
        if gated and abstained_gated:
            delivered = []
        rec = {"item_id": item["id"], **score_item(item, delivered),
               "raw": score_item(item, raw_pred) if item["kind"] == "pr" else None,
               "citations_total": total, "citations_verified": ok,
               "unverified_delivered": 0 if gated else sum(1 for f in files if not self.verifier.resolve(str(f.get("file", "")))),
               "abstained_raw": abstained_raw, "abstained_gated": abstained_gated,
               "sufficient_evidence": suff, "snap_relevance": gate.get("rel"), "abstain_reason": parsed.get("abstain_reason"),
               "error": gate.get("error")}
        if res is not None:
            rec.update({"prompt_tokens": res.usage.prompt_tokens, "cached_tokens": res.usage.cached_tokens,
                        "cache_hit_pct": round(res.cache_hit_pct, 3), "latency_s": round(res.latency_s, 3),
                        "cost_usd": round(res.cost_usd + (gate.get("snap_cost_usd") or 0), 6)})
        rec.update(extra or {})
        return rec


def summarize(items: list[dict[str, Any]], results: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = {i["id"]: i for i in items}
    out: dict[str, Any] = {}
    for arm in sorted({r["arm"] for r in results}):
        rs = [r for r in results if r["arm"] == arm and not r.get("fatal")]
        prs = [r for r in rs if by_id[r["item_id"]]["kind"] == "pr"]
        ctl = [r for r in rs if by_id[r["item_id"]]["kind"] == "control"]
        cp = [r["citations_verified"] / r["citations_total"] for r in rs if r.get("citations_total")]
        out[arm] = {
            "n_pr": len(prs), "n_control": len(ctl),
            "file_recall": stat([r["file_recall"] for r in prs]),
            "full_set_recall": stat([1.0 if r["full_set_recall"] else 0.0 for r in prs]),
            "zero_keyword_file_recall": stat([r["zero_keyword_recall"] for r in prs if r["zero_keyword_recall"] is not None]),
            "citation_precision": stat(cp),
            "abstention_accuracy_raw": round(sum(r["abstained_raw"] for r in ctl) / len(ctl), 4) if ctl else None,
            "abstention_accuracy_gated": round(sum(r["abstained_gated"] for r in ctl) / len(ctl), 4) if ctl else None,
            "false_abstention_rate_raw": round(sum(r["abstained_raw"] for r in prs) / len(prs), 4) if prs else None,
            "false_abstention_rate_gated": round(sum(r["abstained_gated"] for r in prs) / len(prs), 4) if prs else None,
            "raw_file_recall_pre_gates": stat([r["raw"]["file_recall"] for r in prs if r.get("raw")]),
            "unverified_citations_delivered": sum(r.get("unverified_delivered", 0) for r in rs),
            "mean_cached_pct": round(mean([r.get("cache_hit_pct") for r in rs]) or 0, 3),
            "mean_latency_s": round(mean([r.get("latency_s") for r in rs]) or 0, 3),
            "mean_cost_usd": round(mean([r.get("cost_usd") for r in rs]) or 0, 6),
            "errors": sum(1 for r in results if r["arm"] == arm and r.get("fatal")),
        }
    return out


def harness_fingerprint() -> str:
    """Hash of the prompts and agent tool sets; part of the checkpoint name so `--resume` never mixes harnesses."""
    from benchmarks.rg_agent import RepoTools

    defs = RepoTools(REPO_ROOT).defs([*SEARCH_BASE_TOOLS, *STRUCTURAL_TOOLS, *LSP_TOOLS])
    from benchmarks.rg_agent import first_call_rule

    blob = json.dumps({"hint": TOOL_CHOICE_HINT, "instructions": LOCALIZE_INSTRUCTIONS, "arms": ARMS,
                       "repo_map_tokens": REPO_MAP_TOKENS,
                       "first_call_rule": first_call_rule(["<arm tools>"]),
                       "tools": [[d.name, d.description] for d in defs]}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:10]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--quick", action="store_true", help=f"{QUICK_N_PR} PRs + 2 controls")
    g.add_argument("--full", action="store_true")
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--effort", default="high", choices=["low", "high", "max"])
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--offline", action="store_true", help="build and write the dataset only")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args(argv)
    mode = "quick" if args.quick else "full"
    items = build_items()
    if args.quick:
        items = [i for i in items if i["kind"] == "pr"][:QUICK_N_PR] + [i for i in items if i["kind"] == "control"][:2]
    log(f"{sum(i['kind'] == 'pr' for i in items)} PRs + {sum(i['kind'] == 'control' for i in items)} controls; "
        f"{sum(len(i['zero_keyword_files']) for i in items)} zero-keyword gt files")
    primary, extras = flagship_checkout()
    corpus = {"repos": corpus_info(primary, extras), "holdout_range": f"{FASTAPI.ref}..{HOLDOUT_END}"}
    config = {"model": SAVANT_MODEL, "snap_model": SNAP_MODEL, "reasoning_effort": args.effort,
              "rag_context_tokens": 64_000, "rg_agent_max_search_turns": 8, "rg_agent_context_tokens": 64_000,
              "relevance_min": ADJ_RELEVANCE_MIN, "sufficient_min": ADJ_SUFFICIENT_MIN}
    live = require_key() and not args.offline
    data = envelope(2, "measured" if live else "offline_only", mode, corpus, config)
    data["items"] = items
    if not live:
        log("SUBQ_API_KEY not set (or --offline): writing dataset definition only")
        write_result("pillar2_pr_localization.json", data)
        return
    from zerogrep.packer.canonical import pack

    base = pack(corpus_pack_config(primary, extras))
    data["corpus"].update({"base_sha256": base.sha256, "base_tokens_est": base.manifest.est_tokens})
    arms = Arms(args.effort, primary, extras)
    ck = Checkpoint(f"pillar2_{mode}_{harness_fingerprint()}", resume=args.resume)
    results: list[dict[str, Any]] = []
    data["config"]["rerun_after_timer_fix"] = sorted(RERUN_REV)
    for arm in [a for a in args.arms.split(",") if a in ARMS]:
        fn = getattr(arms, arm)

        def run_one(item: dict[str, Any], arm: str = arm, fn: Any = fn) -> dict[str, Any]:
            key = f"{arm}{'#' + RERUN_REV[arm] if arm in RERUN_REV else ''}:{item['id']}"
            if (hit := ck.get(key)) is not None:
                return hit
            try:
                rec = {"arm": arm, **fn(item)}
            except Exception as e:
                rec = {"arm": arm, "item_id": item["id"], "fatal": True, "error": f"{type(e).__name__}: {e}"[:500]}
            ck.put(key, rec)
            log(f"{arm} {item['id']}: recall={rec.get('file_recall')} abst={rec.get('abstained_gated')} "
                f"cache={rec.get('cache_hit_pct')} err={rec.get('error')}")
            return rec

        workers = 1 if arm == "zerogrep" else args.workers  # whole-corpus calls are TPM-paced sequentially
        results += run_parallel(run_one, items, workers)
    data["results"] = results
    data["summary"] = summarize(items, results)
    # The arms re-run after the timer fix: their first runs stay in the checkpoint and are reported next to them.
    first = [hit for arm in RERUN_REV for it in items if (hit := ck.get(f"{arm}:{it['id']}")) is not None]
    if first:
        data["first_run"] = {"summary": summarize(items, first),
                             "note": "First runs of the arms in config.rerun_after_timer_fix. Their seconds are "
                                     "wrong (the timer bug); recall and cost are as measured."}
        data["config"]["workers"] = {"zerogrep": 1, "other_arms": args.workers}
    if any(r.get("fatal") for r in results):
        data["status"] = "partial"
    write_result("pillar2_pr_localization.json", data)
    log("wrote results/pillar2_pr_localization.json")


if __name__ == "__main__":
    main()
