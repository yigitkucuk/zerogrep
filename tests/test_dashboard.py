"""Tests for dashboard/build_dashboard.py and scripts/render_readme_tables.py.

All result data here is SYNTHETIC and written only under pytest's tmp_path; nothing touches the
repository's results/ or docs/ directories.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bd = _load("zg_build_dashboard", "dashboard/build_dashboard.py")
rt = _load("zg_render_readme_tables", "scripts/render_readme_tables.py")

XSS = "SYNTHETIC </script><script>alert(1)</script> <!-- x"
DATA_RE = re.compile(r'<script type="application/json" id="zg-data">(.*?)</script>', re.S)


def _envelope(pillar: int, status: str = "measured") -> dict[str, Any]:
    return {
        "pillar": pillar, "status": status, "mode": "quick", "generated_at": "2026-01-01T00:00:00Z",
        "zerogrep_version": "0.0.0-synthetic",
        "corpus": {"repos": [{"name": "synthetic-repo", "ref": "v0", "commit": "0" * 40}],
                   "base_sha256": "f" * 64, "base_tokens_est": 1234, "token_multiplier": 1.0},
    }


def write_synthetic(results: Path, *, unverified: int = 0) -> Path:
    """Write a minimal, clearly synthetic result set (all three pillars + two traces)."""
    (results / "traces").mkdir(parents=True, exist_ok=True)
    p1 = _envelope(1) | {
        "edits": [{"k": 1, "files": ["pkg/a.py"], "position": "early", "description": "synthetic edit"}],
        "turns": [
            {"k": 1, "method": "naive_repack", "question": XSS, "expected": "e", "answer": "a", "correct": False,
             "cache_hit_pct": 11.1, "ttft_s": 9.0, "total_s": 10.0, "cost_usd": 0.5},
            {"k": 1, "method": "diff_tail", "question": XSS, "expected": "e", "answer": "e", "correct": True,
             "cache_hit_pct": 97.3, "ttft_s": 1.0, "total_s": 2.0, "cost_usd": 0.04},
        ],
        "summary": {
            "naive_repack": {"n": 7, "mean_cache_hit_pct": 11.11, "mean_ttft_s": 9.04, "mean_total_s": 10.0,
                             "total_cost_usd": 3.5, "correct": 2, "edit_awareness_accuracy": 0.2857},
            "diff_tail": {"n": 7, "mean_cache_hit_pct": 97.34, "mean_ttft_s": 1.23, "mean_total_s": 2.0,
                          "total_cost_usd": 0.0421, "correct": 7, "edit_awareness_accuracy": 1.0},
            "cost_reduction_x": 83.14, "prefix_sha_identical_all_turns": True,
        },
    }
    arm2 = {"n_pr": 3, "n_control": 1,
            "file_recall": {"mean": 0.8761, "ci95": [0.7012, 0.9533]},
            "full_set_recall": {"mean": 0.6667, "ci95": [0.3, 0.9]},
            "zero_keyword_file_recall": {"mean": 0.5, "ci95": [0.1, 0.9], "n": 2},
            "citation_precision": {"mean": 0.9876, "ci95": [0.95, 1.0]},
            "abstention_accuracy_raw": 0.5, "abstention_accuracy_gated": 0.75,
            "mean_cached_pct": 93.2, "mean_latency_s": 4.56, "mean_cost_usd": 0.0123}
    p2 = _envelope(2) | {
        "items": [{"id": "pr01", "kind": "pr", "subject": XSS, "gt_files": ["pkg/a.py"], "zero_keyword_files": []}],
        "results": [{"item_id": "pr01", "arm": "zerogrep", "hits": ["pkg/a.py"], "error": None}],
        "summary": {"zerogrep": arm2, "rg_agent": arm2 | {"file_recall": {"mean": 0.4321, "ci95": [0.2, 0.6]}}},
    }
    arm3 = {"n": 3, "pass_at_1": 0.3333, "mean_read_tool_calls": 21.7, "bookkeeping_step_pct": 81.2,
            "retrieval_inclusive_step_pct": 82.0, "mean_total_turns": 15.0, "mean_wall_clock_s": 120.5,
            "executor_tokens_used": 1234567, "savant_cached_pct": None, "total_cost_usd": 0.75,
            "modeled_sonnet_cost_usd": 1.5, "unverified_citations_delivered": 0}
    p3 = _envelope(3) | {
        "executor": {"provider": "anthropic", "model": "synthetic-executor", "modeled_model": "claude-sonnet-5-5"},
        "tasks": [{"id": "h01", "kind": "historical", "title": XSS}],
        "runs": [{"task_id": "h01", "arm": "A", "passed": False, "tool_calls": 9},
                 {"task_id": "h01", "arm": "C", "passed": True, "tool_calls": 3,
                  "route_decisions": [{"route": "local_rg", "confidence": 0.9}]}],
        "summary": {"A": arm3, "B": arm3 | {"pass_at_1": 0.6667},
                    "C": arm3 | {"pass_at_1": 1.0, "mean_read_tool_calls": 4.2, "savant_cached_pct": 96.1,
                                 "unverified_citations_delivered": unverified},
                    "read_call_reduction_pct_C_vs_A": 80.65},
    }
    for name, data in (("pillar1_diff_tail.json", p1), ("pillar2_pr_localization.json", p2),
                       ("pillar3_live_agent.json", p3)):
        (results / name).write_text(json.dumps(data))
    for arm, passed in (("A", False), ("C", True)):
        trace = {"task_id": "h01", "arm": arm, "title": XSS,
                 "events": [{"t": 0.5, "turn": 1, "type": "tool_call", "tool": "rg", "category": "BOOKKEEPING",
                             "summary": XSS, "cost_usd_cum": 0.01, "cache_hit_pct": None}],
                 "final": {"passed": passed, "f2p_pass": passed, "p2p_pass": True, "wall_clock_s": 1.0,
                           "total_cost_usd": 0.01}}
        (results / "traces" / f"h01__{arm}.json").write_text(json.dumps(trace))
    return results


def _embedded(html: str) -> dict[str, Any]:
    m = DATA_RE.search(html)
    assert m, "embedded data block missing"
    return json.loads(m.group(1))


# --------------------------------------------------------------------------- dashboard


def test_build_writes_one_self_contained_html(tmp_path: Path) -> None:
    results = write_synthetic(tmp_path / "results")
    site = tmp_path / "site"
    out = bd.build(results, site / "index.html")
    assert out == site / "index.html" and out.is_file()
    assert [p.name for p in site.iterdir()] == ["index.html"]
    html = out.read_text(encoding="utf-8")

    # No external resources: no remote src/href on resource tags, no CSS imports/urls, no fonts.
    assert not re.search(r"<(script|link|img|iframe|source|video|audio|embed|object)\b[^>]*\b(src|href|data)\s*=\s*[\"']?\s*(https?:)?//", html, re.I)
    assert not re.search(r"<script\b[^>]*\bsrc\s*=", html, re.I)
    assert "@import" not in html and not re.search(r"url\(\s*[\"']?\s*(https?:)?//", html, re.I)
    for tag in re.findall(r"<link\b[^>]*>", html, re.I):
        assert 'href="data:' in tag

    data = _embedded(html)
    assert data["pillar3"]["summary"]["read_call_reduction_pct_C_vs_A"] == 80.65
    assert data["pillar1"]["summary"]["diff_tail"]["mean_cache_hit_pct"] == 97.34
    assert set(data["traces"]) == {"h01__A", "h01__C"}
    assert data["load_errors"] == []
    # '</script>' inside a string field is escaped in the page but round-trips through JSON.parse.
    assert "</script><script>alert(1)" not in html
    assert "<\\/script>" in html
    assert data["pillar2"]["items"][0]["subject"] == XSS
    assert data["traces"]["h01__C"]["events"][0]["summary"] == XSS


def test_build_with_empty_results_shows_not_measured(tmp_path: Path) -> None:
    empty = tmp_path / "results"
    empty.mkdir()
    out = bd.build(empty, tmp_path / "index.html")
    html = out.read_text(encoding="utf-8")
    assert "Not yet measured" in html and "make bench-p3" in html
    data = _embedded(html)
    assert data["pillar1"] is None and data["pillar2"] is None and data["pillar3"] is None
    assert data["traces"] == {}


def test_build_missing_results_dir_does_not_crash(tmp_path: Path) -> None:
    out = bd.build(tmp_path / "does-not-exist", tmp_path / "out" / "index.html")
    assert _embedded(out.read_text(encoding="utf-8"))["pillar3"] is None


def test_load_results_tolerates_malformed_files_and_nan(tmp_path: Path) -> None:
    results = tmp_path / "results"
    (results / "traces").mkdir(parents=True)
    (results / "pillar1_diff_tail.json").write_text("{not json")
    (results / "pillar2_pr_localization.json").write_text("[1, 2]")
    (results / "pillar3_live_agent.json").write_text('{"pillar": 3, "summary": {"A": {"pass_at_1": NaN}}}')
    (results / "traces" / "t9__C.json").write_text('{"events": []}')
    data = bd.load_results(results)
    assert data["pillar1"] is None and data["pillar2"] is None
    assert data["pillar3"]["summary"]["A"]["pass_at_1"] is None  # NaN -> null, never a number
    assert data["traces"]["t9__C"]["task_id"] == "t9" and data["traces"]["t9__C"]["arm"] == "C"
    assert len(data["load_errors"]) == 2
    out = bd.build(results, tmp_path / "index.html")  # still builds
    assert _embedded(out.read_text(encoding="utf-8"))["pillar3"]["pillar"] == 3


def test_embed_json_escapes_script_breakouts() -> None:
    text = bd.embed_json({"s": "a</script>b<!--c</SCRIPT>"})
    assert "</" not in text and "<!--" not in text
    assert json.loads(text) == {"s": "a</script>b<!--c</SCRIPT>"}


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_dashboard_javascript_parses(tmp_path: Path) -> None:
    html = bd.build(tmp_path / "none", tmp_path / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    js = tmp_path / "dashboard.js"
    js.write_text(scripts[0], encoding="utf-8")
    proc = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------- README / launch renderer


def test_render_blocks_uses_the_synthetic_numbers(tmp_path: Path) -> None:
    blocks = rt.render_blocks(rt.load_results(write_synthetic(tmp_path / "results")))
    assert set(blocks) == {"HERO", "P1", "P2", "P3", "P4", "P5", "V2", "PUB", "ROUTER", "LAUNCH", *rt.PUBLIC_BLOCKS}
    assert all("not yet measured" in blocks[k] for k in rt.PUBLIC_BLOCKS)  # no file, no number
    assert "not yet measured" in blocks["PUB"] and "Not yet measured" in blocks["ROUTER"]  # no file, no number

    hero = blocks["HERO"]
    assert "80.7%" in hero          # read_call_reduction_pct_C_vs_A = 80.65 (half-up like JS toFixed)
    assert "97.34%" in hero          # diff_tail mean_cache_hit_pct
    assert "C 100.0% vs A 33.3% vs B 66.7%" in hero
    assert "98.8%" in hero and "0 unverified citations delivered" in hero

    p1 = blocks["P1"]
    assert "| Naive repack | 11.11% | 9.04 | 10.00 | $3.50 | 28.6% (2/7) |" in p1
    assert "97.34%" in p1 and "$0.0421" in p1 and "7-edit cost ($)" in p1
    assert "Cost reduction: 83.1×" in p1
    assert "Prefix SHA identical on all turns: yes" in p1

    p2 = blocks["P2"]
    assert "87.6% [70.1%–95.3%]" in p2 and "43.2%" in p2
    assert "50.0% → 75.0%" in p2 and "$0.0123" in p2 and "(n=2)" in p2
    assert "| 64K RAG |" not in p2  # arm absent from summary -> not invented

    p3 = blocks["P3"]
    assert "Read-call reduction vs A: C 80.7%" in p3
    assert "synthetic-executor" in p3 and "anthropic" in p3
    assert "1,234,567" in p3 and "96.1%" in p3
    assert "| A · Standard | 33.3% |" in p3

    launch = blocks["LAUNCH"]
    assert "@subquadratic #BuiltWithSavant #contest" in launch
    assert rt.REPO_URL in launch and "_URL>" not in launch  # the real link, no placeholder left


def test_zero_unverified_claim_only_when_zero(tmp_path: Path) -> None:
    blocks = rt.render_blocks(rt.load_results(write_synthetic(tmp_path / "results", unverified=2)))
    assert "0 unverified citations delivered" not in blocks["HERO"]
    assert "2 unverified citations delivered" in blocks["HERO"]
    assert "0 unverified citations delivered" not in blocks["LAUNCH"]


def test_p1_offline_only_renders_offline_table(tmp_path: Path) -> None:
    p1 = _envelope(1, status="offline_only") | {
        "offline_prefix_analysis": {
            "naive_repack": [{"k": 1, "max_cacheable_pct": 12.5}, {"k": 2, "max_cacheable_pct": 3.25}],
            "diff_tail": [{"k": 1, "max_cacheable_pct": 99.98}],
        },
        # Placeholder zeros in an offline-only file must never be shown as live measurements.
        "summary": {"diff_tail": {"mean_cache_hit_pct": 0}, "naive_repack": {"mean_cache_hit_pct": 0}},
    }
    blocks = rt.render_blocks({"pillar1": p1, "pillar2": None, "pillar3": None})
    out = blocks["P1"]
    assert "Offline prefix-stability analysis (local tokenizer, no API calls)" in out
    assert "| 1 | 12.50% | 99.98% |" in out and "| 2 | 3.25% | — |" in out
    assert "Live numbers not yet measured — run `make bench-p1`" in out
    assert "Mean cache hit" not in out
    assert blocks["HERO"] == rt.NOT_RUN_HERO


def test_inject_replaces_only_between_markers_and_is_idempotent() -> None:
    text = (
        "# Title\nkeep me\n"
        "<!-- ZG:HERO:START -->\nold hero\n<!-- ZG:HERO:END -->\n"
        "middle text\n"
        "<!-- ZG:P1:START --><!-- ZG:P1:END -->\n"
        "<!-- ZG:P2:START -->\nunterminated block stays\n"
        "tail text\n"
    )
    blocks = {"HERO": "new hero", "P1": "| a |\n| --- |", "P2": "SHOULD NOT APPEAR", "P3": "absent"}
    once = rt.inject(text, blocks)
    assert once.startswith("# Title\nkeep me\n")
    assert "<!-- ZG:HERO:START -->\nnew hero\n<!-- ZG:HERO:END -->" in once
    assert "<!-- ZG:P1:START -->\n| a |\n| --- |\n<!-- ZG:P1:END -->" in once
    assert "old hero" not in once
    assert "middle text\n" in once and once.endswith("unterminated block stays\ntail text\n")
    assert "SHOULD NOT APPEAR" not in once and "absent" not in once
    assert rt.inject(once, blocks) == once
    assert rt.inject(text, {}) == text


def test_empty_results_render_not_measured_without_numbers() -> None:
    for results in ({}, {"pillar1": None, "pillar2": None, "pillar3": None}):
        blocks = rt.render_blocks(results)
        assert blocks["HERO"] == "_Benchmarks not yet run — see Reproduce Everything._"
        assert blocks["LAUNCH"] == "_Launch copy is generated after `make bench` — no numbers are invented._"
        for name in ("P1", "P2", "P3", "P4", "P5", "V2"):
            assert "Not yet measured" in blocks[name]
        for name, body in blocks.items():
            stripped = re.sub(r"bench-p[12345]", "", body)
            assert not re.search(r"\d", stripped), f"{name} contains a digit: {body!r}"


def test_tweet_and_thread_fit_280_chars(tmp_path: Path) -> None:
    launch = rt.render_blocks(rt.load_results(write_synthetic(tmp_path / "results")))["LAUNCH"]
    tweets = re.findall(r"```text\n(.*?)\n```", launch, re.S)
    assert len(tweets) == 6  # 1 standalone tweet + 5-tweet thread
    for tweet in tweets:
        assert len(tweet) <= 280 and rt.tweet_length(tweet) <= 280, tweet
    assert "@subquadratic #BuiltWithSavant #contest" in tweets[0] and rt.REPO_URL in tweets[0]
    assert rt.tweet_length(rt.REPO_URL) == 23 and rt.tweet_length("see " + rt.REPO_URL + " now") == 4 + 23 + 4
    assert "80.7%" in tweets[4]  # read-tool reduction lives in tweet 4/5 (live agent)
    assert [t[:3] for t in tweets[1:]] == ["1/5", "2/5", "3/5", "4/5", "5/5"]

    # Even absurdly long values must be trimmed to fit, keeping links and tags.
    head = "x" * 400
    fitted = rt.fit_tweet(head, ["clause " * 30, "another"], rt.REPO_URL + " " + rt.TAGS)
    assert rt.tweet_length(fitted) <= 280 and fitted.endswith(rt.TAGS) and rt.REPO_URL in fitted


def test_cli_updates_files_in_place(tmp_path: Path) -> None:
    results = write_synthetic(tmp_path / "results")
    readme = tmp_path / "README.md"
    launch = tmp_path / "LAUNCH_POST.md"
    notes = tmp_path / "BENCHMARK_NOTES.md"
    readme.write_text("intro\n<!-- ZG:P3:START -->\n<!-- ZG:P3:END -->\n<!-- ZG:LAUNCH:START -->\n<!-- ZG:LAUNCH:END -->\n")
    launch.write_text("<!-- ZG:LAUNCH:START -->\nold\n<!-- ZG:LAUNCH:END -->\n")
    notes.write_text("notes\n<!-- ZG:P4:START -->\nold\n<!-- ZG:P4:END -->\n")
    assert rt.main(["--results", str(results), "--readme", str(readme), "--launch", str(launch),
                    "--notes", str(notes)]) == 0
    r = readme.read_text()
    assert "Read-call reduction vs A: C 80.7%" in r
    assert "<!-- ZG:LAUNCH:START -->\n<!-- ZG:LAUNCH:END -->" in r  # LAUNCH is LAUNCH_POST.md only
    assert "#BuiltWithSavant" in launch.read_text()
    assert "Not yet measured" in notes.read_text()
    # Missing target files are skipped, not created.
    assert rt.main(["--results", str(results), "--readme", str(tmp_path / "nope.md"), "--launch",
                    str(tmp_path / "nope2.md"), "--notes", str(tmp_path / "nope3.md")]) == 0
    assert not (tmp_path / "nope.md").exists() and not (tmp_path / "nope3.md").exists()


def test_offline_p2_p3_render_dataset_and_task_set_without_live_numbers() -> None:
    p2 = _envelope(2, status="offline_only") | {
        "summary": {"zerogrep": {"file_recall": {"mean": 0.99}}},  # must never be shown for offline_only
        "items": [{"id": "pr01", "kind": "pr", "zero_keyword_files": ["a.py", "b.py"]},
                  {"id": "ctl1", "kind": "control", "zero_keyword_files": []}],
    }
    p3 = _envelope(3, status="offline_only") | {
        "summary": {},
        "tasks": [{"id": "h01", "kind": "historical", "title": "🐛 Fix a | b thing (#123)", "commit": "abcdef1234",
                   "n_f2p": 3, "n_p2p": 3327}],
    }
    blocks = rt.render_blocks({"pillar1": None, "pillar2": p2, "pillar3": p3})
    assert "1 held-out PRs + 1 controls (2 zero-keyword ground-truth files)" in blocks["P2"]
    assert "99" not in blocks["P2"]
    assert "| h01 | historical | `abcdef123` Fix a \\| b thing | 3 | 3,327 |" in blocks["P3"]
    assert "Agent runs not yet measured" in blocks["P3"]


def test_public_and_router_blocks_render_only_what_the_result_files_hold() -> None:
    acc = {"acc@1": 0.8, "acc@3": 0.9, "acc@5": 0.95, "acc@10": 1.0}
    swe = {"status": "measured", "mode": "test", "config": {"candidate_rule": "every .py file"},
           "summary": {"bm25": {"n": 300, **acc, "mrr@10": 0.5, "median_latency_s": 0.002, "mean_cost_usd": 0.0},
                       "zerogrep_locate": {"n": 300, **acc, "mrr@10": 0.88, "median_latency_s": 5.04,
                                           "mean_cost_usd": 0.0181, "errors": 0,
                                           "patch_edits_existing_function": {"n": 274, **acc}},
                       "zerogrep_routed": {"n": 300, **acc, "mrr@10": 0.88, "median_latency_s": 5.3,
                                           "mean_cost_usd": 0.0181, "routed_to_locate": 0.99}}}
    cb = {"status": "partial", "mode": "test", "config": {"limit": 200, "sweep_max_files": 1500},
          "summary": {"zerogrep_locate": {"n": 200, "recall": 0.6123, "precision": 0.5, "f1": 0.51, "recall@10": 0.8,
                                          "hit@1": 0.7, "mean_returned_files": 3.4, "median_latency_s": 7.0,
                                          "mean_cost_usd": 0.03, "mean_gold_files": 3.5, "gold_files_indexable": 0.97,
                                          "median_files_in_repo": 1500, "gated_tasks": 40, "errors": 2,
                                          "by_language": {"go": {"n": 20, "recall": 0.5, "precision": 0.4, "f1": 0.41}}}}}
    router = {"status": "measured", "mode": "test",
              "summary": {"n": 96, "accuracy": 0.9583, "accuracy_real_queries": 0.97, "n_real_queries": 67,
                          "no_model_call": 9, "median_latency_s": 0.25, "usd_per_model_decision": 0.00002,
                          "by_label": {"locate": {"n": 48, "accuracy": 0.9583}, "sweep": {"n": 19, "accuracy": 1.0}},
                          "by_source": {"pillar4": {"n": 18, "accuracy": 1.0}},
                          "confusion": {"locate": {"locate": 46, "sweep": 2}, "sweep": {"sweep": 19}}}}
    blocks = rt.render_blocks({"public_swe": swe, "public_cb": cb, "router": router})
    pub = blocks["PUB"]
    assert "all 300 test issues" in pub and "| 80.0% | 90.0% | 95.0% | 100.0% | 0.880 | 5.0 | $0.0181 |" in pub
    assert "| 274 | 80.0% |" in pub and "the router sent 99.0% of the issues to `locate`" in pub
    assert "the first 200 of 500 tasks" in pub and "| 0.612 | 0.500 | 0.510 |" in pub and "| go | 20 |" in pub
    assert "failed runs, counted as misses: 2" in pub and "status: partial" in pub
    assert "| `locate` | 48 | 95.8% | 2 → `sweep` |" in blocks["ROUTER"] and "9 were decided with no model call" in blocks["ROUTER"]


def test_dashboard_embeds_public_benchmark_summaries_without_their_per_task_rows(tmp_path: Path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    (results / "public_swebench_lite.json").write_text(json.dumps(
        {"status": "measured", "summary": {"bm25": {"n": 1, "acc@1": 1.0}}, "runs": [{"ranked": ["PER_TASK_ROW"]}]}))
    html = bd.build(results, tmp_path / "index.html").read_text()
    data = json.loads(DATA_RE.search(html).group(1))
    assert data["public_swe"]["summary"]["bm25"]["n"] == 1 and "runs" not in data["public_swe"]
    assert "PER_TASK_ROW" not in html and "renderPub" in html and 'data-tab="pub"' in html


def test_hero_tweet_and_thread_lead_with_the_same_model_long_context_comparison() -> None:
    def arm(recall: float, zk: float) -> dict[str, Any]:
        return {"file_recall": {"mean": recall}, "zero_keyword_file_recall": {"mean": zk}, "n_pr": 20,
                "citation_precision": {"mean": 1.0}, "mean_latency_s": 30.0}
    p2 = {"pillar": 2, "status": "measured", "mode": "full",
          "summary": {"zerogrep": arm(0.74, 0.71), "rag_64k": arm(0.63, 0.54), "embed_rag": arm(0.39, 0.39),
                      "repomap_agent": arm(0.64, 0.59)}}
    m = rt._metrics({"pillar2": p2})  # noqa: SLF001
    assert m["recall_rag"] == 0.63 and m["zk_recall_rag"] == 0.54 and m["recall_embed"] == 0.39
    hero = rt.render_hero(m)
    assert hero.startswith("- **Whole stack vs 64K, same model (Pillar 2, 2.5M tokens, 20 held-out FastAPI PRs):**")
    assert "**74.0%** of the files each held-out PR touched vs **63.0%** for the same model given 64K tokens" in hero
    assert "(39.0% with 64K embedding RAG)" in hero and "**71.0%** vs 54.0% on files that share no keyword" in hero
    tweet = rt._launch_tweet(m)  # noqa: SLF001
    assert "- finds 74.0% of PR files vs 63.0% with 64K RAG, same model" in tweet and len(tweet) <= 280
    first = rt._launch_thread(m)[0]  # noqa: SLF001
    assert first.startswith("1/5 Why one 2.5M-token request") and "74.0% vs 63.0% of the files found" in first


def test_public_rivals_only_surfaces_completed_arms() -> None:
    rivals = {
        "status": "partial",
        "summary": {
            "multilingual": {
                "zerogrep_precise": {"n": 300, "expected": 300, "acc@1": 0.91, "acc@5": 0.98, "acc@10": 0.987, "mrr@10": 0.94, "f1": 0.729, "median_latency_s": 35.6, "mean_cost_usd": 0.0207},
                "rg_agent": {"n": 300, "expected": 300, "acc@1": 0.89, "acc@5": 0.9767, "acc@10": 0.98, "mrr@10": 0.92, "f1": 0.6865, "median_latency_s": 31.1, "mean_cost_usd": 0.002},
                "rag_64k": {"n": 2, "expected": 300, "acc@1": 0.0, "acc@5": 0.0, "acc@10": 0.0, "mrr@10": 0.0, "f1": 0.0, "median_latency_s": 10.8, "mean_cost_usd": 0.0065},
            }
        },
    }
    done = rt._rivals_done(rivals, "multilingual")  # noqa: SLF001
    assert set(done) == {"zerogrep_precise", "rg_agent"}
    assert "rag_64k" not in done
    ml = {
        "status": "measured", "mode": "test",
        "config": {"dataset": "SWE-bench/SWE-bench_Multilingual", "instances": 300, "distinct_repos": 41, "languages": {"Go": 42}},
        "summary": {"zerogrep_locate": {"n": 300, "acc@1": 0.857, "acc@5": 0.977, "acc@10": 0.987, "mrr@10": 0.911, "recall": 0.889, "precision": 0.384, "f1": 0.499, "median_latency_s": 12.3, "mean_cost_usd": 0.0149}},
    }
    detail = rt.render_multilingual_detail(ml, rivals)
    assert "91.0%" in detail and "Savant 1.4 `rg` agent" in detail and "64K keyword RAG" not in detail

