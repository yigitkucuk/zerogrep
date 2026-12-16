"""v0.2 sweep path: repository skeleton, Snap sweeps (files and functions), the locate cutoff, Pillar 5 scoring.

Everything here runs offline against a fake Snap that answers from the question text.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks import pillar5_sweep as p5
from zerogrep.clients.savant import SavantClient, SavantDeadlineError
from zerogrep.clients.savant import SubQHTTPError as HTTPError
from zerogrep.index.skeleton import build_skeleton, enclosing_function, outline_file
from zerogrep.packer.canonical import PackConfig
from zerogrep.tools.locate import FocusBuilder, Locator, RepoView, select_files
from zerogrep.tools.sweep import SnapSweeper, confirm_candidates, sweep_rule

SRC = '''"""Payment helpers."""
import os


class Gateway:
    """Talks to the bank."""

    @staticmethod
    def ping(host, unused):
        return os.name + host

    def charge(self, amount):
        def retry(n):
            return n + amount
        try:
            return retry(1)
        except Exception:
            return None


def total(items):
    return sum(items)
'''


class FakeResp:
    def __init__(self, answers: dict[str, float], tokens: int) -> None:
        self.answers, self.input_tokens, self.cost_usd, self.calls = answers, tokens, tokens * 4e-8, 1

    def noul(self, key: str, default: float | None = None) -> float | None:
        return self.answers.get(key, default)


class FakeSnap:
    """Scores each question with `rule(question_text, state)`; records every call."""

    def __init__(self, rule: Any, fail_over: int | None = None) -> None:
        self.rule, self.calls, self.fail_over = rule, [], fail_over

    def decide(self, state: Any, questions: dict[str, dict[str, Any]], *, tag: str | None = None) -> FakeResp:
        assert all(len(k) <= 100 and re.fullmatch(r"\w+", k) for k in questions), "Snap rejects long/odd keys"
        if self.fail_over is not None and len(questions) > self.fail_over:
            raise HTTPError(413, "state too large")
        self.calls.append((state, questions, tag))
        return FakeResp({k: self.rule(json.dumps(q), state) for k, q in questions.items()}, 100)


def test_skeleton_outlines_python_and_lists_every_function():
    o = outline_file("pay/gateway.py", SRC)
    assert o.language == "python" and "class Gateway()" in o.outline and "def charge(self, amount)" in o.outline
    assert "return sum(items)" not in o.outline  # bodies are not part of the outline
    units = {u.qualname: u for u in o.functions}
    assert set(units) == {"Gateway.ping", "Gateway.charge", "Gateway.charge.retry", "total"}
    assert units["Gateway.ping"].kind == "method" and units["Gateway.ping"].first == units["Gateway.ping"].start - 1
    assert units["Gateway.charge.retry"].kind == "nested" and units["total"].kind == "function"
    inner = enclosing_function(o.functions, units["Gateway.charge.retry"].start + 1)
    assert inner is not None and inner.qualname == "Gateway.charge.retry"  # innermost wins
    assert enclosing_function(o.functions, 2) is None
    assert outline_file("bad.py", "def broken(:\n").functions  # unparsable Python falls back to the regex
    assert outline_file("README.md", "# Title\n\ntext\n## Usage\n").outline.splitlines() == ["# Title", "## Usage"]


def test_rank_files_scores_every_file_and_splits_a_rejected_shard():
    outlines = build_skeleton({f"pkg/{'deep/' * 30}m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(9)})
    snap = FakeSnap(lambda q, _s: 0.9 if "m3.py" in q else 0.1, fail_over=4)
    rank = SnapSweeper(snap, max_workers=2).rank_files("change f3", outlines)
    assert len(rank.scores) == 9 and not rank.usage.errors  # 150-char paths still get short question keys
    assert rank.ranked()[0][0].endswith("m3.py") and rank.usage.snap_calls == len(snap.calls) >= 3


def test_sweep_focused_asks_about_every_function_once():
    files = {"pay/gateway.py": SRC, "pay/empty.py": "X = 1\n"}
    snap = FakeSnap(lambda q, _s: 0.95 if "Gateway.charge`" in q else 0.05)
    sw = SnapSweeper(snap).sweep_focused("catches Exception", files, build_skeleton(files), batch_units=2)
    assert sw.units_scanned == 4 and len(sw.verdicts) == 4 and sw.files_scanned == 1
    assert [v.unit.qualname for v in sw.flagged(0.5)] == ["Gateway.charge"]
    shown = [f for state, _, _ in snap.calls for f in state["functions"]]
    assert len(shown) == 4 and len(snap.calls) == 2  # two functions per call
    ping = next(f for f in shown if f["name"] == "Gateway.ping")
    assert ping["kind"] == "method of class Gateway" and "@staticmethod" in ping["source"]
    assert ping["source"].startswith("8| ")  # real line numbers, decorator included


def test_sweep_rule_reports_failed_calls_instead_of_hiding_them():
    files = {"pay/gateway.py": SRC}

    class Broken(FakeSnap):
        def decide(self, state: Any, questions: Any, *, tag: str | None = None) -> FakeResp:
            raise RuntimeError("boom")

    rs = sweep_rule(SnapSweeper(Broken(None)), "rule", files, build_skeleton(files))
    assert rs.flagged == [] and rs.sweep.usage.errors and "Incomplete" in rs.to_markdown("rule")
    ok = sweep_rule(SnapSweeper(FakeSnap(lambda q, _s: 0.8 if "total" in q else 0.0)), "rule", files,
                    build_skeleton(files))
    assert [v.unit.qualname for v in ok.flagged] == ["total"] and ok.mode == "snap"
    assert "`pay/gateway.py:21` `total`" in ok.to_markdown()


def test_sweep_answer_lists_near_misses_and_groups_what_an_earlier_sweep_already_named():
    files = {"pay/gateway.py": SRC}
    score = {"Gateway.ping`": 0.05, "Gateway.charge`": 0.9, "Gateway.charge.retry`": 0.35, "total`": 0.7}
    snap = FakeSnap(lambda q, _s: next(v for k, v in score.items() if f"`{k}" in q))
    first = sweep_rule(SnapSweeper(snap), "rule", files, build_skeleton(files))
    assert [v.unit.qualname for v in first.flagged] == ["Gateway.charge", "total"]
    assert [v.unit.qualname for v in first.near] == ["Gateway.charge.retry"]  # 0.20 <= score < 0.50; ping is neither
    md = first.to_markdown("rule")
    assert "## Flagged functions\n" in md and "Follow-up sweep" not in md and "Flagged again" not in md
    assert "## Near misses (1 functions scored 0.20-0.50" in md
    assert "`pay/gateway.py:13` `Gateway.charge.retry` (lines 13-14, score 0.35)" in md.split("## Near misses")[1]
    assert [n["function"] for n in first.to_dict()["near"]] == ["Gateway.charge.retry"]

    # a reworded sweep flags one more function: only that one is spelled out, the repeats are grouped by file
    score.update({"Gateway.ping`": 0.8, "Gateway.charge.retry`": 0.3})
    again = sweep_rule(SnapSweeper(snap), "reworded rule", files, build_skeleton(files))
    md = again.to_markdown("reworded rule", first.keys())
    assert "Follow-up sweep: 1 of the 3 flagged functions are new; 2 were already listed" in md
    new, rest = md.split("## Flagged functions (new in this sweep)")[1].split("## Flagged again")
    assert "`Gateway.ping`" in new and "Gateway.charge`" not in new and "`total`" not in new
    assert "- `pay/gateway.py`: `Gateway.charge` 12, `total` 21" in rest
    assert "Near misses" not in md  # its one near miss was already listed by the first sweep
    assert again.keys() == first.keys() | {"pay/gateway.py::Gateway.ping@9"}


def test_confirm_sets_verdicts_and_falls_back_when_savant_is_cut_off():
    files = {"pay/gateway.py": SRC}
    sweep = SnapSweeper(FakeSnap(lambda q, _s: 0.9)).sweep_focused("rule", files, build_skeleton(files))

    class Savant:
        def __init__(self, fail: bool) -> None:
            self.fail, self.n = fail, 0

        def complete(self, messages: Any, **kw: Any) -> Any:
            self.n += 1
            if self.fail:
                raise SavantDeadlineError("slow")
            ids = re.findall(r'<candidate id="(c\d+)"', messages[1]["content"])
            verdicts = [{"id": i, "evidence": "e", "violates": i == "c0"} for i in ids]
            usage = type("U", (), {"prompt_tokens": 10})()
            return type("R", (), {"parsed": {"verdicts": verdicts}, "cost_usd": 0.001, "usage": usage})()

    good = confirm_candidates(Savant(False), "rule", sweep.verdicts, files)
    assert good["calls"] == 1 and [v.confirmed for v in sorted(sweep.verdicts, key=lambda v: v.unit.start)][0]
    assert sum(bool(v.confirmed) for v in sweep.verdicts) == 1
    slow = Savant(True)
    rs = sweep_rule(SnapSweeper(FakeSnap(lambda q, _s: 0.9)), "rule", files, build_skeleton(files), savant=slow,
                    confirm=True)
    assert slow.n == 2 and rs.confirm_cut_off == 2 and len(rs.flagged) == 4  # Snap verdicts stand


def test_select_files_keeps_confident_files_and_a_low_bar_for_the_leaders():
    scores = {"a": 0.9, "b": 0.25, "c": 0.05, "d": 0.03, "e": 0.03, "f": 0.01}
    assert select_files(scores) == ["a", "b", "c", "d"]  # e is rank 5: below 0.2 and outside the lead
    assert select_files({"a": 0.01, "b": 0.0}) == ["a"]  # never empty
    assert select_files({"a": 0.9, "b": 0.01, "c": 0.5}) == ["a", "c"]


def test_locator_fast_ranks_then_judges_full_text(repo: Path):
    cfg = PackConfig(root=repo, max_commits=0)
    snap = FakeSnap(lambda q, _s: 0.9 if "util.py" in q else 0.01)
    res = Locator(cfg, SnapSweeper(snap)).locate("change clamp bounds")
    assert res.mode == "fast" and res.paths == ["pkg/util.py"] and res.error is None
    assert res.files[0].source == "snap" and set(res.files[0].lenses) == {"must", "impl", "diff"}
    skeleton, lenses = snap.calls[0][0], snap.calls[-1][0]
    assert "outline" in skeleton["files"][0] and "source" in lenses["files"][0]
    md = res.to_markdown()
    assert res.files_total == len(RepoView.scan(cfg).files) and "pkg/util.py" in md
    assert "`clamp` (L" in md and "def clamp(" in md  # top matched symbol + span + signature included


def test_locate_markdown_adds_symbols_only_for_top_3_files(repo: Path):
    for i in range(4):
        (repo / "pkg" / f"mod_{i}.py").write_text(f"def handle_item_{i}(val: int) -> int:\n    return val + {i}\n")
    cfg = PackConfig(root=repo, max_commits=0)
    snap = FakeSnap(lambda q, _s: 0.9 if "mod_" in q else 0.01)
    res = Locator(cfg, SnapSweeper(snap)).locate("update handle_item behavior")
    assert res.paths == [f"pkg/mod_{i}.py" for i in range(4)]
    md = res.to_markdown()
    for i in range(3):
        assert f"`handle_item_{i}` (L1-L2)" in md
    assert "`handle_item_3`" not in md


def test_locator_deep_unions_the_savant_read_and_drops_invented_paths(repo: Path):
    cfg = PackConfig(root=repo, max_commits=0)
    snap = FakeSnap(lambda q, _s: 0.9 if "util.py" in q else 0.0)

    class Savant:
        def complete(self, messages: Any, **kw: Any) -> Any:
            assert "<focus_pack" in messages[1]["content"] and kw["deadline_s"]
            usage = type("U", (), {"prompt_tokens": 9, "cached_tokens": 0, "reasoning_tokens": 1,
                                   "completion_tokens": 2})()
            files = [{"file": "pkg/app.py", "why": "caller"}, {"file": "pkg/ghost.py", "why": "invented"}]
            return type("R", (), {"parsed": {"files": files}, "usage": usage, "cost_usd": 0.002})()

    res = Locator(cfg, SnapSweeper(snap), Savant()).locate("change clamp bounds", deep=True)
    assert res.mode == "deep" and set(res.paths) == {"pkg/util.py", "pkg/app.py"}
    assert {f.path: f.source for f in res.files}["pkg/app.py"] == "savant" and res.cost_usd > 0.002


def test_focus_pack_shows_top_files_in_full_and_the_rest_as_outlines(repo: Path):
    fb = FocusBuilder(PackConfig(root=repo, max_commits=0), SnapSweeper(FakeSnap(
        lambda q, _s: 0.9 if "util.py" in q else 0.2)), budget_tokens=1, min_files=1, max_files=1)
    pack = fb.build("clamp")
    assert pack.full_files == ["pkg/util.py"] and pack.outline_files
    assert 'rank="1"' in pack.text and "<outlines>" in pack.text and "<directory_tree>" in pack.text


def test_savant_deadline_cuts_off_a_call_that_only_reasons(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        lines = [f'data: {json.dumps({"choices": [{"delta": {"reasoning": "hmm "}}]})}\n\n' for _ in range(50)]
        return httpx.Response(200, content="".join(lines).encode(), headers={"content-type": "text/event-stream"})

    client = SavantClient(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(SavantDeadlineError):
        client.complete([{"role": "user", "content": "x"}], deadline_s=1e-9)
    assert client.ledger.entries[-1]["kind"] == "savant_cut_off"


# ------------------------------------------------------------------ Pillar 5 scoring
def _units() -> dict[str, list[Any]]:
    return {"src/pay/gateway.py": outline_file("src/pay/gateway.py", SRC).functions}


def test_p5_resolves_sites_by_name_then_line():
    units = _units()
    key = p5.resolve_site(units, {"file": "./src/pay/gateway.py", "function": "charge", "line": 999})
    assert key == "src/pay/gateway.py::Gateway.charge@12"  # name wins over a wrong line
    assert p5.resolve_site(units, {"file": "src/pay/gateway.py", "function": "nope", "line": 14}) == \
        "src/pay/gateway.py::Gateway.charge.retry@13"  # unknown name: innermost function at that line
    assert p5.resolve_site(units, {"file": "src/pay/gateway.py", "function": "Gateway.ping", "line": 0}) == \
        "src/pay/gateway.py::Gateway.ping@9"
    assert p5.resolve_site(units, {"file": "src/ghost.py", "function": "x", "line": 1}) is None
    assert p5.resolve_site(units, {"file": "src/pay/gateway.py", "function": "nope", "line": 2}) is None


def test_p5_score_counts_unresolved_sites_as_false_positives():
    item = {"gt_sites": ["src/pay/gateway.py::Gateway.charge@12", "src/pay/gateway.py::total@21"],
            "gt_files": ["src/pay/gateway.py"]}
    s = p5.score(item, [{"file": "src/pay/gateway.py", "function": "charge", "line": 12},
                        {"file": "src/pay/gateway.py", "function": "charge", "line": 13},  # duplicate
                        {"file": "src/ghost.py", "function": "x", "line": 1}], _units())
    assert (s["tp"], s["fp"], s["fn"], s["unresolved"]) == (1, 1, 1, 1)
    assert s["precision"] == 0.5 and s["recall"] == 0.5 and s["f1"] == 0.5 and s["file_recall"] == 1.0
    assert p5.score(item, [], _units())["f1"] == 0.0


def test_p5_rule_text_drops_link_sections_and_states_defaults(monkeypatch):
    monkeypatch.setattr(p5, "_option_default", lambda o: "5")
    meta = {"code": "X001", "name": "too-many", "explanation": (
        "## What it does\nChecks things.\n\n## Why is this bad?\nBecause.\n\n## Options\n- `lint.x.max-things`\n\n"
        "## References\n- [Docs](https://example.com)\n\n[ref]: https://example.com\n")}
    text = p5.rule_text(meta)
    assert text.startswith("Rule X001 (too-many)") and "Checks things." in text and "Because." in text
    assert "References" not in text and "example.com" not in text
    assert text.endswith("## Settings in effect (Ruff defaults)\nlint.x.max-things = 5")


def test_p3_locate_tool_answers_from_snap_alone_and_records_what_it_spent(repo: Path):
    from benchmarks import pillar3_live_agent as p3

    snap = FakeSnap(lambda q, _s: 0.9 if "util.py" in q else 0.01)
    tools = p3.LocateTools(repo, {}, snap)
    (tool,) = tools.defs()
    assert tool.name == "zerogrep_locate" and "E" in p3.V2_ARMS and "E" not in p3.ARMS  # A-D's fingerprint is unchanged
    reply = tool.fn({"task": "change clamp bounds"})
    assert "pkg/util.py" in reply and tool.fn({"task": "  "}) == "error: empty request"
    use = tools.usage()
    (call,) = use["zerogrep_calls"]
    assert call["files"] == ["pkg/util.py"] and call["error"] is None and call["files_swept"] <= call["files_in_tree"]
    assert use["snap_cost_usd"] == call["cost_usd"] > 0 and use["zerogrep_setup"] is None


def test_skeleton_outlines_non_python_code_with_methods_and_keeps_python_exact():
    from zerogrep.index.skeleton import outline_file

    go = outline_file("pkg/cache.go", "package cache\n\ntype Cache struct {\n}\n\nfunc (c *Cache) Get(k string) string {\n\treturn \"\"\n}\n")
    assert go.language == "code" and [u.name for u in go.functions] == ["Cache", "Get"]
    assert "func (c *Cache) Get(k string) string {" in go.outline
    assert (go.functions[1].start, go.functions[1].end) == (6, 8)
    java = outline_file("A.java", "public class A {\n    private int n;\n    public int size() {\n        return n;\n    }\n}\n")
    assert [u.name for u in java.functions] == ["A", "size"]
    py = outline_file("a.py", "class K:\n    def run(self, x):\n        '''Run it.'''\n        return x\n")
    assert py.language == "python" and [u.qualname for u in py.functions] == ["K.run"]
    broken = outline_file("old.py", "def match(a):\n    print 'python 2'\n")  # unparsable: the keyword regex still names it
    assert [u.name for u in broken.functions] == ["match"]
