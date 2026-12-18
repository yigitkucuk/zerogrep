"""Unit tests for Day 2 modules: hedged_complete cancellation, outline_ts, graph, git_memory, and span qualname."""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from zerogrep.clients.savant import SavantClient, SavantDeadlineError
from zerogrep.config import Settings
from zerogrep.index.git_memory import cochange_neighbors, load_recent_commits, render_repo_memory
from zerogrep.index.graph import expand_graph_neighbors, topological_sort_files
from zerogrep.index.skeleton import outline_file
from zerogrep.tools.span_extract import _symbol_span_in_text


def _dummy_client() -> SavantClient:
    return SavantClient(Settings(api_key="test-key", base_url="http://127.0.0.1:1"))


def test_hedged_complete_cancels_slow_loser() -> None:
    cli = _dummy_client()
    cancelled = threading.Event()
    calls = 0
    lock = threading.Lock()

    def fake_complete(messages, **kwargs):
        nonlocal calls
        with lock:
            calls += 1
            idx = calls
        ce = kwargs.get("cancel_event")
        if idx == 1:
            # Slow call that exits cleanly once cancelled
            assert ce is not None
            for _ in range(50):
                if ce.is_set():
                    cancelled.set()
                    raise SavantDeadlineError("cancelled")
                time.sleep(0.01)
            return "slow"
        return "fast-winner"

    cli.complete = fake_complete  # type: ignore[method-assign]
    out = cli.hedged_complete([{"role": "user", "content": "hi"}], hedge_after_s=0.05, deadline_s=2.0)
    assert out == "fast-winner"
    assert cancelled.wait(timeout=1.0), "losing call should receive cancel_event"


def test_hedged_complete_returns_fast_first_without_second_call() -> None:
    cli = _dummy_client()
    calls = 0

    def fake_complete(messages, **kwargs):
        nonlocal calls
        calls += 1
        return "instant"

    cli.complete = fake_complete  # type: ignore[method-assign]
    out = cli.hedged_complete([{"role": "user", "content": "hi"}], hedge_after_s=1.0, deadline_s=2.0)
    assert out == "instant"
    assert calls == 1


def test_outline_ts_multilang_and_exact_qualname_span() -> None:
    pytest.importorskip("tree_sitter_language_pack")
    ts = (
        "import { x } from './a';\n"
        "export class Foo {\n"
        "  bar(a: number) {\n"
        "    return a + 1;\n"
        "  }\n"
        "}\n"
        "export class Baz {\n"
        "  bar(a: number) {\n"
        "    return a + 2;\n"
        "  }\n"
        "}\n"
    )
    ol = outline_file("src/foo.ts", ts)
    names = [u.qualname for u in ol.functions]
    assert "Foo.bar" in names and "Baz.bar" in names
    assert _symbol_span_in_text("src/foo.ts", ts, "Baz.bar") == (8, 10)
    assert _symbol_span_in_text("src/foo.ts", ts, "Foo.bar") == (3, 5)

    rs = "pub struct Srv { port: u16 }\nimpl Srv {\n    pub fn start(&self) {\n        println!(\"hi\");\n    }\n}\n"
    rol = outline_file("src/lib.rs", rs)
    assert any(u.qualname == "Srv.start" and (u.start, u.end) == (3, 5) for u in rol.functions)


def test_graph_expansion_and_topological_sort() -> None:
    files = {
        "pkg/__init__.py": "from .core import Base\n",
        "pkg/base.py": "class Base:\n    pass\n",
        "pkg/core.py": "from .base import Base\nclass Worker(Base):\n    pass\n",
        "pkg/caller.py": "from .core import Worker\ndef run_widget():\n    return Worker()\n",
        "pkg/unrelated.py": "def nope():\n    return 1\n",
    }
    outlines = {p: outline_file(p, t).outline for p, t in files.items()}
    nb = expand_graph_neighbors(["pkg/core.py"], files, outlines, "fix Worker run_widget bug", limit=10)
    nb_paths = [p for p, _, _ in nb]
    assert "pkg/base.py" in nb_paths
    assert "pkg/caller.py" in nb_paths
    assert "pkg/unrelated.py" not in nb_paths

    topo = topological_sort_files(["pkg/caller.py", "pkg/core.py", "pkg/base.py"], files)
    assert topo.index("pkg/base.py") < topo.index("pkg/core.py") < topo.index("pkg/caller.py")


def test_git_memory_respects_ref_and_cochange(tmp_path: Path) -> None:
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
        "PATH": "/usr/bin:/bin:/usr/local/bin",
    }

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, env=env, text=True).strip()

    git("init", "-q")
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "b.py").write_text("y = 1\n")
    (tmp_path / "future.py").write_text("z = 0\n")
    git("add", ".")
    git("commit", "-qm", "init router and cache")
    (tmp_path / "a.py").write_text("x = 2\n")
    (tmp_path / "b.py").write_text("y = 2\n")
    git("add", "a.py", "b.py")
    git("commit", "-qm", "fix router cache sync")
    base_ref = git("rev-parse", "HEAD")

    # Future commit MUST NOT leak when querying `ref=base_ref`
    (tmp_path / "a.py").write_text("x = 3\n")
    (tmp_path / "future.py").write_text("z = 99\n")
    git("add", "a.py", "future.py")
    git("commit", "-qm", "future secret change")

    commits = load_recent_commits(tmp_path, ref=base_ref, max_commits=50)
    assert all("future secret" not in c.subject for c in commits)
    co = cochange_neighbors(commits, ["a.py"], {"a.py", "b.py", "future.py"}, limit=5)
    assert any(p == "b.py" for p, _, _ in co)
    xml, co_paths = render_repo_memory(commits, ["a.py"], "router cache bug", {"a.py", "b.py", "future.py"})
    assert "b.py" in co_paths and "future secret" not in xml and "router" in xml


def test_sweep_confirm_v2_body_facts_and_scope_filter() -> None:
    from types import SimpleNamespace

    from zerogrep.index.skeleton import build_skeleton
    from zerogrep.tools.sweep import FunctionVerdict
    from zerogrep.tools.sweep_confirm import build_repo_ast_meta, confirm_candidates_v2

    src = (
        "def stub_fn(x):\n"
        '    """Docstring."""\n'
        "    pass\n\n"
        "class C:\n"
        "    def m(self, other):\n"
        "        for i in range(2):\n"
        "            try:\n"
        "                return self._ok + other._bad\n"
        "            except ValueError:\n"
        "                pass\n"
    )
    files = {"pkg/x.py": src}
    meta = build_repo_ast_meta(files)
    st = meta["pkg/x.py::stub_fn@1"]
    assert st.body_shape == "docstring + pass" and st.statements == 1
    cm = meta["pkg/x.py::C.m@6"]
    assert "self._ok" in cm.self_or_cls_private_attrs
    assert "other._bad" in cm.external_private_attrs
    assert cm.try_inside_loop and cm.try_ends_with_return_no_else and cm.mccabe_complexity >= 3

    # Verify deterministic allowed_kinds filtering skips `method` on function-only rule
    ol = build_skeleton(files)["pkg/x.py"]
    cands = [FunctionVerdict(u, 0.9, 0.9) for u in ol.functions]

    class FakeSavant:
        def __init__(self) -> None:
            self.seen_names: list[str] = []

        def complete(self, messages, **kw):
            name = kw["schema"][0]
            usage = SimpleNamespace(prompt_tokens=100)
            if name == "rule_spec":
                return SimpleNamespace(
                    parsed={"scope": "functions only", "allowed_kinds": ["function", "nested"],
                            "must_hold": [], "exemptions": [], "do_not_exempt": []},
                    usage=usage, cost_usd=0.0001,
                )
            self.seen_names.append(messages[1]["content"])
            return SimpleNamespace(
                parsed={"verdicts": [{"id": "c0", "evidence": "ok", "line": 3, "violates": True}]},
                usage=usage, cost_usd=0.0001,
            )

    fs = FakeSavant()
    res = confirm_candidates_v2(fs, "unused function arg", cands, files)
    assert res["allowed_kinds"] == ["function", "nested"]
    by_q = {v.unit.qualname: v for v in cands}
    assert by_q["stub_fn"].confirmed is True
    assert by_q["C.m"].confirmed is False and "scope:" in by_q["C.m"].evidence


def test_narrow_k3_majority_vote_and_early_exit() -> None:
    from types import SimpleNamespace

    from zerogrep.tools import narrow as nw

    texts = {"a.py": "x=1\n", "b.py": "y=2\n", "c.py": "z=3\n"}
    cands = [("a.py", 0.9), ("b.py", 0.8), ("c.py", 0.7)]
    usage = SimpleNamespace(prompt_tokens=10, cached_tokens=0, reasoning_tokens=1, completion_tokens=2)

    # 1. Majority vote >=2 keeps a.py (3 votes) and b.py (2 votes), drops c.py (1 vote)
    responses = [
        [{"file": "a.py", "role": "edit", "why": "w1"}, {"file": "b.py", "role": "context", "why": "w2"}],
        [{"file": "a.py", "role": "edit", "why": "w1"}, {"file": "c.py", "role": "edit", "why": "noise"}],
        [{"file": "a.py", "role": "edit", "why": "w1"}, {"file": "b.py", "role": "context", "why": "w2"}],
    ]
    lock = threading.Lock()
    idx = [0]

    class SeqSavant:
        def complete(self, messages, **kw):
            with lock:
                i = idx[0]
                idx[0] += 1
            return SimpleNamespace(parsed={"files": responses[i]}, usage=usage, cost_usd=0.001)

    res = nw.narrow(SeqSavant(), "t", texts, cands, samples=3)
    assert res.ok and res.edit == ["a.py"] and res.context == ["b.py"]
    assert round(res.cost_usd, 4) in (0.002, 0.003)  # 0.002 if identical rolls finish first (early-exit)

    # 2. Early-exit cancels slow 3rd roll when first 2 agree on identical (edit, context) sets
    cancelled = threading.Event()
    idx2 = [0]

    class EarlyExitSavant:
        def hedged_complete(self, *a, **kw):  # pragma: no cover - marker for cancel_event support
            raise NotImplementedError

        def complete(self, messages, **kw):
            with lock:
                i = idx2[0]
                idx2[0] += 1
            if i == 2:
                ce = kw["cancel_event"]
                for _ in range(100):
                    if ce.is_set():
                        cancelled.set()
                        raise SavantDeadlineError("cancelled")
                    time.sleep(0.01)
            return SimpleNamespace(parsed={"files": [{"file": "a.py", "role": "edit", "why": "ok"}]},
                                   usage=usage, cost_usd=0.001)

    res2 = nw.narrow(EarlyExitSavant(), "t", texts, cands, samples=3)
    assert res2.ok and res2.edit == ["a.py"] and res2.context == []
    assert cancelled.wait(timeout=1.0), "3rd slow sample should be cancelled on unanimous 2-of-3"

    # 3. target_valid cancels slow tail roll on k=7 without triggering 2-of-3 unanimous early-exit
    cancelled7 = threading.Event()
    idx7 = [0]

    class TargetValidSavant:
        def hedged_complete(self, *a, **kw):  # pragma: no cover
            raise NotImplementedError

        def complete(self, messages, **kw):
            with lock:
                i = idx7[0]
                idx7[0] += 1
            if i == 6:
                ce = kw["cancel_event"]
                for _ in range(100):
                    if ce.is_set():
                        cancelled7.set()
                        raise SavantDeadlineError("cancelled")
                    time.sleep(0.01)
            # Only rolls 4 and 5 include secondary file b.py -> must NOT early-exit after rolls 0 & 1!
            files = [{"file": "a.py", "role": "edit", "why": "main"}]
            if i in (4, 5):
                files.append({"file": "b.py", "role": "context", "why": "secondary"})
            return SimpleNamespace(parsed={"files": files}, usage=usage, cost_usd=0.001)

    res7 = nw.narrow(TargetValidSavant(), "t", texts, cands, samples=7, target_valid=6, min_votes=2)
    assert res7.ok and res7.edit == ["a.py"] and res7.context == ["b.py"]
    assert cancelled7.wait(timeout=1.0), "7th slow straggler should be cancelled once 6 valid rolls return"


def test_span_extract_diverse_k3_decorator_and_padding() -> None:
    from types import SimpleNamespace

    from zerogrep.tools.span_extract import SPAN_RECALL_INSTRUCTIONS, extract_spans

    src = "\n".join(
        [
            "import os",
            "",
            "@staticmethod",
            "def alpha():",
            "    return 1",
            "",
            "",
            "",
            "",
            "",
            "def beta():",
            "    return 2",
            "",
            "x = 3",
        ]
    )
    usage = SimpleNamespace(prompt_tokens=10, cached_tokens=0, reasoning_tokens=1, completion_tokens=2)
    prompts_seen: list[str] = []
    lock = threading.Lock()

    class DiverseSavant:
        def complete(self, messages, **kw):
            body = messages[1]["content"]
            with lock:
                prompts_seen.append(body)
            is_recall = SPAN_RECALL_INSTRUCTIONS[:40] in body
            span = (
                {"file": "m.py", "start_line": 5, "end_line": 5, "symbol": "alpha", "quote": "return 1"}
                if is_recall
                else {"file": "m.py", "start_line": 12, "end_line": 12, "symbol": "beta", "quote": "return 2"}
            )
            return SimpleNamespace(parsed={"spans": [span]}, usage=usage, cost_usd=0.001)

    res = extract_spans(DiverseSavant(), "fix", {"m.py": src}, ["m.py"], samples=3, context_lines=0)
    assert not res.fell_back
    assert sum(SPAN_RECALL_INSTRUCTIONS[:40] in p for p in prompts_seen) == 2
    # Decorator @staticmethod (line 3) is preserved when expanding alpha, and union keeps both alpha & beta
    assert res.merged_spans_by_file() == {"m.py": [{"start": 3, "end": 5}, {"start": 11, "end": 12}]}

    # context_lines=3 expands alpha to 1..8 and beta to 8..14 -> merged to 1..14
    res_pad = extract_spans(DiverseSavant(), "fix", {"m.py": src}, ["m.py"], samples=3, context_lines=3)
    assert res_pad.merged_spans_by_file() == {"m.py": [{"start": 1, "end": 14}]}



