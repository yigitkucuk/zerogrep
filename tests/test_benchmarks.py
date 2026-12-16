"""Offline tests for the benchmark plumbing (no network, no corpus clone, no API keys)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import benchmarks.pillar3_live_agent as p3
from benchmarks.common import bootstrap_ci, clean_commit_message, stat, strip_paths, tokens_of
from benchmarks.pillar1_diff_tail import Edit, grade
from benchmarks.pillar2_pr_localization import score_item
from benchmarks.pillar3_live_agent import _RESULT_LINE, runtime_versions, summarize
from benchmarks.rag_baseline import HybridRAG, chunk_file, tokenize
from benchmarks.rg_agent import (
    BOOKKEEPING,
    EXECUTION,
    RETRIEVAL,
    ExecTurn,
    JsonActionExecutor,
    RepoTools,
    ToolCall,
    ToolDef,
    first_call_rule,
    run_agent,
    tool_category,
)


# ----------------------------------------------------------------------------- common
def test_bootstrap_ci_is_deterministic_and_brackets_mean() -> None:
    xs = [0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 0.0]
    a, b = bootstrap_ci(xs), bootstrap_ci(xs)
    assert a == b
    assert a[0] <= sum(xs) / len(xs) <= a[1]
    assert stat([1.0])["ci95"] == [1.0, 1.0]
    assert stat([])["mean"] is None


def test_prompt_hygiene_strips_paths_pr_numbers_and_trailers() -> None:
    msg = clean_commit_message("🐛 Fix thing in fastapi/routing.py (#123)", "Body.\n\nCo-authored-by: x <x@y>")
    assert "(#123)" not in msg and "Co-authored-by" not in msg
    assert "fastapi/routing.py" not in strip_paths(msg)
    assert {"route", "handler"} <= tokens_of("RouteHandler route_handler")


# ----------------------------------------------------------------------------- RAG
def test_chunking_is_line_aligned_and_covers_file() -> None:
    text = "\n".join(f"line {i}" for i in range(1, 400)) + "\n"
    chunks = chunk_file("a.py", text, size=300, overlap=50)
    assert chunks[0].start_line == 1 and chunks[-1].end_line == 399
    for a, b in zip(chunks, chunks[1:], strict=False):
        assert b.start_line <= a.end_line + 1  # no gaps


def test_hybrid_rag_ranks_the_relevant_file_first() -> None:
    files = {
        "pkg/auth.py": "def verify_password(raw, hashed):\n    return bcrypt_check(raw, hashed)\n",
        "pkg/routing.py": "class APIRouter:\n    def add_api_route(self, path):\n        ...\n",
        "docs/intro.md": "Welcome to the project. Nothing about passwords here.\n",
    }
    rag = HybridRAG(files)
    top = rag.retrieve("verify_password hashed bcrypt", budget_tokens=10_000)
    assert top and top[0].path == "pkg/auth.py"
    assert "verify" in tokenize("verifyPassword") and "password" in tokenize("verifyPassword")
    assert "pkg/auth.py" in rag.search_tool("verify_password")


# ----------------------------------------------------------------------------- repo tools
def test_repo_tools_search_read_edit(repo: Path, tmp_path: Path) -> None:
    dep = tmp_path / "dep"
    (dep / "lib").mkdir(parents=True)
    (dep / "lib" / "core.py").write_text("SENTINEL = 1\n")
    tools = RepoTools(repo, {"dep": dep})
    assert "pkg/app.py" in tools.rg({"pattern": "add_route", "path": ""})
    assert "pkg/app.py" in tools.find_files({"glob": "*app.py"})
    out = tools.read_file({"path": "pkg/app.py", "start_line": 1, "end_line": 3})
    assert out.startswith("pkg/app.py (lines 1-3") and "1| " in out
    assert "SENTINEL" in tools.read_file({"path": "dep/lib/core.py", "start_line": 1, "end_line": 1})
    # Dependency checkouts are read-only.
    res = tools.edit_file({"path": "dep/lib/core.py", "old_string": "SENTINEL = 1", "new_string": "SENTINEL = 2"})
    assert res.startswith("error") and (dep / "lib" / "core.py").read_text() == "SENTINEL = 1\n"
    # Exact, unique replacement inside the repository.
    assert tools.edit_file({"path": "pkg/util.py", "old_string": "min(hi, value)",
                            "new_string": "min(hi, int(value))"}) == "edited pkg/util.py"
    assert "int(value)" in (repo / "pkg/util.py").read_text()
    assert tools.edit_file({"path": "pkg/util.py", "old_string": "nope", "new_string": "x"}).startswith("error")
    with pytest.raises(ValueError):
        tools.read_file({"path": "../../etc/passwd"})


def test_tool_categories() -> None:
    assert tool_category("rg") == tool_category("read_file") == tool_category("ast_grep") == BOOKKEEPING
    assert tool_category("edit_file") == tool_category("run_pytest") == EXECUTION
    assert tool_category("rag_search") == tool_category("zerogrep_surgical_brief") == RETRIEVAL
    # The repo map is counted as retrieval: it lowers the structural baseline's read-call count.
    assert tool_category("symbol_map") == RETRIEVAL


def test_symbol_map_outlines_signatures_and_filters_by_name(repo: Path) -> None:
    tools = RepoTools(repo)
    full = tools.symbol_map({"path": "pkg", "query": ""})
    assert "pkg/app.py" in full and "class Router" in full
    assert "def add_route(self, path: str, handler) -> None" in full
    only = tools.symbol_map({"path": "pkg/app.py", "query": "^dispatch$"})
    assert "def dispatch" in only and "class Router" in only and "add_route" not in only  # parent class kept
    assert tools.symbol_map({"path": "pkg", "query": "nothing_like_this"}) == "no matching symbols"
    assert tools.symbol_map({"path": "pkg", "query": "("}).startswith("error: bad query regex")


@pytest.mark.skipif(shutil.which("ast-grep") is None, reason="ast-grep not installed")
def test_ast_grep_matches_by_syntax(repo: Path) -> None:
    tools = RepoTools(repo)
    out = tools.ast_grep({"pattern": "self.routes.append($$$)", "path": "pkg"})
    assert out.startswith("pkg/app.py:") and "self.routes.append" in out
    assert tools.ast_grep({"pattern": "never_called_anywhere($X)", "path": ""}) == "no matches"
    assert tools.ast_grep({"pattern": "", "path": ""}) == "error: empty pattern"


# ----------------------------------------------------------------------------- agent loop
class ScriptedExecutor:
    """Replays a fixed list of turns; records what the loop feeds back."""

    provider, model = "scripted", "scripted"

    def __init__(self, turns: list[ExecTurn]) -> None:
        self.turns = list(turns)
        self.results: list[Any] = []
        self.nudges: list[str] = []

    def start(self, system: str, user: str, tools: list[ToolDef]) -> None:
        self.tool_names = [t.name for t in tools]

    def step(self) -> ExecTurn:
        return self.turns.pop(0)

    def add_results(self, results: list[Any]) -> None:
        self.results.append(results)

    def nudge(self, text: str) -> None:
        self.nudges.append(text)


def _turn(name: str, args: dict[str, Any], n: int) -> ExecTurn:
    return ExecTurn([ToolCall(f"c{n}", name, args)], "", "tool_use", 100, 40, 10, 0.001)


def test_run_agent_counts_categories_costs_and_finish(repo: Path) -> None:
    tools = RepoTools(repo)
    defs = tools.defs(["rg", "read_file", "edit_file"])
    defs.append(ToolDef("zerogrep_surgical_brief", "x", {"task": {"type": "string"}}, ["task"],
                        lambda a: "## brief\ncache hit 97.5%"))
    defs.append(ToolDef("finish", "done", {"summary": {"type": "string"}}, ["summary"], lambda a: "ok"))
    ex = ScriptedExecutor([
        _turn("zerogrep_surgical_brief", {"task": "t"}, 1),
        _turn("rg", {"pattern": "add_route", "path": ""}, 2),
        _turn("read_file", {"path": "pkg/app.py", "start_line": 1, "end_line": 5}, 3),
        _turn("finish", {"summary": "done"}, 4),
    ])
    res = run_agent(ex, "sys", "user", defs, max_turns=10, extra_cost=lambda: 0.5)
    assert res.finished and res.finish_args == {"summary": "done"}
    assert res.turns == 4 and res.tool_calls == 3
    assert res.by_category == {RETRIEVAL: 1, BOOKKEEPING: 2}
    assert res.input_tokens == 400 and res.cached_input_tokens == 160
    assert res.cost_usd == pytest.approx(0.004)
    cache_ev = [e for e in res.events if e.get("cache_hit_pct") is not None]
    assert cache_ev and cache_ev[0]["cache_hit_pct"] == 97.5
    assert all(e["cost_usd_cum"] >= 0.5 for e in res.events)  # Savant spend folded into the trace
    assert any(e["type"] == "final" for e in res.events)


def test_run_agent_budget_nudge_and_unknown_tool(repo: Path) -> None:
    defs = RepoTools(repo).defs(["rg"])
    ex = ScriptedExecutor([_turn("bogus", {}, 1), _turn("rg", {"pattern": "def", "path": ""}, 2),
                           _turn("rg", {"pattern": "def", "path": ""}, 3)])
    res = run_agent(ex, "s", "u", defs, max_turns=3)
    assert not res.finished and res.turns == 3
    assert ex.results[0][0][1].startswith("error: unknown tool")
    assert any("Last turn" in n for n in ex.nudges)


# ----------------------------------------------------------------------------- graders
def test_pillar1_grade_is_exact() -> None:
    e = Edit(2, "fastapi", (), "mid", "d", "q", expected=("409",), stale=("422",))
    assert grade(e, {"answer": "x", "values": ["409"]})
    assert not grade(e, {"answer": "x", "values": ["422"]})
    assert not grade(e, {"answer": "x", "values": ["409", "422"]})  # stale value reported as current
    assert grade(e, {"answer": "x", "values": ["409 (was 422)"]})
    assert not grade(e, None)


def test_pillar2_score_item() -> None:
    item = {"kind": "pr", "gt_files": ["fastapi/a.py", "tests/test_a.py", "fastapi/b.py"],
            "gt_source_files": ["fastapi/a.py", "fastapi/b.py"], "zero_keyword_files": ["fastapi/b.py"]}
    s = score_item(item, ["./fastapi/a.py:10-20", "fastapi/b.py", "fastapi/zzz.py"])
    assert s["file_recall"] == pytest.approx(2 / 3)
    assert s["full_set_recall"] is True and s["zero_keyword_recall"] == 1.0
    assert score_item(item, [])["file_recall"] == 0.0


def test_pillar3_pytest_line_parser_and_runtime_versions() -> None:
    m = _RESULT_LINE.match("FAILED tests/test_x.py::test_y[a b] - AssertionError: boom")
    assert m and m.group(1) == "FAILED" and m.group(2) == "tests/test_x.py::test_y[a b]"
    m = _RESULT_LINE.match("PASSED tests/test_x.py::TestC::test_z")
    assert m and m.group(2) == "tests/test_x.py::TestC::test_z"
    reqs = "anyio==4.12.1\nstarlette==1.3.1 ; python_version >= '3.9'\npydantic==2.13.4\nfoo==1\n"
    assert runtime_versions(reqs) == {"starlette": "1.3.1", "pydantic": "2.13.4", "anyio": "4.12.1"}


def _run(arm: str, passed: bool, book: int, retr: int) -> dict[str, Any]:
    return {"task_id": "t", "arm": arm, "passed": passed, "tool_calls": book + retr + 2, "bookkeeping_calls": book,
            "retrieval_calls": retr, "execution_calls": 2, "turns": book + retr + 3, "wall_clock_s": 10.0,
            "executor_input_tokens": 1000, "executor_output_tokens": 100, "savant_prompt_tokens": 1000 if retr else 0,
            "savant_cached_tokens": 990 if retr else 0, "total_cost_usd": 0.1, "modeled_sonnet_cost_usd": 0.1,
            "savant_cost_usd": 0.01 if retr else 0.0, "unverified_citations_delivered": 0 if arm == "C" else None}


def test_pillar3_summary_reports_retrieval_separately() -> None:
    runs = [_run("A", False, 10, 0), _run("A", True, 6, 0), _run("C", True, 2, 1), _run("C", True, 2, 1)]
    s = summarize(runs, ["A", "C"])
    assert s["A"]["pass_at_1"] == 0.5 and s["C"]["pass_at_1"] == 1.0
    assert s["A"]["mean_read_tool_calls"] == 8.0 and s["C"]["mean_read_tool_calls"] == 2.0
    assert s["read_call_reduction_pct_C_vs_A"] == 75.0
    assert s["C"]["retrieval_inclusive_step_pct"] > s["C"]["bookkeeping_step_pct"]
    assert s["C"]["savant_cached_pct"] == 99.0 and s["A"]["savant_cached_pct"] is None
    assert s["C"]["unverified_citations_delivered"] == 0 and s["A"]["unverified_citations_delivered"] is None
    json.dumps(s)  # serialisable
    s4 = summarize(runs + [_run("D", True, 3, 1), _run("D", False, 5, 1)], ["A", "C", "D"])
    assert s4["read_call_reduction_pct_D_vs_A"] == 50.0 and s4["D"]["pass_at_1"] == 0.5
    # Warm vs cold rebase cost separation and modeled Sonnet total
    warm_run = _run("C", True, 2, 1) | {"cold_setup_cost_usd": 0.25, "steady_state_warm_cost_usd": 0.04,
                                        "total_cost_incl_cold_setup_usd": 0.29, "total_cost_usd": 0.04,
                                        "modeled_sonnet_cost_usd": 0.20, "modeled_sonnet_total_usd": 0.23,
                                        "modeled_sonnet_total_incl_cold_setup_usd": 0.48}
    sw = summarize([_run("A", True, 6, 0), warm_run], ["A", "C"])
    assert sw["C"]["cold_setup_cost_usd"] == 0.25
    assert sw["C"]["steady_state_warm_cost_usd"] == 0.04
    assert sw["C"]["total_cost_incl_cold_setup_usd"] == 0.29
    assert sw["C"]["modeled_sonnet_total_usd"] == 0.23
    assert sw["A"]["cold_setup_cost_usd"] == 0.0


def test_first_call_rule_fixes_only_the_first_action(repo: Path) -> None:
    defs = RepoTools(repo).defs(["rg", "read_file", "edit_file", "ast_grep", "symbol_map"])
    assert p3.first_tools_for("A", defs) == []
    assert p3.first_tools_for("D", defs) == ["ast_grep", "symbol_map"]
    ex = JsonActionExecutor("subq", savant=object())
    ex.first_tools = ["symbol_map"]
    ex.start("system", "user", defs)

    def allowed() -> list[str]:
        return ex._schema()[1]["properties"]["tool"]["enum"]

    ex._n = 1
    assert allowed() == ["symbol_map"]
    ex._n = 2
    assert "rg" in allowed() and "finish" in allowed()
    ex.first_tools = ["not_offered"]  # a rule naming no offered tool never locks the agent out
    ex._n = 1
    assert "rg" in allowed()
    assert first_call_rule(["ast_grep", "symbol_map"]).startswith("Your first action must be a call to `ast_grep`")


def test_harness_fingerprint_changes_with_the_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    before = p3.harness_fingerprint()
    assert before == p3.harness_fingerprint() and len(before) == 10
    monkeypatch.setattr(p3, "SYSTEM", p3.SYSTEM + " Extra hint.")
    assert p3.harness_fingerprint() != before  # --resume cannot reuse runs made with another prompt


# ----------------------------------------------------------------------------- Pillar 3 Arm C session
def test_point_session_at_keeps_prefix_and_diffs_new_checkout_and_deps(repo: Path, tmp_path: Path) -> None:
    """A pinned base snapshot re-pointed at a later checkout (and newer dependency sources) keeps the
    byte-identical prefix and moves every difference into the diff tail."""
    import shutil
    import subprocess

    from benchmarks.pillar3_live_agent import point_session_at
    from zerogrep.cache.delta_tail import RepoRAMSession
    from zerogrep.packer.canonical import ExtraRepo, PackConfig
    from zerogrep.tokens import TokenCounter

    def make_dep(path: Path, body: str) -> Path:
        (path / "dep").mkdir(parents=True)
        (path / "dep" / "core.py").write_text(body)
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        return path

    dep_old = make_dep(tmp_path / "dep_old", "LIMIT = 1000\n")
    dep_new = make_dep(tmp_path / "dep_new", "LIMIT = 64\n")
    cfg = PackConfig(root=repo, include_git_history=False, extra_repos=[ExtraRepo("dep", dep_old)])
    base_dir = tmp_path / "base"
    base = RepoRAMSession.create(cfg, base_dir, TokenCounter(multiplier=1.08))
    sha = base.prefix_sha256()

    later = tmp_path / "later"
    shutil.copytree(repo, later)
    (later / "pkg" / "util.py").write_text((later / "pkg" / "util.py").read_text() + "\nNEW_CONST = 7\n")
    task_dir = tmp_path / "task"
    shutil.copytree(base_dir, task_dir)
    s = RepoRAMSession.load(task_dir, TokenCounter(multiplier=1.08))
    point_session_at(s, later, {"dep": dep_new})
    d = s.refresh()
    assert d is not None and set(d.changed_files) == {"pkg/util.py", "dep/dep/core.py"}
    assert "+NEW_CONST = 7" in d.diff_text and "+LIMIT = 64" in d.diff_text
    assert s.prefix_sha256() == sha
