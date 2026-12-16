"""Offline unit tests for Gate-1 span extraction, SWE-bench-Live scorer, and leaderboard submission harnesses."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from benchmarks.public_contextbench_spans import aggregate_official_eval, build_pred_record
from benchmarks.public_swebench_live_loc import gold_files_from_patch, score, summarize
from zerogrep.tools.span_extract import (
    GroundedSpan,
    SpanExtractionResult,
    extract_spans,
    verify_spans_against_texts,
)

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SAMPLE_PY = """\
import math

def helper(x: int) -> int:
    # compute square
    y = x * x
    return y + 1

def unrelated() -> int:
    return 42
"""


def test_verify_spans_grounds_snaps_and_strips_ungrounded() -> None:
    texts = {"pkg/mod.py": SAMPLE_PY}
    raw = [
        # Exact quote inside helper() -> snaps to full helper() function lines 3..6
        {"file": "pkg/mod.py", "start_line": 5, "end_line": 5, "symbol": "helper", "quote": "y = x * x"},
        # Hallucinated quote & symbol -> quarantined
        {"file": "pkg/mod.py", "start_line": 1, "end_line": 3, "symbol": "ghost", "quote": "definitely_missing_xyz()"},
        # Non-existent file -> quarantined
        {"file": "pkg/nope.py", "start_line": 1, "end_line": 2, "symbol": "x", "quote": "import math"},
    ]
    verified, stats = verify_spans_against_texts(raw, texts, expand_to_function=True)
    assert len(verified) == 1
    assert verified[0].file == "pkg/mod.py"
    assert (verified[0].start_line, verified[0].end_line) == (3, 6)
    assert stats.total_raw == 3 and stats.exact == 1 and stats.stripped == 2


def test_span_extraction_merges_intervals_and_falls_back_cleanly() -> None:
    res = SpanExtractionResult(
        spans=[
            GroundedSpan(file="a.py", start_line=10, end_line=20),
            GroundedSpan(file="a.py", start_line=18, end_line=30),
            GroundedSpan(file="a.py", start_line=50, end_line=60),
        ]
    )
    assert res.merged_spans_by_file() == {"a.py": [{"start": 10, "end": 30}, {"start": 50, "end": 60}]}

    class _FailSavant:
        def complete(self, *a: Any, **kw: Any) -> Any:
            raise RuntimeError("boom")

    fb = extract_spans(_FailSavant(), "fix helper", {"pkg/mod.py": SAMPLE_PY}, ["pkg/mod.py"])
    assert fb.fell_back is True and len(fb.spans) == 1
    assert fb.spans[0].start_line == 1 and fb.spans[0].end_line == len(SAMPLE_PY.splitlines())


def test_contextbench_pred_record_and_official_aggregation() -> None:
    pred = build_pred_record("owner__repo-1", ["a.py", "b.py"], {"a.py": [{"start": 1, "end": 10}]})
    assert pred["instance_id"] == "owner__repo-1"
    assert pred["traj_data"]["pred_files"] == ["a.py", "b.py"]
    assert pred["traj_data"]["pred_steps"][0]["symbols"] == {}

    rows = [
        {
            "instance_id": "id1",
            "final": {
                "file": {"coverage": 1.0, "precision": 0.5, "intersection": 1, "gold_size": 1, "pred_size": 2},
                "symbol": {"coverage": 0.5, "precision": 0.5, "intersection": 1, "gold_size": 2, "pred_size": 2},
                "span": {"coverage": 0.5, "precision": 0.5, "intersection": 50, "gold_size": 100, "pred_size": 100},
                "line": {"coverage": 0.5, "precision": 0.5, "intersection": 10, "gold_size": 20, "pred_size": 20},
            },
            "trajectory": {"auc_coverage": {"file": 1.0, "symbol": 0.5, "span": 0.5, "line": 0.5}},
        }
    ]
    agg = aggregate_official_eval(rows, {"id1": {"language": "python", "source": "Verified"}})
    assert agg["num_valid"] == 1 and agg["num_errors"] == 0
    assert agg["file"]["macro_coverage"] == 1.0 and agg["file"]["micro_precision"] == 0.5
    assert agg["line"]["macro_f1"] == 0.5 and agg["line"]["auc_coverage"] == 0.5


def test_swebench_live_patch_parsing_and_scoring() -> None:
    patch = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/src/new.py b/src/new.py\n--- /dev/null\n+++ b/src/new.py\n@@ -0,0 +1 @@\n+z\n"
    )
    all_f, created = gold_files_from_patch(patch)
    assert all_f == ["src/a.py", "src/new.py"] and created == ["src/new.py"]

    sc = score(["src/a.py"], ["src/a.py", "src/other.py"], ["src/a.py", "src/b.py"])
    assert sc["acc@1"] is True and sc["all_acc@1"] is False and sc["recall"] == 0.5 and sc["precision"] == 1.0
    sm = summarize(
        [{"instance_id": "1", "arm": "bm25", **sc, "latency_s": 0.1, "cost_usd": 0.0, "files_total": 10, "error": None}],
        ["bm25"],
    )
    assert sm["bm25"]["acc@1"] == 1.0 and sm["bm25"]["multi_file_subset"]["n"] == 1


def test_submission_harnesses_compliance_and_config(tmp_path: Path) -> None:
    live_sub = _load("zg_live_sub", "scripts/run_swebench_live_submission.py")
    inst = {
        "instance_id": "org__repo-123",
        "repo": "org/repo",
        "problem_statement": "Crash when parsing empty config",
        "hints_text": "SECRET_HINT_THAT_MUST_NEVER_APPEAR_IN_AGENT_PROMPT_123456",
        "test_patch": "diff --git a/tests/test_secret.py b/tests/test_secret.py\n+assert True",
    }
    prompt = live_sub.build_compliant_user_prompt(inst)
    assert live_sub.verify_prompt_compliance(inst, prompt) == []
    leaked = live_sub.verify_prompt_compliance(inst, prompt + "\n" + inst["hints_text"])
    assert any("hints_text" in x for x in leaked)

    traj = live_sub.serialize_sweagent_trajectory("org__repo-123", "zerogrep", "diff ...", [{"thought": "t", "action": "a", "observation": "o"}])
    assert traj["info"]["submission"] == "diff ..." and len(traj["trajectory"]) == 1

    cb_agent = _load("zg_cb_agent", "submissions/contextbench/run_full_agent.py")
    out_yaml = cb_agent.build_zerogrep_config(out_yaml=tmp_path / "cfg.yaml")
    assert "ZeroGrep Two-Model Repo Memory" in out_yaml.read_text(encoding="utf-8")


def test_renderer_and_dashboard_handle_swebench_live_and_official_cb(tmp_path: Path) -> None:
    import json
    import re

    rt = _load("zg_rt_new", "scripts/render_readme_tables.py")
    bd = _load("zg_bd_new", "dashboard/build_dashboard.py")

    results = tmp_path / "results"
    results.mkdir()
    live_arm = {
        "n": 300,
        "acc@1": 0.84,
        "acc@3": 0.91,
        "acc@5": 0.94,
        "acc@10": 0.96,
        "mrr@10": 0.88,
        "recall": 0.72,
        "precision": 0.68,
        "f1": 0.65,
        "median_latency_s": 18.2,
        "mean_cost_usd": 0.025,
        "gold_files_indexable": 0.97,
        "fell_back": 5,
        "single_file_subset": {"n": 117, "acc@1": 0.89},
    }
    (results / "public_swebench_live.json").write_text(
        json.dumps(
            {
                "status": "measured",
                "mode": "lite",
                "config": {
                    "instances": 300,
                    "distinct_repos": 70,
                    "created_at_min": "2024-10-01T00:00:00",
                    "created_at_max": "2025-03-30T00:00:00",
                    "single_file_issues": 117,
                    "multi_file_issues": 183,
                },
                "summary": {"bm25": live_arm | {"acc@1": 0.35}, "zerogrep_locate": live_arm, "zerogrep_precise": live_arm | {"acc@1": 0.87}},
                "runs": [{"instance_id": "STRIP_ME_ROW"}],
            }
        )
    )
    gran = {
        "macro_coverage": 0.61,
        "macro_precision": 0.72,
        "macro_f1": 0.62,
        "macro_f1_ci95": [0.59, 0.65],
        "micro_coverage": 0.58,
        "micro_precision": 0.70,
        "micro_f1": 0.63,
        "auc_coverage": 0.55,
    }
    (results / "public_contextbench_official.json").write_text(
        json.dumps(
            {
                "status": "measured",
                "mode": "test",
                "summary": {"num_valid": 500, "num_errors": 0, "file": gran, "symbol": gran, "span": gran, "line": gran},
                "span_extraction": {
                    "grounding": {"total_raw": 1200, "exact": 1180, "shifted": 20, "stripped": 0, "grounding_rate": 1.0},
                    "median_span_latency_s": 8.4,
                    "mean_span_cost_usd": 0.0012,
                    "mean_pipeline_cost_usd": 0.0283,
                    "fell_back": 0,
                },
            }
        )
    )

    loaded = rt.load_results(results)
    blocks = rt.render_blocks(loaded)
    assert "SWE-bench-Live (uncontaminated, `lite` split)" in blocks["PUB"]
    assert "2024-10-01 to 2025-03-30" in blocks["PUB"]
    assert "Official `EuniAI/ContextBench` Evaluator" in blocks["PUB"]
    assert "0.620 [0.590–0.650]" in blocks["PUB"]

    html = bd.build(results, tmp_path / "index.html").read_text(encoding="utf-8")
    assert "STRIP_ME_ROW" not in html
    data = json.loads(re.search(r'<script type="application/json" id="zg-data">(.*?)</script>', html, re.S).group(1))
    assert data["public_swe_live"]["summary"]["zerogrep_precise"]["acc@1"] == 0.87
    assert data["public_cb_official"]["summary"]["span"]["macro_f1"] == 0.62
