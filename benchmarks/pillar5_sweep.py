"""Pillar 5 - "Sweep": apply one rule to EVERY function of a repository the model has never seen.

Search answers "where is X?". An audit asks "which of the N functions do Y?" - there is no keyword to
search for and no shortcut: something has to look at every function. This pillar measures that, and it is
designed around what ZeroGrep v0.2 adds (labelled as such in the README).

* Repository: modelcontextprotocol/python-sdk pinned at v2.1.0 - the same never-seen repo as Pillar 4.
* Rules and answer key: Ruff lint rules, because a linter gives an exact, hand-label-free answer key. Ruff
  is run once at the pin (`--isolated --select ALL`, defaults, no preview); a rule becomes an item when
  (1) its linter is in LINTERS (behaviour/structure checks - not formatting, naming, docs, annotations or
  import style), (2) at least 90% of its violations sit inside a function, (3) it flags 5-60 distinct
  functions (4) in at least 3 files. Every qualifying rule is used; nothing is sampled or hand-picked.
  The ground truth for a rule is the set of innermost functions that contain a violation.
* The prompt is Ruff's own documentation of the rule (name, "What it does", "Why is this bad?", the
  example, and the default value of every option it reads). No arm is told how Ruff implements it, and
  no arm may run Ruff. A linter is of course the right tool for these particular rules - they stand in
  for the rules that have no linter ("every handler that skips the auth check").
* Every arm gets the same rule text, the same instruction and the same answer schema
  ({sites: [{file, function, line}]}), on subq-savant-1.4 at the same reasoning effort. Baselines are the
  Pillar 2/4 arms unchanged (same tools, 8 search turns, 64K-token budgets), plus `rg_agent_long`: the rg
  agent with four times that budget (32 search turns, 256K tokens of tool output), because an audit needs
  more reading than a search. `zerogrep` is v0.1: one call
  over the whole cached repository. `zerogrep_sweep` is v0.2: the tree is re-scanned and parsed, and SubQ
  Snap 1.3 is asked one calibrated yes/no question about every function, each shown in full with its
  decorators and line numbers, about a dozen functions per call, the calls in parallel. A function is
  reported when its score reaches 0.5. It makes no Savant call and keeps no cache or index.
  `zerogrep_sweep_confirm` adds the two-model confirmation pass (`zerogrep/tools/sweep_confirm.py`):
  rule-agnostic AST structural metadata is attached to each Snap-flagged function (>= 0.50) and confirmed
  in parallel batches with Savant 1.4.
* Scoring (same resolver for every arm): a reported site counts for the function in that file with that
  name (nearest to the reported line when several share it), else for the innermost function containing
  the line. Unresolvable sites are false positives.
* Dev/test split: DEV_RULES were used to write the sweep question, size its batches and choose its
  threshold; headline numbers are over the remaining rules (split=test), each run once, after the sweep
  code was frozen (its hash is in config.sweep_fingerprint and keys its checkpoint rows).
* One process at a time: SubQ allows 10 Savant requests in flight per account, so nothing else may use
  the key while this runs or the latencies are not comparable.

Headline metrics, fixed before the run: macro F1, precision and recall over functions; share of rules with
recall >= 0.9; median seconds and mean dollars per rule.

Usage: python -m benchmarks.pillar5_sweep [--split dev|test|all] [--arms ...] [--effort low] [--offline]
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks.common import (
    REPO_ROOT,
    Checkpoint,
    checkout,
    envelope,
    log,
    mean,
    require_key,
    resolve,
    run_parallel,
    stat,
    write_result,
)
from benchmarks.pillar2_pr_localization import (
    ARMS as BASE_ARMS,
)
from benchmarks.pillar2_pr_localization import (
    LSP_TOOLS,
    REPO_MAP_TOKENS,
    STRUCTURAL_TOOLS,
    TOOL_CHOICE_HINT,
    Arms,
)
from benchmarks.pillar4_fresh_repo import HISTORY_COMMITS, MCP_SDK, SRC_ONLY, _setup
from benchmarks.targets import P5_TARGETS
from zerogrep.config import SAVANT_MODEL, SNAP_MODEL
from zerogrep.index.skeleton import FunctionUnit, enclosing_function
from zerogrep.packer.canonical import PackConfig
from zerogrep.tools.locate import RepoView
from zerogrep.tools.sweep import (
    FUNC_BATCH_TOKENS,
    FUNC_BATCH_UNITS,
    SWEEP_THRESHOLD,
    SnapSweeper,
    sweep_rule,
)
from zerogrep.tools.sweep_confirm import CONFIRM_V2_FLOOR

OPTIONAL_ARMS: tuple[str, ...] = ()
LONG_AGENT = "rg_agent_long"  # the rg agent with four times the budget, so "it ran out of turns" is measured too
LONG_SEARCH_TURNS, LONG_CONTEXT_TOKENS = 32, 256_000
DEFAULT_ARMS = (*BASE_ARMS[:-1], LONG_AGENT, BASE_ARMS[-1], "zerogrep_sweep", "zerogrep_sweep_confirm")
ARMS = (*DEFAULT_ARMS, *OPTIONAL_ARMS)
# Ruff linters whose rules judge what a function does or how it is built.
LINTERS = ("flake8-unused-arguments", "flake8-bugbear", "flake8-blind-except", "mccabe", "flake8-boolean-trap",
           "Perflint", "flake8-pie", "Pylint", "flake8-return", "flake8-bandit", "flake8-simplify", "flake8-self",
           "tryceratops", "flake8-async", "flake8-raise", "refurb", "flake8-datetimez", "flake8-use-pathlib",
           "flake8-comprehensions", "Pyflakes", "Ruff-specific rules", "flake8-logging", "flake8-logging-format")
MIN_FUNCS, MAX_FUNCS, MIN_FILES, MIN_IN_FUNCTION = 5, 60, 3, 0.9
DEV_RULES = ("ARG001", "ARG002", "B904", "BLE001", "PLR0913")
TARGET_VERSION = "py310"
DROP_SECTIONS = ("References", "Options", "Fix safety", "Fix availability", "Preview", "See also",
                 "Formatter compatibility")

INSTRUCTIONS = """Audit the library source under src/ against the lint rule below. List EVERY function or method under src/ whose own code violates the rule - the whole of src/, not a sample. Report a violation under the innermost function that contains it, once per function. For each give the file path, the function's name exactly as written after `def`, and the line number of its `def` line. Library source only - no tests, docs or examples. If nothing under src/ violates the rule, return an empty list. Never invent paths or functions."""
AGENT_ROLE = "You audit a Python repository checked out at the working directory. "
RAG_SYSTEM = """You are a code-audit assistant. You are given retrieved excerpts of a repository (each <chunk> shows its file path and line-numbered lines; the "N| " prefix is not part of the file).
Identify every function in the excerpts whose own code violates the rule described in the task. Never fabricate file paths, function names or line numbers; report only what appears in the excerpts.
Respond only with JSON matching the schema."""
RAG_ASK = ("List every function under src/ whose own code violates the rule: file path, function name as written "
           "after `def`, and the line number of its `def` line. Library source only.")
SITES_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["sites"],
                "properties": {"sites": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["file", "function", "line"],
                    "properties": {"file": {"type": "string", "description": "Repository-relative path under src/."},
                                   "function": {"type": "string", "description": "Name as written after `def`."},
                                   "line": {"type": "integer", "description": "1-based line of the `def`."}}}}}}


def _rule_wrap(prompt: str) -> str:
    return f"<rule>\n{prompt}\n</rule>"


# --------------------------------------------------------------------------------------
# Ruff: rule text and answer key
# --------------------------------------------------------------------------------------
def _ruff(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run([sys.executable, "-m", "ruff", *args], cwd=cwd, capture_output=True, text=True,
                          timeout=600)
    if proc.returncode not in (0, 1):  # 1 = violations found
        raise RuntimeError(f"ruff {' '.join(args[:3])} failed: {proc.stderr[:400]}")
    return proc.stdout


def ruff_version() -> str:
    return _ruff("--version").strip()


def _option_default(option: str, _cache: dict[str, str | None] = {}) -> str | None:  # noqa: B006 - memo
    if option not in _cache:
        try:
            _cache[option] = str(json.loads(_ruff("config", option, "--output-format", "json")).get("default"))
        except Exception:
            _cache[option] = None
    return _cache[option]


def rule_text(meta: dict[str, Any]) -> str:
    """Ruff's documentation of a rule, minus link lists, plus the default of every option it reads."""
    keep: list[str] = []
    options: list[str] = []
    section = ""
    for line in str(meta.get("explanation", "")).splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
        if section == "Options":
            options += re.findall(r"`(lint\.[\w.-]+)`", line)
        if section.startswith(DROP_SECTIONS) or re.match(r"^\[[^\]]+\]:\s*\S+", line):
            continue
        keep.append(line)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()
    text = f"Rule {meta['code']} ({meta['name']})\n\n{body}"
    defaults = [f"{o} = {d}" for o in dict.fromkeys(options) if (d := _option_default(o)) is not None]
    if defaults:
        text += "\n\n## Settings in effect (Ruff defaults)\n" + "\n".join(defaults)
    return text


def site_key(u: FunctionUnit) -> str:
    return f"{u.file}::{u.qualname}@{u.start}"


def build_items(wt: Path) -> tuple[list[dict[str, Any]], dict[str, list[FunctionUnit]], dict[str, Any]]:
    view = RepoView.scan(PackConfig(root=wt, repo_name=MCP_SDK.name, max_commits=0, exclude_globs=SRC_ONLY))
    units = {p: o.functions for p, o in view.outlines.items() if p.endswith(".py")}
    rules = {r["code"]: r for r in json.loads(_ruff("rule", "--all", "--output-format", "json"))}
    out = _ruff("check", "--isolated", "--no-cache", "--select", "ALL", "--target-version", TARGET_VERSION,
                "--output-format", "json", "src", cwd=wt)
    root = wt.resolve()
    by_rule: dict[str, list[tuple[str, int]]] = {}
    for d in json.loads(out):
        code = d.get("code")
        if not code:
            continue
        try:
            rel = str(Path(d["filename"]).resolve().relative_to(root))
        except ValueError:
            continue
        by_rule.setdefault(code, []).append((rel, int(d["location"]["row"])))
    items = []
    for code in sorted(by_rule):
        meta = rules.get(code)
        if meta is None or meta["linter"] not in LINTERS or meta.get("preview"):
            continue
        sites: set[str] = set()
        inside = 0
        for rel, row in by_rule[code]:
            u = enclosing_function(units.get(rel, []), row)
            if u is not None:
                sites.add(site_key(u))
                inside += 1
        share = inside / len(by_rule[code])
        files = sorted({s.split("::", 1)[0] for s in sites})
        if share < MIN_IN_FUNCTION or not MIN_FUNCS <= len(sites) <= MAX_FUNCS or len(files) < MIN_FILES:
            continue
        items.append({"id": code, "kind": "rule", "rule": code, "name": meta["name"], "linter": meta["linter"],
                      "split": "dev" if code in DEV_RULES else "test", "prompt": rule_text(meta),
                      "gt_sites": sorted(sites), "gt_files": files, "n_violations": len(by_rule[code]),
                      "share_in_functions": round(share, 4)})
    stats = {"files": len(units), "functions": sum(len(v) for v in units.values()),
             "source_tokens_est": int(sum(len(view.files[p]) for p in units) / 3.3),
             "ruff_violations": sum(len(v) for v in by_rule.values()), "ruff_rules_firing": len(by_rule)}
    return items, units, stats


# --------------------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------------------
def _norm(p: str) -> str:
    p = p.strip().strip("`").replace("\\", "/")
    for pre in ("./", "a/", "b/"):
        if p.startswith(pre):
            p = p[len(pre):]
    return re.sub(r":\d+(-\d+)?$", "", p)


def resolve_site(units: dict[str, list[FunctionUnit]], site: dict[str, Any]) -> str | None:
    """Map a reported {file, function, line} to one function of the pinned tree (None = no such function)."""
    us = units.get(_norm(str(site.get("file", ""))))
    if not us:
        return None
    fn = str(site.get("function", "")).strip().strip("`").split("(")[0].strip()
    try:
        line = int(site.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    named = [u for u in us if u.qualname == fn] or [u for u in us if u.name == fn.rsplit(".", 1)[-1]]
    if named:
        inside = [u for u in named if u.start <= line <= u.end]
        pick = max(inside, key=lambda u: u.start) if inside else min(named, key=lambda u: abs(u.start - line))
        return site_key(pick)
    u = enclosing_function(us, line)
    return site_key(u) if u is not None else None


def score(item: dict[str, Any], sites: list[dict[str, Any]], units: dict[str, list[FunctionUnit]]) -> dict[str, Any]:
    gt = set(item["gt_sites"])
    resolved: set[str] = set()
    unresolved: set[tuple[str, str, str]] = set()
    for s in sites:
        key = resolve_site(units, s)
        if key is None:
            unresolved.add((str(s.get("file")), str(s.get("function")), str(s.get("line"))))
        else:
            resolved.add(key)
    tp = len(resolved & gt)
    fp = len(resolved - gt) + len(unresolved)
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / len(gt)
    pred_files = {_norm(str(s.get("file", ""))) for s in sites}
    pred_files = {f for f in pred_files if f.startswith("src/")}
    gt_files = set(item["gt_files"])
    fhit = len(pred_files & gt_files)
    return {"n_reported": len(resolved) + len(unresolved), "tp": tp, "fp": fp, "fn": len(gt) - tp,
            "unresolved": len(unresolved), "precision": round(p, 4), "recall": round(r, 4),
            "f1": round(2 * p * r / (p + r), 4) if p + r else 0.0,
            "file_recall": round(fhit / len(gt_files), 4),
            "file_precision": round(fhit / len(pred_files), 4) if pred_files else 0.0}


def summarize(results: list[dict[str, Any]], setup: dict[str, Any], only: set[str] | None = None) -> dict[str, Any]:
    if only is not None:
        results = [r for r in results if r.get("item_id") in only]
    out: dict[str, Any] = {}
    for arm in [a for a in ARMS if any(r["arm"] == a for r in results)]:
        rs = [r for r in results if r["arm"] == arm and not r.get("fatal")]
        lat = [r["latency_s"] for r in rs if r.get("latency_s") is not None]
        tp, fp, fn = (sum(r[k] for r in rs) for k in ("tp", "fp", "fn"))
        mp, mr = (tp / (tp + fp) if tp + fp else 0.0), (tp / (tp + fn) if tp + fn else 0.0)
        out[arm] = {
            "n": len(rs), "errors": sum(1 for r in results if r["arm"] == arm and r.get("fatal")),
            "f1": stat([r["f1"] for r in rs]), "precision": stat([r["precision"] for r in rs]),
            "recall": stat([r["recall"] for r in rs]),
            "rules_recall_90": stat([1.0 if r["recall"] >= 0.9 else 0.0 for r in rs]),
            "micro": {"tp": tp, "fp": fp, "fn": fn, "precision": round(mp, 4), "recall": round(mr, 4),
                      "f1": round(2 * mp * mr / (mp + mr), 4) if mp + mr else 0.0},
            "file_recall": stat([r["file_recall"] for r in rs]),
            "file_precision": stat([r["file_precision"] for r in rs]),
            "median_latency_s": round(statistics.median(lat), 3) if lat else None,
            "mean_latency_s": round(mean(lat) or 0, 3),
            "mean_cost_usd": round(mean([r.get("cost_usd") for r in rs]) or 0, 6),
            "total_cost_usd": round(sum(r.get("cost_usd") or 0 for r in rs), 6),
            "mean_tool_calls": round(mean([r.get("agent_tool_calls") for r in rs]) or 0, 2)
            if any(r.get("agent_tool_calls") is not None for r in rs) else None,
            "mean_functions_judged": round(mean([r.get("functions_judged") for r in rs]) or 0, 1)
            if any(r.get("functions_judged") is not None for r in rs) else None,
            "setup": setup.get(arm),
        }
    return out


def harness_fingerprint(effort: str) -> str:
    """Hash of everything the baseline arms see; names the checkpoint so `--resume` never mixes harnesses."""
    from benchmarks.rg_agent import RepoTools, first_call_rule

    defs = RepoTools(REPO_ROOT).defs(["rg", "find_files", "read_file", *STRUCTURAL_TOOLS, *LSP_TOOLS])
    blob = json.dumps({"instructions": INSTRUCTIONS, "rag_ask": RAG_ASK, "rag_system": RAG_SYSTEM, "role": AGENT_ROLE,
                       "schema": SITES_SCHEMA, "hint": TOOL_CHOICE_HINT, "arms": BASE_ARMS, "effort": effort,
                       "history": HISTORY_COMMITS, "map": REPO_MAP_TOKENS, "linters": LINTERS,
                       "select": [MIN_FUNCS, MAX_FUNCS, MIN_FILES, MIN_IN_FUNCTION, TARGET_VERSION, DROP_SECTIONS],
                       "rule": first_call_rule(["<arm tools>"]), "tools": [[d.name, d.description] for d in defs]},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:10]


@functools.cache
def sweep_fingerprint() -> str:
    """Hash of the sweep's own code and constants: a changed sweep never reuses an old sweep result."""
    import zerogrep.tools.sweep as sw

    return hashlib.sha256(Path(sw.__file__).read_bytes()).hexdigest()[:10]


@functools.cache
def confirm_fingerprint() -> str:
    """Hash of the two-model confirmation sweep (`sweep.py` + `sweep_confirm.py`)."""
    import zerogrep.tools.sweep as sw
    import zerogrep.tools.sweep_confirm as sc

    return hashlib.sha256(Path(sw.__file__).read_bytes() + Path(sc.__file__).read_bytes()).hexdigest()[:10]


def _ck_key(arm: str, item_id: str) -> str:
    if arm == "zerogrep_sweep_confirm":
        return f"{arm}@{confirm_fingerprint()}:{item_id}"
    return f"{arm}@{sweep_fingerprint()}:{item_id}" if arm.startswith("zerogrep_sweep") else f"{arm}:{item_id}"


# --------------------------------------------------------------------------------------
# Arms
# --------------------------------------------------------------------------------------
class SweepArms(Arms):
    """The Pillar 2/4 arms answering with function sites, plus the v0.2 Snap sweep."""

    def __init__(self, *a: Any, sweep_cfg: PackConfig, **kw: Any) -> None:
        super().__init__(*a, **kw)
        from zerogrep.clients.snap import SnapClient

        self.sweep_cfg = sweep_cfg
        self.sweeper = SnapSweeper(SnapClient(ledger=self.ledger, timeout_s=180), max_workers=32)

    def _finish(self, item: dict[str, Any], parsed: dict[str, Any], res: Any, gated: bool = False,
                extra: dict[str, Any] | None = None) -> dict[str, Any]:
        sites = [s for s in (parsed.get("sites") or []) if isinstance(s, dict)]
        rec: dict[str, Any] = {"item_id": item["id"], "sites": sites[:500]}
        if res is not None:
            rec.update({"prompt_tokens": res.usage.prompt_tokens, "cached_tokens": res.usage.cached_tokens,
                        "reasoning_tokens": res.usage.reasoning_tokens,
                        "cache_hit_pct": round(res.cache_hit_pct, 3), "latency_s": round(res.latency_s, 3),
                        "cost_usd": round(res.cost_usd, 6)})
        rec.update(extra or {})
        return rec

    def rg_agent_long(self, item: dict[str, Any]) -> dict[str, Any]:
        """The rg agent, same tools and prompt, with 32 search turns and a 256K-token tool-output budget."""
        from benchmarks.pillar2_pr_localization import SEARCH_BASE_TOOLS

        return self._search_agent(item, list(SEARCH_BASE_TOOLS), search_turns=LONG_SEARCH_TURNS,
                                  context_budget_tokens=LONG_CONTEXT_TOKENS)

    def _sweep(self, item: dict[str, Any], confirm: bool) -> dict[str, Any]:
        t0 = time.perf_counter()
        view = RepoView.scan(self.sweep_cfg)  # rebuilt per call, as the product does
        outlines = {p: o for p, o in view.outlines.items() if p.endswith(".py")}
        if confirm:
            from zerogrep.tools.sweep_confirm import sweep_rule_confirmed

            rs = sweep_rule_confirmed(
                self.sweeper, item["prompt"], view.files, outlines, self.savant,
                effort=self.effort, tag=f"{self.tag}:sweep:{item['id']}",
            )
        else:
            rs = sweep_rule(self.sweeper, item["prompt"], view.files, outlines, savant=None,
                            confirm=False, effort=self.effort, tag=f"{self.tag}:sweep:{item['id']}")
        total_s = time.perf_counter() - t0
        rec = {"item_id": item["id"],
               "sites": [{"file": v.unit.file, "function": v.unit.qualname, "line": v.unit.start} for v in rs.flagged],
               "functions_judged": rs.sweep.units_scanned, "files_judged": rs.sweep.files_scanned,
               "functions_answered": len(rs.sweep.verdicts), "snap_calls": rs.sweep.usage.snap_calls,
               "snap_questions": rs.sweep.usage.questions, "snap_tokens": rs.sweep.usage.input_tokens,
               "snap_cost_usd": round(rs.sweep.usage.cost_usd, 6), "sweep_s": round(rs.timings.get("sweep_s", 0), 3),
               "scores": [{"site": site_key(v.unit), "snap": round(v.score, 4), "confirmed": v.confirmed}
                          for v in rs.sweep.verdicts if v.score >= 0.05],
               "sweep_errors": (rs.sweep.usage.errors + rs.confirm_errors)[:5],
               "latency_s": round(total_s, 3), "cost_usd": round(rs.cost_usd, 6)}
        if confirm:
            rec.update({"candidates_confirmed": rs.candidates, "savant_calls": rs.confirm_calls,
                        "savant_tokens": rs.confirm_tokens, "savant_cost_usd": round(rs.confirm_cost_usd, 6),
                        "savant_cut_off": rs.confirm_cut_off, "confirm_s": round(rs.timings.get("confirm_s", 0), 3)})
        return rec

    def zerogrep_sweep(self, item: dict[str, Any]) -> dict[str, Any]:
        """v0.2: scan the tree, ask Snap about every function, report the ones scoring >= SWEEP_THRESHOLD."""
        return self._sweep(item, confirm=False)

    def zerogrep_sweep_confirm(self, item: dict[str, Any]) -> dict[str, Any]:
        """Two-model sweep: Snap judges every function, then Savant confirms candidates >= CONFIRM_V2_FLOOR (0.50)."""
        return self._sweep(item, confirm=True)


# --------------------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--quick", action="store_true", help="dev rules only")
    g.add_argument("--full", action="store_true")
    ap.add_argument("--split", default=None, choices=["dev", "test", "all"])
    ap.add_argument("--arms", default=",".join(DEFAULT_ARMS))
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--offline", action="store_true", help="build and write the dataset only")
    args = ap.parse_args(argv)
    split = args.split or ("dev" if args.quick else "all")
    wt = checkout(MCP_SDK, label="pin")
    items, units, stats = build_items(wt)
    log(f"{len(items)} rules qualify ({sum(i['split'] == 'test' for i in items)} test, "
        f"{sum(i['split'] == 'dev' for i in items)} dev); {stats['functions']} functions in {stats['files']} files; "
        f"{sum(len(i['gt_sites']) for i in items)} flagged functions to find")
    run_items = [i for i in items if split == "all" or i["split"] == split]
    corpus = {"repos": [{"name": MCP_SDK.name, "url": MCP_SDK.url, "ref": MCP_SDK.ref, "commit": resolve(wt, "HEAD")}],
              "scope": "src/**/*.py at the pin", **stats, "ruff": ruff_version(),
              "zerogrep_scope": f"src/ + {HISTORY_COMMITS} newest commits of pinned history (v0.1 arm); src/ (sweep)",
              "rag_scope": "src/", "agent_scope": "full checkout at the pin"}
    config = {"model": SAVANT_MODEL, "snap_model": SNAP_MODEL, "reasoning_effort": args.effort,
              "workers_per_arm": args.workers, "rag_context_tokens": 64_000, "agent_max_search_turns": 8,
              "agent_context_tokens": 64_000, "long_agent_max_search_turns": LONG_SEARCH_TURNS,
              "long_agent_context_tokens": LONG_CONTEXT_TOKENS, "repo_map_tokens": REPO_MAP_TOKENS,
              "selection": f"Ruff rules of {len(LINTERS)} behaviour/structure linters with >= {MIN_IN_FUNCTION:.0%} of "
                           f"violations inside functions, {MIN_FUNCS}-{MAX_FUNCS} flagged functions in >= {MIN_FILES} "
                           "files; no sampling",
              "linters": list(LINTERS), "dev_rules": list(DEV_RULES), "sweep_confirm_floor": CONFIRM_V2_FLOOR,
              "sweep_threshold": SWEEP_THRESHOLD, "sweep_functions_per_call": FUNC_BATCH_UNITS,
              "sweep_tokens_per_call": FUNC_BATCH_TOKENS, "sweep_parallel_calls": 32, "schema": "sites",
              "split_run": split,
              "harness_fingerprint": harness_fingerprint(args.effort), "sweep_fingerprint": sweep_fingerprint(),
              "confirm_fingerprint": confirm_fingerprint(),
              "v2_targets": P5_TARGETS}
    live = require_key() and not args.offline
    data = envelope(5, "measured" if live else "offline_only", "full", corpus, config)
    data["items"] = items
    if not live:
        write_result("pillar5_sweep.json", data)
        log("wrote dataset only (offline)")
        return
    cfg = PackConfig(root=wt, repo_name=MCP_SDK.name, max_commits=HISTORY_COMMITS, exclude_globs=SRC_ONLY)
    sweep_cfg = PackConfig(root=wt, repo_name=MCP_SDK.name, max_commits=0, exclude_globs=SRC_ONLY)
    arms = SweepArms(args.effort, wt, {}, use_snap=False, cfg=cfg, instructions=INSTRUCTIONS, rag_ask=RAG_ASK,
                     schema=SITES_SCHEMA, ledger_name="pillar5.jsonl", tag="p5", state_dir="p5_state",
                     list_key="sites", agent_role=AGENT_ROLE, rag_system=RAG_SYSTEM, task_wrap=_rule_wrap,
                     sweep_cfg=sweep_cfg)
    ck = Checkpoint(f"pillar5_{config['harness_fingerprint']}", resume=args.resume)
    results: list[dict[str, Any]] = []
    setup: dict[str, Any] = {}
    for arm in [a for a in args.arms.split(",") if a in ARMS]:
        sweep = arm.startswith("zerogrep_sweep")
        prior = ck.get(f"setup:{arm}")
        if any(ck.get(_ck_key(arm, i["id"])) is None for i in run_items):
            fresh = _setup(arms, arm) if not sweep else {
                "what": "none: the tree is re-scanned and parsed inside every call", "setup_s": 0.0}
            if prior is None:
                ck.put(f"setup:{arm}", fresh)
        setup[arm] = prior or ck.get(f"setup:{arm}")
        log(f"{arm}: setup {setup[arm]}")
        fn = getattr(arms, arm)

        def run_one(item: dict[str, Any], arm: str = arm, fn: Any = fn) -> dict[str, Any]:
            key = _ck_key(arm, item["id"])
            if (hit := ck.get(key)) is not None:
                return hit
            try:
                rec = {"arm": arm, **fn(item)}
                rec.update(score(item, rec.get("sites") or [], units))
            except Exception as e:
                rec = {"arm": arm, "item_id": item["id"], "fatal": True, "error": f"{type(e).__name__}: {e}"[:500]}
            ck.put(key, rec)
            log(f"{arm} {item['id']}: f1={rec.get('f1')} p={rec.get('precision')} r={rec.get('recall')} "
                f"n={rec.get('n_reported')}/{len(item['gt_sites'])} t={rec.get('latency_s')}s ${rec.get('cost_usd')} "
                f"err={rec.get('error') or rec.get('agent_error') or rec.get('sweep_errors') or None}")
            return rec

        # a sweep fans out to 32 Snap calls on its own, so rules run one after another and each latency is
        # that of a single user's call; whole-repo calls are 644K tokens each
        workers = 1 if sweep else min(args.workers, 4) if arm == "zerogrep" else args.workers
        results += run_parallel(run_one, run_items, workers)
    # earlier invocations (e.g. the dev split) are merged in from the checkpoint
    seen = {(r["arm"], r.get("item_id")) for r in results}
    for arm in ARMS:
        for it in items:
            hit = ck.get(_ck_key(arm, it["id"]))
            if hit is not None and (arm, it["id"]) not in seen:
                results.append(hit)
        if arm not in setup and ck.get(f"setup:{arm}") is not None:
            setup[arm] = ck.get(f"setup:{arm}")
    data["results"] = results
    data["setup"] = setup
    test_ids = {i["id"] for i in items if i["split"] == "test"}
    dev_ids = {i["id"] for i in items if i["split"] == "dev"}
    data["summary"] = summarize(results, setup, test_ids)
    data["summary_scope"] = "test split"
    data["summary_dev"] = summarize(results, setup, dev_ids)
    data["summary_all"] = summarize(results, setup)
    if any(r.get("fatal") for r in results):
        data["status"] = "partial"
    write_result("pillar5_sweep.json", data)
    log("wrote results/pillar5_sweep.json")


if __name__ == "__main__":
    main()
