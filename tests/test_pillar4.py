"""Pillar 4 scoring/rendering and the extra code-context baselines (jedi navigation, ranked repo map)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from benchmarks import pillar4_fresh_repo as p4
from scripts import render_readme_tables as rt


def _git_repo(tmp: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp, check=True)
    return tmp


FILES = {
    "pkg/__init__.py": "",
    "pkg/errors.py": "class TimeoutFailure(Exception):\n    pass\n\n\ndef raise_timeout():\n    raise TimeoutFailure()\n",
    "pkg/session.py": "from pkg.errors import TimeoutFailure, raise_timeout\n\n\nclass Session:\n"
                      "    def send(self):\n        raise_timeout()\n\n    def close(self):\n        return TimeoutFailure\n",
    "pkg/unrelated.py": "def add(a, b):\n    return a + b\n",
}


def test_score_counts_src_only_and_all_found():
    item = {"gt_files": ["src/a.py", "src/b.py"], "zero_keyword_files": ["src/b.py"]}
    s = p4.score(item, ["src/a.py", "./src/b.py:12", "tests/test_a.py"])
    assert s["file_recall"] == 1.0 and s["all_found"] and s["precision"] == 1.0  # test file ignored
    s = p4.score(item, ["src/a.py", "src/c.py"])
    assert s["file_recall"] == 0.5 and not s["all_found"] and s["precision"] == 0.5 and s["zero_keyword_recall"] == 0.0
    assert p4.score(item, [])["precision"] == 0.0


def test_repo_map_ranks_files_defining_mentioned_identifiers(tmp_path):
    from benchmarks.code_intel import RepoMap

    rm = RepoMap(_git_repo(tmp_path, FILES))
    ranked = [f for f, _ in rm.rank("Make TimeoutFailure carry the request id")]
    assert ranked.index("pkg/errors.py") < ranked.index("pkg/unrelated.py")
    text = rm.render("Make TimeoutFailure carry the request id", budget_tokens=200)
    assert text.startswith("pkg/errors.py:") and "class TimeoutFailure(Exception):" in text


def test_jedi_navigation_finds_definitions_and_cross_file_references(tmp_path):
    pytest.importorskip("jedi")
    from benchmarks.code_intel import JediNav

    nav = JediNav(_git_repo(tmp_path, FILES))
    assert nav.find_definition({"symbol": "Session.send"}).startswith("pkg/session.py:5:")
    refs = nav.find_references({"symbol": "TimeoutFailure"})
    assert "pkg/errors.py:1:" in refs and "pkg/session.py:1:" in refs and "pkg/session.py:9:" in refs
    assert nav.find_definition({"symbol": "missing"}) == "no definitions"


def _p4_result(tmp: Path) -> dict:
    def arm(af, rec, lat, cost):
        return {"n": 22, "all_found_rate": {"mean": af, "ci95": [af / 2, min(1, af * 1.5)], "n": 22},
                "file_recall": {"mean": rec, "ci95": [rec - 0.1, rec + 0.1], "n": 22},
                "precision": {"mean": 0.6}, "zero_keyword_recall": {"mean": rec - 0.1},
                "median_latency_s": lat, "mean_cost_usd": cost, "mean_tool_calls": None}
    s = {"rag_64k": arm(0.1, 0.4, 14.0, 0.007), "rg_agent": arm(0.15, 0.45, 22.0, 0.003),
         "zerogrep": {**arm(0.5, 0.8, 7.5, 0.004), "setup": {"setup_s": 20.0, "cost_usd": 0.05, "prompt_tokens": 480000}}}
    items = [{"id": "w01", "gt_files": ["src/a.py", "src/b.py", "src/c.py"], "zero_keyword_files": ["src/c.py"]}]
    return {"pillar": 4, "status": "measured", "mode": "full", "generated_at": "2026-12-14T12:00:00Z",
            "summary": s, "items": items}


def test_render_p4_and_hero_clause(tmp_path):
    p4res = _p4_result(tmp_path)
    block = rt.render_p4(p4res)
    assert "| **ZeroGrep** | 50% |" in block and "7.5" in block and "$0.0500" in block
    m = rt._metrics({"pillar4": p4res})
    assert m["p4_all_best_arm"] == "rg_agent" and m["p4_lat_fastest"] == 14.0 and m["p4_recall_best_arm"] == "rg_agent"
    hero = rt.render_hero(m)
    assert "ZeroGrep file recall 80.0% at 7.5 s median per answer; most accurate baseline (rg agent) 45.0% at 22.0 s (22 wide changes)" in hero
    assert rt.render_p4({"pillar": 4, "status": "offline_only", "items": p4res["items"]}).startswith("_Dataset built: 1 held-out")


def test_render_p4_shows_v2_rows_and_relabels_v1(tmp_path):
    p4res = _p4_result(tmp_path)
    arm = p4res["summary"]["rg_agent"]
    p4res["summary"]["zerogrep_v2_fast"] = {**arm, "file_recall": {"mean": 0.82}, "median_latency_s": 9.0}
    p4res["summary"]["zerogrep_v2"] = {**arm, "file_recall": {"mean": 0.9}, "median_latency_s": 30.0}
    p4res["config"] = {"rerun_after_timer_fix": ["rag_64k", "zerogrep"]}
    block = rt.render_p4(p4res)
    assert "| ZeroGrep v0.1 (one whole-repo call) | 50% |" in block and "| **ZeroGrep v0.2 fast** (Snap sweep only) |" in block
    assert "Re-run after the v0.2 timer fix" in block and "64K keyword RAG, ZeroGrep" in block
    m = rt._metrics({"pillar4": p4res})
    assert m["p4_is_v2"] and m["p4_recall_zg"] == 0.9 and m["p4_recall_v1"] == 0.8 and m["p4_recall_best"] == 0.45
    assert "ZeroGrep v0.2 file recall 90.0% at 30.0 s median per answer (v0.1: 80.0% at 7.5 s)" in rt.render_hero(m)


def _p5_result() -> dict:
    def arm(f1, p, r, lat, **kw):
        return {"n": 2, "errors": 0, "f1": {"mean": f1, "ci95": [f1 / 2, min(1, f1 * 1.2)]}, "precision": {"mean": p},
                "recall": {"mean": r}, "rules_recall_90": {"mean": 1.0 if r >= 0.9 else 0.0}, "median_latency_s": lat,
                "mean_cost_usd": 0.02, "mean_tool_calls": kw.get("calls"), "mean_functions_judged": kw.get("judged"),
                "micro": {"f1": round(f1 * 0.8, 4)}}
    targets = [
        {"id": "p5_f1_vs_v1", "metric": "f1", "new": "zerogrep_sweep", "old": "zerogrep", "kind": "ratio_min", "value": 2.0,
         "text": "at least 2x v0.1"},
        {"id": "p5_f1_vs_best", "metric": "f1", "new": "zerogrep_sweep", "old": "best_baseline", "kind": "ratio_min",
         "value": 2.0, "text": "at least 2x the best baseline"},
        {"id": "p5_latency", "metric": "median_latency_s", "new": "zerogrep_sweep", "old": "zerogrep", "kind": "abs_max",
         "value": 5.0, "text": "at most 5 s per rule"}]
    items = [{"id": "X001", "split": "test", "gt_sites": ["a", "b", "c"]}, {"id": "X002", "split": "test", "gt_sites": ["d"]},
             {"id": "D001", "split": "dev", "gt_sites": ["e"]}]
    return {"pillar": 5, "status": "measured", "mode": "full", "generated_at": "2026-12-14T12:00:00Z",
            "corpus": {"functions": 1073, "files": 130, "ruff": "ruff 0.17.7"}, "config": {"v2_targets": targets},
            "items": items,
            "summary": {"rg_agent": arm(0.2, 0.9, 0.12, 60.0, calls=8.0), "rg_agent_long": arm(0.3, 0.8, 0.2, 200.0, calls=30.0),
                        "zerogrep": arm(0.1, 0.5, 0.06, 40.0), "zerogrep_sweep": arm(0.7, 0.55, 0.98, 6.0, judged=1073)}}


def test_render_p5_table_hero_clause_and_targets():
    res = {"pillar5": _p5_result()}
    block = rt.render_p5(res["pillar5"])
    assert "| **ZeroGrep v0.2 sweep** (Snap only) | 0.70 [0.35–0.84] | 0.56 | 55.0% | 98.0% | 100% | 6.0 | $0.0200 | all 1,073 functions |" in block
    assert "Pooled F1" in block and "counts every flagged function once" in block
    assert "| rg agent, 4× budget (32 turns, 256K) | 0.30" in block and "30.0 tool calls" in block
    assert "2 held-out rules (plus 1 dev rules, not in the headline), 4 flagged functions to find among 1,073 functions in 130 files" in block
    m = rt._metrics(res)
    assert m["p5_best_arm"] == "rg_agent_long" and m["p5_f1_best"] == 0.3 and m["p5_f1_v1"] == 0.1
    hero = rt.render_hero(m)
    assert "0.70 macro F1" in hero and "98.0% recall" in hero and "6.0 s/rule" in hero and "rg agent with 4× budget" in hero
    v2 = rt.render_v2(res)
    assert "| Pillar 5 | Audit F1, function level | 0.10 | 0.70 | +600% (7.0×) | at least 2x v0.1 | yes |" in v2
    assert "| 0.30 (rg agent with 4× budget) | 0.70 | +133% (2.3×) | at least 2x the best baseline | yes |" in v2
    assert "| Pillar 5 | Median seconds per rule | 40.0 | 6.0 | −85% | at most 5 s per rule | **no** |" in v2
    assert "2 of 3 targets met" in v2
    assert rt.render_p5({"pillar": 5, "status": "offline_only", "items": res["pillar5"]["items"]}).startswith("_Dataset built")
    assert "Not yet measured" in rt.render_v2({})


def test_render_p4_shows_first_run_next_to_the_rerun_when_both_were_measured():
    def arm(recall):
        return {"n": 18, "errors": 0, "all_found_rate": {"mean": 0.5}, "file_recall": {"mean": recall},
                "precision": {"mean": 0.7}, "median_latency_s": 30.0, "mean_cost_usd": 0.008}
    p4 = {"pillar": 4, "status": "measured", "mode": "full", "generated_at": "2026-12-14T12:00:00Z",
          "summary_scope": "test split", "config": {"rerun_after_timer_fix": ["zerogrep"]},
          "items": [{"id": f"w{i}", "split": "test"} for i in range(18)],
          "summary": {"rg_agent": arm(0.685), "zerogrep": arm(0.784), "zerogrep_v2": arm(0.8), "zerogrep_v2_fast": arm(0.7)},
          "first_run": {"summary": {"zerogrep": arm(0.647)}}}
    block = rt.render_p4(p4)
    assert "64.7% → 78.4%" in block and "does not score the same twice" in block
    p4.pop("first_run")
    assert "does not score the same twice" not in rt.render_p4(p4)


def _p2_arm(recall, full, latency):
    return {"n_pr": 20, "n_control": 4, "errors": 0, "file_recall": {"mean": recall, "ci95": [recall - 0.1, recall + 0.1]},
            "full_set_recall": {"mean": full}, "mean_latency_s": latency, "mean_cost_usd": 0.007}


def test_render_p2_shows_first_run_next_to_the_rerun_and_compares_each_measure_with_its_own_best_baseline():
    p2 = {"pillar": 2, "status": "measured", "mode": "full", "generated_at": "2026-12-14T18:10:00Z",
          "config": {"rerun_after_timer_fix": ["rag_64k"], "workers": {"zerogrep": 1, "other_arms": 4}},
          "summary": {"rag_64k": _p2_arm(0.631, 0.7, 55.1), "repomap_agent": _p2_arm(0.633, 0.6, 34.3),
                      "zerogrep": _p2_arm(0.739, 0.75, 112.2)},
          "first_run": {"summary": {"rag_64k": _p2_arm(0.621, 0.6, 7.0)}}}
    block = rt.render_p2(p2)
    assert "73.9%" in block and "63.3%" in block and "docs/BENCHMARK_NOTES.md" in block
    m = rt._metrics({"pillar2": p2})
    assert m["recall_best_arm"] == "repomap_agent"  # best recall
    assert m["full_best"] == 0.7  # but another baseline finds every file more often: compare against that one


def test_headline_and_thread_name_the_v2_live_agent_arm_once_it_is_measured():
    def arm(p):
        return {"n": 10, "pass_at_1": p, "passed": int(p * 10), "mean_read_tool_calls": 17.0}
    s = {k: arm(v) for k, v in {"A": 0.7, "B": 0.6, "C": 0.6, "D": 0.5}.items()}
    s["read_call_reduction_pct_C_vs_A"] = 23.5
    p3 = {"pillar": 3, "status": "measured", "mode": "full", "summary": dict(s)}
    assert rt._metrics({"pillar3": p3})["pass_E"] is None
    assert "vs E" not in rt.render_hero(rt._metrics({"pillar3": p3}))
    p3["summary"]["E"] = arm(0.4)
    m = rt._metrics({"pillar3": p3})
    assert m["pass_E"] == 0.4
    assert "vs E 40.0%" in rt.render_hero(m)
    assert any("C (+ZeroGrep) 60.0%" in t for t in rt._launch_thread(m))
