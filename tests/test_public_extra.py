"""Offline unit tests for the SWE-bench Pro, LongBench v2 and SWE-Atlas QnA harnesses (no network, no API)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from benchmarks import public_longbench_code as lb
from benchmarks import public_swe_atlas_qna as atlas
from benchmarks import public_swebench_pro_loc as pro
from benchmarks.public_repo_io import is_test_path, slug


class _Counter:
    """A token counter that charges one token per four characters."""

    multiplier = 1.0

    def count(self, text: str) -> int:
        return len(text) // 4


# ---------------------------------------------------------------------------------------------- repo plumbing
def test_slug_and_test_paths() -> None:
    assert slug("https://github.com/grafana/k6.git") == "grafana__k6"
    assert slug("drakkan/sftpgo") == "drakkan__sftpgo"
    for path in ("tests/test_api.py", "pkg/engine/engine_test.go", "src/app/__tests__/a.ts", "web/a.spec.js",
                 "conftest.py", "lib/FooTest.java"):
        assert is_test_path(path), path
    for path in ("src/app/main.py", "pkg/engine/engine.go", "docs/testing.md", "contest/app.py"):
        assert not is_test_path(path), path


# ------------------------------------------------------------------------------------------------ SWE-bench Pro
PATCH = """\
diff --git a/pkg/a.go b/pkg/a.go
--- a/pkg/a.go
+++ b/pkg/a.go
@@ -1 +1 @@
-x
+y
diff --git a/pkg/new.go b/pkg/new.go
new file mode 100644
--- /dev/null
+++ b/pkg/new.go
@@ -0,0 +1 @@
+z
"""


def test_pro_gold_files_include_created_ones() -> None:
    gold, created = pro.gold_files_from_patch(PATCH)
    assert gold == ["pkg/a.go", "pkg/new.go"] and created == ["pkg/new.go"]
    assert pro.gold_files_from_patch("") == ([], [])


def test_pro_score_counts_a_created_file_as_missed() -> None:
    s = pro.score(["pkg/a.go", "pkg/b.go"], ["pkg/a.go", "pkg/b.go", "pkg/c.go"], ["pkg/a.go", "pkg/new.go"], ["pkg/new.go"])
    assert s["recall"] == 0.5 and s["precision"] == 0.5 and s["f1"] == 0.5
    assert s["recall_existing"] == 1.0  # the one gold file that exists at base_commit was returned
    assert s["acc@1"] is True and s["first_rank"] == 1
    assert s["all_acc@10"] is False and s["all_rank"] is None  # a file the patch creates cannot be ranked
    miss = pro.score(["x.go"], ["x.go"], ["pkg/a.go"], [])
    assert miss["f1"] == 0.0 and miss["acc@10"] is False and miss["rr"] == 0.0


def test_pro_task_text_has_two_input_levels() -> None:
    item = {"repo": "o/r", "problem_statement": "Login fails", "requirements": "Edit auth/session.go",
            "interface": "func Login()"}
    statement, full = pro.task_text(item, "statement"), pro.task_text(item, "full")
    assert "Login fails" in statement and "auth/session.go" not in statement
    assert "Login fails" in full and "auth/session.go" in full and "func Login()" in full


# ---------------------------------------------------------------------------------------------------- LongBench
def test_longbench_segments_cover_every_line_once() -> None:
    lb._self_check()
    assert lb.segment("one line")[0] == (1, 1, "one line")


def test_longbench_cut_by_rank_keeps_the_best_segments_in_order() -> None:
    segs = [(1, 1, "a" * 400), (2, 2, "b" * 400), (3, 3, "c" * 400), (4, 4, "d" * 400)]
    counter = _Counter()
    whole, cut, kept = lb.cut_by_rank(segs, [[0, 1.0], [1, 0.9], [2, 0.8], [3, 0.7]], counter, 10_000)
    assert not cut and kept == 4 and whole == "\n".join(s[2] for s in segs)
    text, cut, kept = lb.cut_by_rank(segs, [[3, 1.0], [0, 0.9], [1, 0.2], [2, 0.1]], counter, 290)
    assert cut and 1 <= kept < 4
    assert "d" * 400 in text and "c" * 400 not in text  # the best-ranked segment stays, the worst goes
    assert text.index("lines not shown") >= 0 and counter.count(text) <= 290
    if "a" * 400 in text:
        assert text.index("a" * 400) < text.index("d" * 400)  # original order


def test_longbench_mcnemar_and_summary() -> None:
    assert lb.mcnemar_exact(0, 0) is None
    assert lb.mcnemar_exact(0, 5) == 0.0625 and lb.mcnemar_exact(3, 3) == 1.0

    def run(i: int, arm: str, correct: bool) -> dict:
        return {"_id": f"t{i}", "arm": arm, "difficulty": "hard" if i % 2 else "easy", "length": "long",
                "correct": correct, "doc_cut": False, "latency_s": 1.0, "cost_usd": 0.01,
                "usage": {"prompt_tokens": 100, "cached_tokens": 0}, "focus": [1, 2], "snap_cost_usd": 0.001,
                "snap_latency_s": 0.5}

    runs = [run(i, lb.ARMS[0], i < 2) for i in range(4)] + [run(i, lb.ARMS[1], i < 3) for i in range(4)]
    s = lb.summarize(runs, 4)
    assert s[lb.ARMS[0]]["accuracy"] == 0.5 and s[lb.ARMS[1]]["accuracy"] == 0.75
    assert s[lb.ARMS[0]]["complete"] and s[lb.ARMS[1]]["by_difficulty"]["easy"]["n"] == 2
    assert s["paired"] == {"n": 4, "both_correct": 2, "only_raw_savant": 0, "only_zerogrep_two_model": 1,
                           "neither": 1, "mcnemar_exact_p": 1.0}
    assert not lb.summarize(runs[:3], 4)[lb.ARMS[0]]["complete"]


# ---------------------------------------------------------------------------------------------------- SWE-Atlas
def test_atlas_judge_prompt_matches_the_published_config() -> None:
    assert "{problem_statement}" in atlas.JUDGE_USER_TEMPLATE and "{title}" in atlas.JUDGE_USER_TEMPLATE
    assert set(atlas.JUDGE_SCHEMA["required"]) == {"reason", "evidence", "verdict"}
    assert len(atlas.JUDGE_CONFIG_SHA256) == 64
    filled = atlas.JUDGE_USER_TEMPLATE.format(problem_statement="Q", model_answer="A", answer_date="2026-12-15",
                                              title=json.dumps('says "x"'))
    assert '"rubric_statement": "says \\"x\\""' in filled


def test_atlas_one_call_rates_every_criterion_and_reports_the_gaps(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []

    def fake_call(prompt: str, schema: dict) -> tuple[dict, dict]:
        sent.append((prompt, schema))
        return ({"ratings": [
            {"id": "c1", "reason": "r1", "evidence": ["q"], "verdict": "YES"},
            {"id": "c2", "reason": "r2", "evidence": [], "verdict": "maybe"},  # not a verdict
            {"id": "c4", "reason": "r4", "evidence": [], "verdict": "no"},
            {"id": "c4", "reason": "again", "evidence": [], "verdict": "YES"},  # rated twice: not trusted
            {"id": "c9", "reason": "never asked", "evidence": [], "verdict": "YES"}]},
            {"judge_models": ["m"], "judge_cost_usd": 0.4, "judge_latency_s": 1.0, "judge_attempts": 1,
             "judge_effort": atlas.JUDGE_EFFORT, "judge_model_requested": "m", "judge_call_id": "abc"})

    monkeypatch.setattr(atlas, "judge_call", fake_call)
    recs = atlas.judge_batch("Q {x}", "A {y}", "2026-12-15", ["says a", 'says "b"', "says c", "says d"])
    assert [r and r["verdict"] for r in recs] == ["YES", None, None, None]
    assert recs[0]["judge_mode"] == "batch" and recs[0]["batch_size"] == 4 and recs[0]["judge_cost_usd"] == 0.1
    assert recs[0]["judge_call_id"] == "abc" and recs[0]["framed"] is False
    prompt, schema = sent[0]
    assert schema is atlas.JUDGE_BATCH_SCHEMA and prompt.startswith("# Prompt\nQ {x}\n")
    assert "A {y}" in prompt and '"rubric_statement": "says \\"b\\""' in prompt and '"id": "c4"' in prompt
    assert atlas.JUDGE_FRAMING not in prompt
    # the system prompt stays the published one; the framing line is only ever put in front of a retry
    atlas.judge_batch("Q", "A", "2026-12-15", ["a", "b"], framed=True)
    assert sent[1][0].startswith(atlas.JUDGE_FRAMING + "\n\n# Prompt\nQ\n")


def test_atlas_single_call_keeps_the_published_template(monkeypatch) -> None:
    sent: list[str] = []

    def fake_call(prompt: str, schema: dict) -> tuple[dict, dict]:
        sent.append(prompt)
        assert schema is atlas.JUDGE_SCHEMA
        return {"reason": "r", "evidence": [], "verdict": "NO"}, {"judge_cost_usd": 0.08, "judge_call_id": "x"}

    monkeypatch.setattr(atlas, "judge_call", fake_call)
    rec = atlas.judge_once("Q", "A", "2026-12-15", "says a")
    assert rec["verdict"] == "NO" and rec["judge_mode"] == "single" and rec["batch_size"] == 1
    assert sent[0] == atlas.JUDGE_USER_TEMPLATE.format(problem_statement="Q", model_answer="A",
                                                       answer_date="2026-12-15", title=json.dumps("says a"))
    assert atlas.judge_once("Q", "A", "2026-12-15", "says a", framed=True)["framed"] is True
    assert sent[1] == atlas.JUDGE_FRAMING + "\n\n" + sent[0]


def test_atlas_verdicts_say_how_they_were_asked() -> None:
    first = atlas.judge_facts({"verdict": "YES", "judge_models": ["claude-opus-5-5"]})  # written before batching
    assert first == {"mode": "single", "effort": "high", "model": "claude-opus-5-5", "framed": False, "batch_size": 1}
    later = atlas.judge_facts({"verdict": "NO", "judge_models": ["claude-sonnet-5-5"], "judge_mode": "batch",
                               "judge_effort": "medium", "batch_size": 12, "framed": True})
    assert later == {"mode": "batch", "effort": "medium", "model": "claude-sonnet-5-5", "framed": True,
                     "batch_size": 12}
    assert atlas.JUDGE_LIMIT_WORDS.search("You've hit your limit · resets 3pm")
    assert atlas.JUDGE_LIMIT_WORDS.search("API Error: 429 rate_limit_error")
    assert not atlas.JUDGE_LIMIT_WORDS.search("the judge model declined to rate this criterion")
    assert atlas.judge_fingerprint() == "bfbfece67e"  # the checkpoint's key namespace must not move


def test_atlas_majority_and_gate_follow_scale_v11() -> None:
    assert atlas.majority(["YES"], 1) == "YES" and atlas.majority([], 1) is None
    assert atlas.majority(["YES", "NO"], 3) is None and atlas.majority(["NO", "YES", "NO"], 3) == "NO"

    def entry(met: bool | None, declined: bool = False) -> dict:
        return {"importance": "must have", "met": met, "judge_declined": declined}

    passed = atlas.rubrics_block([entry(True), entry(True)])
    assert passed["pass"] and passed["agg_score"] == 1.0 and passed["num_rubrics"] == 2
    short = atlas.rubrics_block([entry(True), entry(False)])
    assert not short["pass"] and short["agg_score"] == 0.5
    unrated = atlas.rubrics_block([entry(True), entry(None, declined=True), entry(None)])
    assert not unrated["pass"]  # an unrated must-have fails the task, as in verifier_report.rubrics_block
    assert unrated["num_unrated_must_have"] == 2 and unrated["num_judge_declined"] == 1
    assert unrated["num_not_judged_yet"] == 1 and unrated["agg_score"] == 1.0
    assert not atlas.rubrics_block([])["pass"]


def test_atlas_criteria_text_and_execution_heuristic() -> None:
    assert atlas.strip_number("1.3: Names the handler") == "Names the handler"
    assert atlas.statement_key("a  b\nc") == atlas.statement_key("a b c") != atlas.statement_key("a b d")
    assert atlas.EXECUTION_WORDS.search("Shows the log output of the running server during the attack")
    assert atlas.EXECUTION_WORDS.search("Reports the output observed when the script is executed")
    assert not atlas.EXECUTION_WORDS.search("Names the function that validates the token")


def test_atlas_citations_are_checked_against_the_commit() -> None:
    pack = SimpleNamespace(all_paths=["pkg/a.go", "docs/big.svg"], files={"pkg/a.go": "l1\nl2\nl3\n"})
    answer = "See pkg/a.go:1-3 and pkg/a.go:9, also docs/big.svg:2 and pkg/missing.go:4-5. Port 127.0.0.1:8080."
    c = atlas.check_citations(answer, pack)
    assert c["line_citations"] == 4 and c["path_exists"] == 3 and c["lines_in_range"] == 1
    assert c["unknown_paths"] == ["pkg/missing.go"]


def test_atlas_pack_rule_constants_are_in_the_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    before = atlas.answer_fingerprint()
    atlas.answer_fingerprint.cache_clear()
    monkeypatch.setattr(atlas, "PACK_BUDGET_TOKENS", atlas.PACK_BUDGET_TOKENS - 1)
    try:
        assert atlas.answer_fingerprint() != before
    finally:
        atlas.answer_fingerprint.cache_clear()


# ------------------------------------------------------------------------------- README / dashboard rendering
def _load_script(name: str, rel: str):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent.parent / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rt = _load_script("zg_render_readme_tables_extra", "scripts/render_readme_tables.py")
bd = _load_script("zg_build_dashboard_extra", "dashboard/build_dashboard.py")


def _acc(a1: float, a5: float, n: int, **more) -> dict:
    return {"n": n, "acc@1": a1, "acc@5": a5, "acc@10": a5, "mrr@10": 0.5, "recall": 0.5, "precision": 0.5, "f1": 0.5,
            "median_latency_s": 6.0, "mean_cost_usd": 0.01, **more}


def _synthetic_extra() -> dict:
    """SYNTHETIC result files for the five extra public benchmarks (shapes of the real ones, made-up values)."""
    pro_arms = {"bm25": _acc(0.2, 0.5, 40), "zerogrep_locate": _acc(0.8, 0.9, 40, mean_gold_files=3.0, gold_files_indexable=0.9),
                "zerogrep_precise": _acc(0.85, 0.9, 40, fell_back=1, by_language={"go": _acc(0.9, 1.0, 10)})}
    full = {k: {**v, "acc@1": min(1.0, v["acc@1"] + 0.1)} for k, v in pro_arms.items()}
    loc = {"n": 560, "all_acc@1": 0.6, "all_acc@5": 0.84, "all_acc@10": 0.9, "any_acc@1": 0.7, "any_acc@5": 0.95,
           "mrr@10": 0.8, "f1": 0.5, "median_latency_s": 5.0, "mean_cost_usd": 0.01,
           "by_category": {"Bug Report": {"n": 242, "all_acc@1": 0.6, "all_acc@5": 0.8, "all_acc@10": 0.9}}}
    env = {"status": "measured", "mode": "test", "generated_at": "2026-01-01T00:00:00Z"}
    return {
        "public_swe_pro": {**env, "config": {"config": "hard", "instances": 40, "distinct_repos": 9,
                                             "languages": {"go": 20, "python": 20}},
                           "summary": {"statement": pro_arms, "full": full}, "runs": [{"ranked": ["PER_TASK_ROW"]}]},
        "public_locbench": {**env, "config": {"dataset": "czlll/Loc-Bench_V1", "instances": 560, "distinct_repos": 165,
                                              "categories": {"Bug Report": 242}},
                            "summary": {"bm25": {**loc, "all_acc@5": 0.5}, "zerogrep_locate": loc},
                            "published_references": [{"method": "LocAgent", "model": "Claude-3.5-Sonnet", "acc@5": 0.8339,
                                                      "acc@10": 0.8607, "source": "arXiv 2503.09089 Table 7"}]},
        "public_multilingual": {**env, "config": {"dataset": "SWE-bench/SWE-bench_Multilingual", "instances": 300,
                                                  "distinct_repos": 41, "languages": {"Go": 42, "Rust": 43}},
                                "summary": {"bm25": _acc(0.1, 0.3, 300), "zerogrep_locate": _acc(0.7, 0.9, 300)}},
        "public_longbench": {**env, "config": {"questions": 50, "reasoning_effort": "low",
                                               "text_tokens_est": {"min": 26000, "max": 4900000}},
                             "summary": {"raw_savant": {"n": 50, "correct": 30, "accuracy": 0.6, "complete": True},
                                         "zerogrep_two_model": {"n": 50, "correct": 29, "accuracy": 0.58, "complete": True},
                                         "paired": {"n": 50, "both_correct": 27, "only_raw_savant": 3,
                                                    "only_zerogrep_two_model": 2, "neither": 18, "mcnemar_exact_p": 1.0}}},
        "public_atlas": {**env, "mode": "qna_aa", "config": {"dataset": "ArtificialAnalysis/SWE-Atlas-QnA-AA", "tasks": 124,
                                                             "repositories": 11},
                         "judge": {"requested_model": "claude-opus-5-5", "votes_per_criterion": 1,
                                   "models_reported_by_cli": ["claude-opus-5-5"],
                                   "how_verdicts_were_asked": {"verdicts": {"batch, effort medium, claude-opus-5-5": 1000,
                                                                            "single, effort high, claude-opus-5-5": 223}},
                                   "one_call_per_task_vs_one_call_per_criterion": {"criteria_compared": 223,
                                                                                   "same_verdict": 216}},
                         "summary": {"aa": {"n": 124, "resolved": 10, "resolve_rate": 0.0806, "criteria": 1306,
                                            "criteria_met": 800, "criterion_pass_rate": 0.62,
                                            "mean_task_criterion_pass_rate": 0.62, "tasks_one_criterion_short": 20,
                                            "tasks_with_criteria_the_judge_declined": 1, "criteria_the_judge_declined": 9}},
                         "tasks": [{"answer": "PER_TASK_ANSWER"}]},
    }


def test_readme_gets_one_row_per_measured_extra_benchmark() -> None:
    res = _synthetic_extra()
    blocks = rt.render_blocks(res)
    pub = blocks["PUB"]
    assert "**Five more public benchmarks**" in pub and "**80.0% → 90.0%** Snap only; `--precise` 85.0% → 95.0%" in pub
    assert "| Loc-Bench V1 (Python, 4 issue categories) | 560 |" in pub and "**84.0% / 90.0%** Snap only" in pub
    assert "best published 89.1% at 5 (LARGER tuned per repository), 89.8% at 10 (SweRank)" in pub
    assert "at top 1 LARGER tuned per repository's 77.1% is above ZeroGrep's 60.0%" in pub  # the shortfall is stated next to the lead
    assert "**70.0% / 90.0%** Snap only" in pub and "Savant 1.4 alone, same prompt: **60.0%**" in pub
    assert "10/124 resolved; 62.0% of criteria met" in pub and "not comparable: leaderboard agents run the code" in pub
    # the full tables go to docs/PUBLIC_BENCHMARKS.md, one block each
    assert "| go | 10 | 90.0% |" in blocks["PRO"] and "| Bug Report | 242 |" in blocks["LOCBENCH"]
    assert "| LocAgent + Claude-3.5-Sonnet (published, arXiv 2503.09089 Table 7) | — | 83.4% | 86.1% |" in blocks["LOCBENCH"]
    assert "| RepoNav (Gemini-3-Flash) (published, arXiv 2609.08355 Table 8) | — | 84.0% | — | 82.0% |" in blocks["LOCBENCH"]
    assert ("Acc@1 60.0% is below the best published 77.1% (LARGER tuned per repository); Acc@5 84.0% is below the best "
            "published 89.1% (LARGER tuned per repository); Acc@10 90.0% is above the best published 89.8% (SweRank); "
            "Acc@1 (any gold) 70.0% is below RepoNav's 82.0%") in blocks["LOCBENCH"]
    assert "exact McNemar p = 1.00" in blocks["LONGBENCH"] and "| Rust |" not in blocks["MULTILINGUAL"]
    atlas_block = blocks["ATLAS"]
    assert "**not comparable with the leaderboards**" in atlas_block
    assert "one call per task rating all its criteria (1,000 verdicts; the first 223 were asked one per call)" in atlas_block
    assert "agreeing on 216 of 223 criteria rated both ways" in atlas_block
    assert "declined to rate 9 criteria on 1 tasks" in atlas_block

    # an arm that has not run on every task is not a headline, and a missing file is no row
    res["public_locbench"]["summary"]["zerogrep_locate"]["n"] = 100
    del res["public_atlas"]
    pub = rt.render_blocks(res)["PUB"]
    assert "Loc-Bench V1 (Python" not in pub and "SWE-Atlas" not in pub and "SWE-bench Pro `hard`" in pub
    assert "(100 tasks so far)" in rt.render_blocks(res)["LOCBENCH"]
    assert rt.render_blocks({})["PUB"].count("Five more") == 0


def test_launch_copy_links_the_repository_and_names_swe_bench_pro() -> None:
    m = rt._metrics(_synthetic_extra())  # noqa: SLF001
    assert m["pro_p_acc1"] == 0.85 and m["locb_all5"] == 0.84 and m["ml_acc1"] == 0.7 and m["atlas_resolved"] == 10
    assert rt.REPO_URL == "https://github.com/yigitkucuk/zerogrep"
    assert rt.tweet_length(f"a {rt.REPO_URL} b") == 2 + 23 + 2
    hero = rt._hero_more(m)  # noqa: SLF001
    assert any(h.startswith("SWE-bench Pro `hard` (40 tasks) **80.0% → 90.0% Acc@1**") for h in hero)
    assert any("not comparable" in h for h in hero)
    assert any("(best published: 89.1% LARGER tuned per repository / 89.8% SweRank; top-1 60.0% is below LARGER tuned per repository's 77.1%)" in h
               for h in hero)
    tweet = rt._launch_tweet(m)  # noqa: SLF001
    assert "84.0% Acc@5 Loc-Bench" in tweet and len(tweet) <= 280


def test_dashboard_embeds_the_extra_benchmarks_without_per_task_rows(tmp_path) -> None:
    results = tmp_path / "results"
    results.mkdir()
    for key, data in _synthetic_extra().items():
        (results / bd.RESULT_FILES[key]).write_text(json.dumps(data))
    html = bd.build(results, tmp_path / "index.html").read_text()
    data = json.loads(html.split('<script type="application/json" id="zg-data">')[1].split("</script>")[0])
    assert data["load_errors"] == [] and data["repo_url"] == "https://github.com/yigitkucuk/zerogrep"
    assert data["public_swe_pro"]["summary"]["statement"]["zerogrep_locate"]["acc@1"] == 0.8
    assert "runs" not in data["public_swe_pro"] and "tasks" not in data["public_atlas"]
    assert "PER_TASK_ROW" not in html and "PER_TASK_ANSWER" not in html
    for needle in ("SWE-bench Pro (", "Loc-Bench V1 · file localization", "SWE-bench Multilingual · file localization",
                   "LongBench v2 · Code Repository Understanding", "SWE-Atlas Codebase QnA"):
        assert needle in html
    assert "_URL>" not in html


def test_locbench_precise_helpers_and_rendering() -> None:
    from benchmarks.public_locbench_precise import apply_precise, locagent_acc_block

    stored = {"ranked": ["a.py", "b.py", "c.py"], "returned": ["a.py", "b.py"]}
    ranked, returned, fb = apply_precise({"edit": ["b.py"], "context": ["c.py"], "error": None}, stored)
    assert not fb and ranked == ["b.py", "c.py", "a.py"] and returned == ["b.py", "c.py"]

    ranked_fb, returned_fb, fb2 = apply_precise({"edit": [], "context": [], "error": "cut off"}, stored)
    assert fb2 and ranked_fb == ["a.py", "b.py", "c.py"] and returned_fb == ["a.py", "b.py"]

    # LocAgent eval_metric.py caps hits at min(|G|, k), so at k=1 multi-file tasks pass if #1 is gold.
    runs = [
        {"gold": ["a.py", "b.py"], "ranked": ["a.py", "x.py", "y.py", "b.py", "z.py"]},
        {"gold": ["c.py"], "ranked": ["c.py", "x.py", "y.py", "z.py", "w.py"]},
    ]
    la = locagent_acc_block(runs)
    assert la["locagent_acc@1"] == 1.0 and la["locagent_acc@3"] == 0.5 and la["locagent_acc@5"] == 1.0

    res = _synthetic_extra()
    loc_p = {**res["public_locbench"]["summary"]["zerogrep_locate"], "all_acc@1": 0.78, "any_acc@1": 0.86,
             "all_acc@5": 0.9, "fell_back": 3}
    res["public_locbench_precise"] = {
        "status": "measured", "mode": "test", "generated_at": "2026-01-01T00:00:00Z",
        "config": {"instances": 560}, "summary": {"zerogrep_precise": loc_p},
    }
    blocks = rt.render_blocks(res)
    assert "**ZeroGrep `locate --precise`** (Snap top-10 + Savant 1.4 rerank)" in blocks["LOCBENCH"]
    assert "Acc@1 78.0% is above the best published 77.1% (LARGER tuned per repository)" in blocks["LOCBENCH"]
    assert "Acc@1 (any gold) 86.0% is above RepoNav's 82.0%" in blocks["LOCBENCH"]

