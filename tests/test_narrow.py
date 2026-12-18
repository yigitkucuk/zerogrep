"""Precise mode: the Savant read that removes files from `locate`'s answer (zerogrep/tools/narrow.py)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.test_mcp_server import _routing_engine
from zerogrep.tools import narrow as nw

TEXTS = {"pkg/a.py": "def a():\n    return 1\n", "pkg/b.py": "def b():\n    return 2\n",
         "pkg/c.py": "def c():\n    return 3\n"}
CANDS = [("pkg/a.py", 0.99), ("pkg/b.py", 0.9), ("pkg/c.py", 0.4)]


class FakeSavant:
    def __init__(self, files: list[dict[str, Any]] | Exception) -> None:
        self.files, self.calls = files, []

    def complete(self, messages: list[dict[str, str]], **kw: Any) -> Any:
        self.calls.append((messages, kw))
        if isinstance(self.files, Exception):
            raise self.files
        usage = SimpleNamespace(prompt_tokens=100, cached_tokens=0, reasoning_tokens=5, completion_tokens=20)
        return SimpleNamespace(parsed={"files": self.files}, usage=usage, cost_usd=0.002)


def test_narrow_keeps_only_candidates_it_was_shown_in_ranking_order():
    savant = FakeSavant([{"file": "pkg/c.py", "role": "context", "why": "defines the constant"},
                         {"file": "pkg/a.py", "role": "edit", "why": "the bug is here"},
                         {"file": "pkg/invented.py", "role": "edit", "why": "not a candidate"},
                         {"file": "pkg/a.py", "role": "context", "why": "second mention is ignored"}])
    res = nw.narrow(savant, "fix a", TEXTS, CANDS, samples=1)
    assert res.ok and res.edit == ["pkg/a.py"] and res.context == ["pkg/c.py"]
    assert res.why["pkg/a.py"] == "the bug is here" and "pkg/invented.py" not in res.why
    assert res.shown == ["pkg/a.py", "pkg/b.py", "pkg/c.py"] and res.cost_usd == 0.002
    (messages, kw), = savant.calls
    assert kw["deadline_s"] == nw.NARROW_DEADLINE_S and kw["schema"][1] is nw.NARROW_SCHEMA
    body = messages[1]["content"]
    assert body.index("pkg/a.py") < body.index("pkg/b.py") < body.index("<task>")  # best first, task after the files
    assert "return 2" in body  # full text, not an outline


def test_narrow_reports_a_failed_or_empty_read_instead_of_raising():
    from zerogrep.clients.savant import SavantDeadlineError

    cut = nw.narrow(FakeSavant(SavantDeadlineError("slow")), "t", TEXTS, CANDS, samples=1)
    assert not cut.ok and cut.cut_off == nw.NARROW_ATTEMPTS and "cut off" in cut.error
    broke = nw.narrow(FakeSavant(RuntimeError("503")), "t", TEXTS, CANDS, samples=1)
    assert not broke.ok and "RuntimeError" in broke.error
    empty = nw.narrow(FakeSavant([]), "t", TEXTS, CANDS, samples=1)
    assert not empty.ok and empty.error == "the narrow read kept no candidate"
    assert not nw.narrow(FakeSavant([]), "t", {}, CANDS, samples=1).ok  # nothing to read: no call needed


def test_build_pack_lists_what_does_not_fit_and_cuts_a_long_file(monkeypatch):
    monkeypatch.setattr(nw, "NARROW_BUDGET_TOKENS", 60)
    monkeypatch.setattr(nw, "NARROW_FILE_TOKENS", 40)
    texts = {"big.py": "\n".join(f"x{i} = {i}" for i in range(200)), "small.py": "y = 1\n", "other.py": "z = 2\n"}
    pack, shown, listed = nw.build_pack(texts, [("big.py", 1.0), ("small.py", 0.5), ("gone.py", 0.4), ("other.py", 0.3)])
    assert shown == ["big.py"] and listed == ["small.py", "other.py"]  # the first file is always shown
    assert "more lines not shown" in pack and "<not_shown>\nsmall.py\nother.py\n</not_shown>" in pack


def test_bench_policies_fall_back_to_the_stored_answer():
    from benchmarks.public_contextbench_precise import apply

    stored = {"ranked": ["a", "b", "c", "d"], "returned": ["a", "b", "c", "d"]}
    rec = {"edit": ["b"], "context": ["d"], "error": None}
    assert apply("edit", rec, stored) == ["b"]
    assert apply("edit_context", rec, stored) == ["b", "d"]
    assert apply("edit_top1", rec, stored) == ["a", "b"]
    assert apply("edit_context_top1", rec, stored) == ["a", "b", "d"]
    assert apply("edit", {"edit": [], "context": ["d"], "error": None}, stored) == stored["returned"]
    assert apply("edit_context_top1", {"edit": [], "context": [], "error": "cut off"}, stored) == stored["returned"]


def test_engine_precise_mode_uses_savant_first_and_edit_context(repo: Path, settings) -> None:
    engine, _ = _routing_engine(repo, settings, "locate")
    full = engine.locate("validate the input before clamping", deep=False)
    assert len(full.candidates) >= 3
    first, second, third = (p for p, _ in full.candidates[:3])
    # Savant selects third (edit) and second (context), omitting Snap's #1: order and set follow Savant.
    engine._savant = FakeSavant([
        {"file": third, "role": "edit", "why": "clamps here"},
        {"file": second, "role": "context", "why": "defines the bound"},
    ])
    res = engine.locate("validate the input before clamping", precise=True)
    assert res.mode == "precise" and res.paths == [third, second]
    assert [p for p, _ in res.candidates[:3]] == [third, second, first]
    assert res.files[0].source == "snap+savant" and res.files[0].why == "[edit] clamps here"
    assert res.files[1].why == "[context] defines the bound"
    assert nw.NARROW_TARGET_VALID <= len(engine._savant.calls) <= nw.NARROW_SAMPLES and res.savant["edit"] == [third]
    assert "ZeroGrep locate (precise)" in res.to_markdown()

    engine._savant = FakeSavant(RuntimeError("503"))  # a failed read never costs the answer
    res = engine.locate("validate the input before clamping", precise=True)
    assert res.paths == full.paths and "default answer returned" in res.error
