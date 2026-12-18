"""End-to-end: MCP client -> ZeroGrep MCP server -> engine -> (mocked) Savant + Snap -> Gate 1 + Gate 2."""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx
import pytest
from conftest import Recorder, chat_completion, write

from zerogrep.clients.savant import SavantClient
from zerogrep.clients.snap import SnapClient
from zerogrep.mcp_server import create_server
from zerogrep.telemetry.ledger import Ledger
from zerogrep.tools.primitives import ZeroGrepEngine

EXPECTED_TOOLS = {"zerogrep_locate", "zerogrep_sweep", "zerogrep_smart_query", "zerogrep_surgical_brief",
                  "zerogrep_verify_change", "zerogrep_blast_radius", "zerogrep_check_invariants",
                  "zerogrep_git_archaeology", "zerogrep_cache_status",
                  "zerogrep_review_pr", "zerogrep_audit_security", "zerogrep_spans",
                  "zerogrep_triage_commits", "zerogrep_hunt_bugs", "zerogrep_warm", "zerogrep_compact"}

BRIEF = {
    "abstain": False, "abstain_reason": "",
    "summary": "Change the clamp upper bound in pkg/util.py and update its test.",
    "plan_steps": ["Edit clamp", "Run tests"],
    "findings": [
        {"kind": "edit_target", "claim": "clamp() hard-codes hi=100", "detail": "", "commits": [],
         "citations": [{"file": "pkg/util.py", "start_line": 5, "end_line": 6, "symbol": "clamp",
                        "quote": "def clamp(value: int, lo: int = 0, hi: int = 100) -> int:", "why": "edit here"}]},
        {"kind": "caller", "claim": "Router.add_route validates paths", "detail": "", "commits": [],
         "citations": [{"file": "pkg/app.py", "start_line": 40, "end_line": 41, "symbol": "",
                        "quote": 'raise ValueError("paths must start with /")', "why": "shifted"}]},
        {"kind": "caller", "claim": "hallucinated module", "detail": "", "commits": ["deadbeefdead"],
         "citations": [{"file": "pkg/ghost.py", "start_line": 1, "end_line": 3, "symbol": "Ghost",
                        "quote": "class Ghost:", "why": "does not exist"}]},
        {"kind": "test", "claim": "irrelevant per Snap", "detail": "", "commits": [],
         "citations": [{"file": "tests/test_app.py", "start_line": 4, "end_line": 5, "symbol": "test_helper",
                        "quote": "def test_helper():", "why": "x"}]},
    ],
}


def _snap_handler(req: httpx.Request) -> httpx.Response:
    body = json.loads(req.content)
    answers = {}
    for k, q in body["questions"].items():
        if q["type"] == "choice":
            answers[k] = {"type": "choice", "choice": "savant_ram",
                          "probabilities": {"local_rg": 0.1, "savant_ram": 0.9}, "confidence": 0.9}
        elif k == "rel_2":  # third surviving finding (tests/test_app.py) judged irrelevant
            answers[k] = {"type": "noul", "noul": 0.1}
        else:
            answers[k] = {"type": "noul", "noul": 0.85}
    return httpx.Response(200, json={"model": "subq-snap-1.3", "answers": answers, "usage": {"input_tokens": 300}})


def _engine(repo: Path, settings, savant_rec: Recorder) -> ZeroGrepEngine:
    ledger = Ledger(None)
    sav = SavantClient(settings, transport=httpx.MockTransport(savant_rec), ledger=ledger, sleep=lambda s: None)
    snp = SnapClient(settings, transport=httpx.MockTransport(Recorder(_snap_handler)), ledger=ledger,
                     sleep=lambda s: None)
    return ZeroGrepEngine(repo, settings=settings, savant=sav, snap=snp, ledger=ledger,
                          state_dir=repo.parent / "zg-state")


def test_mcp_tools_end_to_end(repo: Path, settings) -> None:
    calls = {"n": 0}

    def savant_handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        cached = 0 if calls["n"] == 1 else 1900
        return httpx.Response(200, json=chat_completion(json.dumps(BRIEF), prompt_tokens=2000, cached=cached))

    rec = Recorder(savant_handler)
    engine = _engine(repo, settings, rec)
    server = create_server(engine)

    async def run() -> tuple[set[str], str, str, str]:
        from mcp import Client

        async with Client(server) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            r1 = await client.call_tool("zerogrep_surgical_brief", {"task": "raise clamp limit to 250"})
            write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text() + "\nEXTRA = 1\n")
            r2 = await client.call_tool("zerogrep_blast_radius", {"diff_or_plan": "change clamp hi to 250"})
            st = await client.call_tool("zerogrep_cache_status", {})
            return tools, r1.content[0].text, r2.content[0].text, st.content[0].text

    tools, text1, text2, status_text = anyio.run(run)
    assert tools == EXPECTED_TOOLS
    # Gate 1: real citations kept (one re-anchored), hallucinated file + commit stripped.
    assert "pkg/util.py:5-6" in text1 and "def clamp" in text1
    assert "shifted from 40" in text1
    assert "pkg/ghost.py" not in text1 and "hallucinated module" not in text1
    assert "1 ungrounded citations stripped" in text1
    # Gate 2: Snap dropped the low-relevance finding.
    assert "irrelevant per Snap" not in text1 and "Snap-adjudicated" in text1
    # Diff tail: second call carried delta rev 1, prefix unchanged.
    bodies = rec.bodies
    assert bodies[0]["messages"][:2] == bodies[1]["messages"][:2]
    assert '<delta rev="1" changed_files="pkg/util.py">' in bodies[1]["messages"][2]["content"]
    assert "<deltas/>" in bodies[0]["messages"][2]["content"]
    assert all(b["response_format"]["json_schema"]["strict"] for b in bodies)
    status = json.loads(status_text)
    assert status["delta_rev"] == 1 and status["session_calls"] == 2
    assert status["session_cache_hit_rate"] == round(1900 / 4000, 4)
    assert len(status["base_sha256"]) == 64 and "cache hit 95.0%" in text2


def test_smart_query_routes_to_local_rg(repo: Path, settings) -> None:
    rec = Recorder([])  # Savant must NOT be called
    engine = _engine(repo, settings, rec)
    engine._snap = SnapClient(settings, ledger=engine.ledger, sleep=lambda s: None, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"answers": {
            "route": {"type": "choice", "choice": "local_rg", "probabilities": {"local_rg": 0.95, "savant_ram": 0.05}, "confidence": 0.95},
            "primitive": {"type": "choice", "choice": "surgical_brief", "probabilities": {"surgical_brief": 0.9}, "confidence": 0.9},
        }})))
    brief = engine.smart_query("where is `slugify` defined?")
    assert brief.route and brief.route.route == "local_rg"
    assert any(m["path"] == "pkg/util.py" and m["line"] == 1 for m in brief.local_matches)
    assert rec.requests == []
    assert "Local `rg` matches" in brief.to_markdown()


def test_abstention_passes_through(repo: Path, settings) -> None:
    payload = {"abstain": True, "abstain_reason": "No GraphQL layer exists in this repository.",
               "summary": "", "plan_steps": [], "findings": []}
    rec = Recorder([(200, chat_completion(json.dumps(payload)))])
    brief = _engine(repo, settings, rec).surgical_brief("Fix the GraphQL resolver for subscriptions")
    assert brief.abstained and "GraphQL" in brief.abstain_reason
    assert "ABSTAINED" in brief.to_markdown()


def test_mcp_sweep_and_locate_fast_make_no_savant_call(repo: Path, settings) -> None:
    def savant_handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("sweep and fast locate must not call Savant")

    server = create_server(_engine(repo, settings, Recorder(savant_handler)))

    async def run() -> tuple[str, str]:
        from mcp import Client

        async with Client(server) as client:
            sw = await client.call_tool("zerogrep_sweep", {"rule": "validates its input", "under": "pkg/"})
            loc = await client.call_tool("zerogrep_locate", {"task": "raise the clamp limit", "deep": False})
            return sw.content[0].text, loc.content[0].text

    sweep_text, locate_text = anyio.run(run)
    # the fake Snap says yes to everything: every function under pkg/ is listed with its real def line
    assert "`pkg/util.py:5` `clamp`" in sweep_text and "`pkg/app.py:" in sweep_text and "tests/" not in sweep_text
    assert "ZeroGrep error" not in sweep_text and "ZeroGrep error" not in locate_text
    assert "pkg/util.py" in locate_text and "pkg/app.py" in locate_text


def test_mcp_second_sweep_marks_what_the_first_one_already_listed(repo: Path, settings) -> None:
    server = create_server(_engine(repo, settings, Recorder([])))

    async def run() -> tuple[str, str]:
        from mcp import Client

        async with Client(server) as client:
            one = await client.call_tool("zerogrep_sweep", {"rule": "validates its input", "under": "pkg/"})
            two = await client.call_tool("zerogrep_sweep", {"rule": "checks its arguments", "under": "pkg/"})
            return one.content[0].text, two.content[0].text

    first, second = anyio.run(run)
    assert "## Flagged functions\n" in first and "Follow-up sweep" not in first
    assert "`pkg/util.py:5` `clamp` (lines" in first
    # the fake Snap says yes to everything again: nothing is new, and nothing is spelled out twice
    assert "Follow-up sweep: 0 of the" in second and "## Flagged again (already listed earlier" in second
    assert "`clamp` 5" in second and "`pkg/util.py:5` `clamp` (lines" not in second
    tools = anyio.run(server.list_tools)
    doc = next(t.description for t in tools if t.name == "zerogrep_sweep")
    assert "near misses" in doc and "re-reads the whole tree" in doc


def _routing_engine(repo: Path, settings, route: str) -> tuple[ZeroGrepEngine, Recorder]:
    """An engine whose fake Snap routes every query to `route` and says yes to every other question."""
    def snap_handler(req: httpx.Request) -> httpx.Response:
        answers = {}
        for k, q in json.loads(req.content)["questions"].items():
            answers[k] = ({"type": "choice", "choice": route, "probabilities": {route: 0.9}, "confidence": 0.9}
                          if q["type"] == "choice" else {"type": "noul", "noul": 0.85})
        return httpx.Response(200, json={"model": "subq-snap-1.3", "answers": answers, "usage": {"input_tokens": 9}})

    def savant_handler(req: httpx.Request) -> httpx.Response:
        raise AssertionError("this route must not call Savant")

    engine = _engine(repo, settings, Recorder(savant_handler))
    snap_rec = Recorder(snap_handler)
    engine._snap = SnapClient(settings, ledger=engine.ledger, sleep=lambda s: None,
                              transport=httpx.MockTransport(snap_rec))
    return engine, snap_rec


def test_smart_query_routes_to_sweep(repo: Path, settings) -> None:
    engine, _ = _routing_engine(repo, settings, "sweep")
    res = engine.smart_query("every function that validates its input")
    text = res.to_markdown()
    assert res.route.route == "sweep" and text.startswith("_route: sweep (p=0.90)_")
    assert "`pkg/util.py:5` `clamp`" in text  # the sweep's own answer, with the real def line
    assert json.loads(res.model_dump_json())["result"]["functions_judged"] >= 2


def test_smart_query_routes_structural_pattern_to_ast_grep(repo: Path, settings) -> None:
    import shutil

    if not shutil.which("ast-grep"):
        pytest.skip("ast-grep is not installed")
    engine, snap_rec = _routing_engine(repo, settings, "savant_ram")
    brief = engine.smart_query("where do we call `ValueError($MSG)`?")
    assert brief.route.route == "ast_grep" and not brief.route.used_snap
    assert snap_rec.requests == []  # no model call of any kind: not Snap, not Savant
    assert any(m["path"] == "pkg/app.py" for m in brief.local_matches)
    assert "Local `ast-grep` matches" in brief.to_markdown()


def test_smart_query_asks_the_router_when_ast_grep_finds_nothing(repo: Path, settings) -> None:
    import shutil

    if not shutil.which("ast-grep"):
        pytest.skip("ast-grep is not installed")
    engine, snap_rec = _routing_engine(repo, settings, "locate")  # Savant raises if it is called
    res = engine.smart_query("add a timeout to every `never_called_anywhere($X)` call")
    # the pattern matched nothing, so one router call chose the next tool; no whole-repository read was paid for
    assert res.route.route == "locate" and res.route.used_snap
    assert "ast-grep found no matches -> asked the router" in res.route.reason
    first = json.loads(snap_rec.requests[0].content)["questions"]
    assert list(first) == ["route", "primitive"]


def test_locate_max_files_keeps_the_best_ranked_and_shows_the_rest_as_next_ranked(repo: Path, settings) -> None:
    engine, _ = _routing_engine(repo, settings, "locate")
    full = engine.locate("validate the input before clamping", deep=False)
    assert len(full.files) >= 2
    one = engine.locate("validate the input before clamping", deep=False, max_files=1)
    assert one.paths == full.paths[:1] and one.files_in_tree == full.files_in_tree
    text = one.to_markdown()
    assert "## Files to change" in text and "## Next-ranked (not selected)" in text
    assert all(f"`{p}`" in text.split("## Next-ranked")[1] for p in full.paths[1:9])  # cut, not hidden (8 shown)


def test_routed_reply_is_capped_and_says_what_it_left_out():
    from zerogrep.tools.primitives import Routed
    from zerogrep.tools.schemas import RouteInfo

    class Big:
        def to_markdown(self) -> str:
            return "\n".join(f"- `pkg/file_{i}.py` - score 0.50" for i in range(2000))

    route = RouteInfo(route="locate", confidence=0.9, reason="rg found no matches -> locate")
    full = Routed(route=route, result=Big(), task="t").to_markdown(max_chars=10**9)
    cut = Routed(route=route, result=Big(), task="t").to_markdown(max_chars=2_000)
    assert full.count("\n") > 1990 and "Reply cut" not in full
    assert len(cut) < 2_400 and "Reply cut at 2,000 characters" in cut and "more lines not shown" in cut
    assert cut.startswith("_route: locate (p=0.90) - rg found no matches -> locate_")


def test_context_note_reports_tokens_read_only_for_answers_that_read_the_repository():
    from types import SimpleNamespace as NS

    from zerogrep.mcp_server import tokens_read, with_context_note

    located = NS(snap=NS(input_tokens=480_000), savant={"prompt_tokens": 20_000})
    swept = NS(sweep=NS(usage=NS(input_tokens=510_000)), confirm_tokens=0)
    assert tokens_read(located) == 500_000 and tokens_read(swept) == 510_000
    assert tokens_read(NS(route=None, result=located)) == 500_000  # a routed answer reports its tool's reading
    note = with_context_note(located, "# files\n" + "x" * 400)
    assert "read 500,000 repository tokens" in note and "about 102 tokens" in note
    assert with_context_note(NS(), "plain brief") == "plain brief"  # nothing counted: nothing claimed
