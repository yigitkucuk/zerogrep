"""Regression tests for Day 3 architecture, concurrency, grounding, narrow, and MCP upgrades."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import write

from zerogrep.cache.delta_tail import RepoRAMSession
from zerogrep.clients.savant import SavantDeadlineError
from zerogrep.packer.canonical import CODE_EXTS, PackConfig
from zerogrep.tools import narrow as nw
from zerogrep.tools.audit import audit_security, review_pr
from zerogrep.tools.primitives import ZeroGrepEngine
from zerogrep.tools.sweep_confirm import build_repo_ast_meta
from zerogrep.verify.grounding import Citation, CitationStatus, GroundingVerifier


def test_range_only_is_not_stamped_exact(repo: Path) -> None:
    gv = GroundingVerifier(repo)
    r = gv.verify(Citation(file="pkg/app.py", start_line=1, end_line=3))
    assert r.status == CitationStatus.SHIFTED
    assert r.evidence == "range_only"


def test_two_part_module_symbol_resolves_without_confusing_classes(repo: Path) -> None:
    write(repo, "pkg/helper_mod.py", "def compute(x):\n    return x + 1\n\nclass Foo:\n    def bar(self):\n        return 2\n")
    gv = GroundingVerifier(repo)
    r_ok = gv.verify(Citation(file="pkg/helper_mod.py", start_line=1, end_line=2, symbol="helper_mod.compute"))
    assert r_ok.status == CitationStatus.EXACT
    r_bad = gv.verify(Citation(file="pkg/helper_mod.py", start_line=4, end_line=6, symbol="Baz.bar"))
    assert r_bad.status == CitationStatus.UNGROUNDED


def test_delta_tail_concurrent_save_and_refresh(repo: Path, tmp_path: Path) -> None:
    cfg = PackConfig(root=repo, repo_name="demo")
    sess = RepoRAMSession.create(cfg, state_dir=tmp_path / "state")
    errs: list[Exception] = []

    def worker(i: int) -> None:
        try:
            sess.record_usage(100, 50, 10)
            sess.refresh(overrides={"pkg/util.py": f"def f():\n    return {i}\n"})
            sess.save()
            _ = sess.build_messages(f"q{i}")
        except Exception as e:
            errs.append(e)

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(worker, range(16)))
    assert not errs
    assert sess.stats.calls == 16
    assert (tmp_path / "state" / "session.json").is_file()


def test_narrow_caps_test_files_when_requested() -> None:
    texts = {
        "tests/test_a.py": "def test_a(): pass\n",
        "tests/test_b.py": "def test_b(): pass\n",
        "tests/test_c.py": "def test_c(): pass\n",
        "src/core.py": "def core(): return 1\n",
    }
    cands = [("tests/test_a.py", 0.99), ("tests/test_b.py", 0.98), ("tests/test_c.py", 0.97), ("src/core.py", 0.5)]
    _, shown, _ = nw.build_pack(texts, cands, max_test_files=2)
    assert shown.index("src/core.py") < shown.index("tests/test_c.py")


def test_sweep_confirm_single_stmt_try_return_not_flagged() -> None:
    meta = build_repo_ast_meta({
        "a.py": "def single():\n    try:\n        return g()\n    except Exception:\n        return None\n\n"
                "def multi():\n    try:\n        x = g()\n        return x\n    except Exception:\n        return None\n"
    })
    assert meta["a.py::single@1"].try_return_has_prior_stmt is False
    assert "lone_statement_in_try" in meta["a.py::single@1"].render()
    assert meta["a.py::multi@7"].try_return_has_prior_stmt is True
    assert "after_prior_stmt" in meta["a.py::multi@7"].render()


def test_verify_change_timeout_fails_closed(repo: Path, settings) -> None:
    write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text() + "\n# change\n")

    class SlowSavant:
        def complete(self, *a, **kw):
            raise SavantDeadlineError("timeout")

    eng = ZeroGrepEngine(repo, settings=settings, use_snap=False)
    eng._savant = SlowSavant()
    res = eng.verify_change("check edit")
    assert res.verdict == "revise"
    assert res.abstained is True


def test_savant_read_stream_unblocks_on_cancel() -> None:
    from zerogrep.clients.savant import SavantClient
    from zerogrep.config import Settings

    closed = threading.Event()

    class FakeResp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            closed.set()

        def close(self):
            closed.set()

        def iter_lines(self):
            closed.wait(5.0)
            raise OSError("socket closed")
            yield ""  # pragma: no cover

    class FakeHTTP:
        def stream(self, *a, **kw):
            return FakeResp()

    client = SavantClient.__new__(SavantClient)
    client._http = FakeHTTP()
    _ = Settings
    ev = threading.Event()
    threading.Timer(0.1, ev.set).start()
    t0 = time.perf_counter()
    with pytest.raises(SavantDeadlineError):
        client._read_stream({"model": "m"}, 60.0, {}, t0, {}, {}, {}, cancel_event=ev)
    assert time.perf_counter() - t0 < 2.0
    assert closed.is_set()


def test_audit_review_pr_and_security_wire_cleanly(repo: Path, settings) -> None:
    class MockSavant:
        def __init__(self, payload: dict):
            self.payload = payload

        def complete(self, *a, **kw):
            u = SimpleNamespace(prompt_tokens=500, cached_tokens=400, completion_tokens=50, reasoning_tokens=10)
            return SimpleNamespace(parsed=self.payload, usage=u, cost_usd=0.001)

    eng = ZeroGrepEngine(repo, settings=settings, use_snap=False)
    eng._savant = MockSavant({"findings": [{"path": "pkg/app.py", "line": 2, "category": "bug", "severity": "high", "confidence": "high", "description": "real bug"}]})
    r = review_pr(eng, diff="diff --git a/pkg/app.py b/pkg/app.py\n+x = 1\n", samples=1, verify=False)
    assert len(r.findings) == 1 and "real bug" in r.to_markdown()

    eng._savant = MockSavant({"findings": [{"type": "regex-dos", "severity": "high", "confidence": "high", "filesRelated": [{"file": "pkg/app.py", "line": 1, "type": "source"}, {"file": "pkg/app.py", "line": 9999, "type": "sink"}], "description": "evil regex", "remediation": "anchor it"}]})
    s = audit_security(eng, samples=1, verify=False)
    assert len(s.findings) == 1 and s.findings[0]["type"] == "redos"
    assert s.findings[0]["filesRelated"][1]["line"] < 9999


def test_code_exts_include_sol_tf_proto() -> None:
    for ext in (".sol", ".tf", ".proto", ".graphql", ".cxx"):
        assert ext in CODE_EXTS
