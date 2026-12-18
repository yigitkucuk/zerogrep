"""Unit tests for v0.3 two-model upgrades: sweep_confirm, narrow v2, locate_hydrate, related_tests, verify_change."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from conftest import Recorder, write

from zerogrep.clients.savant import SavantClient, SavantDeadlineError
from zerogrep.clients.snap import SnapClient
from zerogrep.index.skeleton import build_skeleton
from zerogrep.telemetry.ledger import Ledger
from zerogrep.tools import narrow as nw
from zerogrep.tools.locate import LocatedFile, LocateResult, RepoView
from zerogrep.tools.locate_hydrate import hydrate_locate_for_agent
from zerogrep.tools.primitives import ZeroGrepEngine
from zerogrep.tools.sweep import FunctionVerdict, SnapSweeper
from zerogrep.tools.sweep_confirm import build_repo_ast_meta, confirm_candidates_v2
from zerogrep.verify.grounding import GroundingVerifier


def test_build_repo_ast_meta_extracts_structural_facts() -> None:
    files = {
        "pkg/base.py": (
            "from typing import Protocol, overload\n"
            "import logging\n\n"
            "class Store(Protocol):\n"
            "    def put(self, key: str, value: bytes) -> None: ...\n\n"
            "class BaseHandler:\n"
            "    def handle(self, req: str) -> str:\n"
            "        return req\n\n"
            "class ChildHandler(BaseHandler):\n"
            "    @overload\n"
            "    def handle(self, req: str, a: int, b: int, c: int, *, flag: bool = False) -> str: ...\n"
            "    def __repr__(self) -> str:\n"
            "        return 'Child'\n"
            "    def outer(self, x: int) -> int:\n"
            "        logging.info(x)\n"
            "        def inner(y: int) -> int:\n"
            "            return y + 1\n"
            "        return inner(x)\n"
        )
    }
    meta = build_repo_ast_meta(files)
    put = meta["pkg/base.py::Store.put@5"]
    assert put.is_protocol and put.is_stub and put.non_self_params == 2 and put.total_params == 3

    child_h = meta["pkg/base.py::ChildHandler.handle@13"]
    assert "overload" in child_h.decorators and child_h.is_stub
    assert "BaseHandler.handle" in child_h.overrides
    assert child_h.non_self_params == 5 and child_h.positional_non_self == 4 and child_h.kwonly_params == 1

    rep = meta["pkg/base.py::ChildHandler.__repr__@14"]
    assert rep.is_dunder and not rep.is_stub

    outer = meta["pkg/base.py::ChildHandler.outer@16"]
    assert "logging" in outer.imports_used
    assert len(outer.nested_defs) == 1 and outer.nested_defs[0][0] == "inner"
    assert outer.nested_defs[0][1] == 18 and outer.nested_defs[0][2] == 19


def test_confirm_candidates_v2_drops_verdicts_pointing_into_nested_def() -> None:
    src = (
        "def outer(x):\n"
        "    def inner(unused):\n"
        "        return 1\n"
        "    return inner(x)\n"
    )
    files = {"pkg/mod.py": src}
    ol = build_skeleton(files)["pkg/mod.py"]
    outer_u = next(u for u in ol.functions if u.qualname == "outer")
    cand = FunctionVerdict(outer_u, 0.9, 0.9)

    class FakeSavant:
        def complete(self, messages: Any, **kw: Any) -> Any:
            return SimpleNamespace(
                parsed={"verdicts": [{"id": "c0", "evidence": "unused inside inner", "line": 2, "violates": True}]},
                usage=SimpleNamespace(prompt_tokens=120),
                cost_usd=0.001,
            )

    confirm_candidates_v2(FakeSavant(), "unused arg", [cand], files)
    assert cand.confirmed is False
    assert "post-check dropped" in cand.evidence


def test_narrow_v2_preserves_savant_order_and_retries_on_deadline() -> None:
    texts = {
        "pkg/a.py": "def a():\n    return 1\n",
        "pkg/b.py": "def b():\n    return 2\n",
        "pkg/c.py": "def c():\n    return 3\n",
    }
    cands = [("pkg/a.py", 0.99), ("pkg/b.py", 0.85), ("pkg/c.py", 0.70)]

    class FlakyOnceSavant:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, messages: Any, **kw: Any) -> Any:
            self.calls += 1
            if self.calls == 1:
                raise SavantDeadlineError("slow first roll")
            return SimpleNamespace(
                parsed={
                    "files": [
                        {"file": "pkg/b.py", "role": "edit", "why": "primary fix"},
                        {"file": "pkg/c.py", "role": "context", "why": "helper"},
                    ]
                },
                usage=SimpleNamespace(prompt_tokens=200, cached_tokens=0, reasoning_tokens=10, completion_tokens=30),
                cost_usd=0.002,
            )

    sav = FlakyOnceSavant()
    res = nw.narrow(sav, "fix b", texts, cands, samples=1)
    assert res.ok and res.cut_off == 1 and sav.calls == 2
    assert res.edit == ["pkg/b.py"] and res.context == ["pkg/c.py"]
    assert res.reranked([p for p, _ in cands]) == ["pkg/b.py", "pkg/c.py", "pkg/a.py"]


def test_related_tests_and_locate_hydrate(repo: Path, settings) -> None:
    v = GroundingVerifier(repo)
    rel = v.related_tests(["Router", "helper"], ["pkg/app.py"])
    assert any("tests/test_app.py::test_router" in t for t in rel)
    assert any("tests/test_app.py::test_helper" in t for t in rel)

    files = {p: (repo / p).read_text() for p in ("pkg/util.py", "pkg/app.py")}
    view = RepoView(files, build_skeleton(files))

    def snap_handler(req: httpx.Request) -> httpx.Response:
        qs = json.loads(req.content)["questions"]
        answers = {k: {"type": "noul", "noul": 0.9 if "add_route" in q.get("question", "") else 0.2} for k, q in qs.items()}
        return httpx.Response(200, json={"model": "subq-snap-1.3", "answers": answers, "usage": {"input_tokens": 120}})

    sweeper = SnapSweeper(SnapClient(settings, transport=httpx.MockTransport(Recorder(snap_handler)), sleep=lambda s: None))
    loc_res = LocateResult(
        task="change Router.add_route validation",
        files=[LocatedFile("pkg/app.py", 0.95, 0.9, {"must": 0.95}, "snap")],
        candidates=[("pkg/app.py", 0.95)],
        mode="fast",
        files_total=2,
    )
    md, stats = hydrate_locate_for_agent(sweeper, view, loc_res, "change Router.add_route validation", repo)
    assert "Top matched functions" in md and "def add_route" in md
    assert "Existing tests to run" in md and stats["bodies_hydrated"] >= 1


def test_verify_change_inspects_live_git_diff(repo: Path, settings) -> None:
    write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text().replace("hi: int = 100", "hi: int = 250"))
    payload = {
        "abstain": False,
        "abstain_reason": "",
        "verdict": "pass",
        "summary": "Diff updates clamp upper bound cleanly without over-reach.",
        "recommended_tests": ["tests/test_app.py::test_clamp"],
        "plan_steps": [],
        "findings": [
            {
                "kind": "ok",
                "claim": "clamp default updated to 250 as requested",
                "detail": "",
                "commits": [],
                "citations": [
                    {
                        "file": "pkg/util.py",
                        "start_line": 5,
                        "end_line": 6,
                        "symbol": "clamp",
                        "quote": "def clamp(value: int, lo: int = 0, hi: int = 250) -> int:",
                        "why": "verified change",
                    }
                ],
            }
        ],
    }

    def handler(req: httpx.Request) -> httpx.Response:
        # Mock SSE stream because verify_change streams with deadline_s.
        chunk = json.dumps({
            "model": "subq-savant-1.4",
            "choices": [{"delta": {"content": json.dumps(payload)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 80},
        })
        return httpx.Response(200, content=f"data: {chunk}\n\ndata: [DONE]\n\n".encode())

    ledger = Ledger(None)
    sav = SavantClient(settings, transport=httpx.MockTransport(Recorder(handler)), ledger=ledger, sleep=lambda s: None)
    eng = ZeroGrepEngine(repo, settings=settings, savant=sav, use_snap=False, ledger=ledger,
                         state_dir=repo.parent / "zg-verify-state")
    brief = eng.verify_change("raise clamp limit to 250")
    assert brief.verdict == "pass" and brief.primitive == "verify_change"
    assert len(brief.citations) == 1 and "tests/test_app.py" in " ".join(brief.related_tests)
    # Restore repo cleanliness
    subprocess.run(["git", "checkout", "--", "pkg/util.py"], cwd=repo, check=True)
