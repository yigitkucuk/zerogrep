"""v0.2 additions that need no network: the lexical index, hybrid candidates, the large-repository gate,
language-aware outlines, and the scoring code of the public benchmarks and the router benchmark."""

from __future__ import annotations

import json

from benchmarks import public_contextbench as cb
from benchmarks import public_swebench_loc as swe
from benchmarks import router_bench
from zerogrep.index.lexical import LexicalIndex, defining_files, mentioned_files, terms
from zerogrep.index.outline_code import definitions
from zerogrep.index.skeleton import build_skeleton
from zerogrep.packer.canonical import PackConfig
from zerogrep.packer.secrets import decode_text
from zerogrep.tools.locate import Locator, RepoView
from zerogrep.tools.scale import narrow_view
from zerogrep.tools.sweep import FileRank, SweepUsage

FILES = {
    "pkg/http/client.py": "import socket\n\ndef open_connection(host, port):\n    return socket.create_connection((host, port))\n",
    "pkg/http/retry.py": "def with_backoff(fn, attempts=3):\n    '''Retry fn with exponential backoff.'''\n    raise TimeoutError('backoff exhausted after retries')\n",
    "pkg/cache.py": "class LruCache:\n    def evict_oldest(self):\n        pass\n",
    "pkg/util/strings.py": "def slugify(text):\n    return text.lower().replace(' ', '-')\n",
    "docs/guide.md": "# Guide\n\nHow to configure retry and backoff.\n",
}


def test_terms_split_identifiers_and_drop_stop_words():
    got = terms("The open_connection call in HttpClient fails")
    assert {"open_connection", "open", "connection", "httpclient", "http", "client", "fails"} <= set(got)
    assert "the" not in got and "in" not in got


def test_bm25_ranks_the_file_that_holds_the_quoted_error_first():
    idx = LexicalIndex.build(FILES)
    ranked = idx.rank("TimeoutError: backoff exhausted after retries", 3)
    assert ranked[0][0] == "pkg/http/retry.py"
    assert idx.rank("zzzz qqqq", 3) == []  # no shared term: nothing is returned rather than everything


def test_mentioned_files_finds_paths_tracebacks_modules_and_unique_names():
    task = ('File "/home/ci/work/pkg/http/client.py", line 3, in open_connection\n'
            "also see pkg.util.strings and the cache.py module")
    got = mentioned_files(task, FILES)
    assert got[0] == "pkg/http/client.py"
    assert {"pkg/util/strings.py", "pkg/cache.py"} <= set(got)


def test_defining_files_maps_a_named_symbol_to_the_file_that_defines_it():
    outlines = {p: o.outline for p, o in build_skeleton(FILES).items()}
    assert defining_files("`evict_oldest` drops the wrong entry", outlines) == ["pkg/cache.py"]
    assert defining_files("it is slow", outlines) == []


def _locator(hybrid: bool) -> Locator:
    return Locator(PackConfig(root=".", repo_name="t"), sweeper=None, savant=None, hybrid=hybrid)  # type: ignore[arg-type]


def test_hybrid_candidates_add_lexical_nominees_but_never_drop_skeleton_leaders():
    view = RepoView(FILES, build_skeleton(FILES))
    rank = FileRank({"pkg/cache.py": 0.9, "pkg/util/strings.py": 0.1}, SweepUsage())
    task = "with_backoff raises TimeoutError: backoff exhausted; see pkg/http/client.py"
    plain = _locator(False).candidates(task, view, rank)
    assert list(plain) == ["pkg/cache.py", "pkg/util/strings.py"] and set(plain.values()) == {("skeleton",)}
    hybrid = _locator(True).candidates(task, view, rank)
    assert list(hybrid)[:2] == list(plain)  # leaders first, untouched
    assert "mention" in hybrid["pkg/http/client.py"] and "pkg/http/retry.py" in hybrid
    assert "docs/guide.md" not in hybrid  # prose is never nominated by the lexical side


def test_gate_leaves_a_small_tree_alone_and_keeps_named_files_on_a_large_one():
    view = RepoView(FILES, build_skeleton(FILES))
    assert narrow_view(view, "anything", limit=10) is view
    small = narrow_view(view, "backoff retries time out; see pkg/cache.py", limit=2)
    assert len(small.files) == 2 and "pkg/cache.py" in small.files and "pkg/http/retry.py" in small.files
    assert set(small.outlines) == set(small.files) and set(small.lexical.counts) == set(small.files)


def test_outlines_name_methods_in_go_typescript_java_and_c():
    def names(path: str, src: str) -> list[str]:
        return [n for _, n, _ in definitions(path, src.split("\n"))]

    assert names("a.go", "func (c *Cache) delete(k string) error {\nfunc New() *Cache {\n\tif x {\n") == ["delete", "New"]
    assert names("a.tsx", "export const useThing = <T,>(a: T) => {\n  private async load(id: string): Promise<void> {\n"
                          "    if (x) {\nconst n = 5\n") == ["useThing", "load"]
    assert names("A.java", "public final class A {\n    public static <T> List<T> of(T a) {\n        return f(a);\n"
                           "    private int n;\n") == ["A", "of"]
    assert names("a.c", "static int\nfoo_bar(int a)\n{\nint proto(int a);\nif (x) {\n#define MAX(a, b) 1\n") == ["foo_bar", "MAX"]
    assert names("a.py", "def match(a):\nclass default:\n") == ["match", "default"]  # keyworded names are kept


def test_decode_text_applies_the_packer_content_rules_to_raw_bytes():
    assert decode_text(b"x = 1\r\ny = 2\n") == ("x = 1\ny = 2\n", None)
    assert decode_text(b"\x00\x01binary")[1] == "binary"
    assert decode_text(b"\xff\xfe not utf-8")[1] == "binary"
    assert decode_text(b"a" * 5000)[1] == "minified"


def test_swebench_scoring_and_test_path_rule():
    assert swe.gold_files("diff --git a/src/a.py b/src/a.py\n--- a\n+++ b\ndiff --git a/b.py b/b.py\n") == ["src/a.py", "b.py"]
    s = swe.score(["x.py", "src/a.py", "y.py"], ["src/a.py"])
    assert (s["rank"], s["acc@1"], s["acc@3"], s["rr"]) == (2, False, True, 0.5)
    assert swe.score(["x.py"], ["src/a.py"])["rank"] is None
    assert swe.score(["a.py", "b.py"], ["b.py", "a.py"])["rank"] == 2  # every gold file must be inside the top k
    for path in ("tests/test_a.py", "pkg/testing/util.py", "pkg/test_x.py", "pkg/x_test.py", "conftest.py"):
        assert swe.is_test_path(path)
    for path in ("src/_pytest/main.py", "sklearn/model_selection/_split.py", "pkg/contest.py"):
        assert not swe.is_test_path(path)


def test_contextbench_scoring_is_per_task_recall_precision_f1():
    item = {"gold_context": json.dumps([{"file": "a.go", "start_line": 1, "end_line": 9},
                                        {"file": "a.go", "start_line": 20, "end_line": 30},
                                        {"file": "b.go", "start_line": 1, "end_line": 2}])}
    assert cb.gold_files(item) == ["a.go", "b.go"]
    s = cb.score(["a.go", "x.go", "y.go", "z.go"], ["a.go", "x.go", "y.go", "z.go", "q.go", "b.go"], ["a.go", "b.go"])
    assert (s["recall"], s["precision"], s["f1"]) == (0.5, 0.25, 0.3333)
    assert (s["recall@5"], s["recall@10"], s["hit@1"]) == (0.5, 1.0, True)
    assert cb.score([], [], ["a.go"])["f1"] == 0.0
    assert cb.repo_slug("https://github.com/cli/cli.git") == "cli__cli"
    rows = [{"arm": "bm25", "language": "go", "source": "Multi", "latency_s": 0.1, "files_total": 10, **s},
            {"arm": "bm25", "language": "python", "source": "Verified", "latency_s": 0.3, "files_total": 30,
             **cb.score(["a.py"], ["a.py"], ["a.py"])}]
    out = cb.summarize(rows, ["bm25"])["bm25"]
    assert out["n"] == 2 and out["recall"] == 0.75 and out["by_language"]["python"]["f1"] == 1.0


def test_router_benchmark_summary_counts_real_and_templated_queries_apart():
    rows = [
        {"label": "locate", "route": "locate", "correct": True, "synthetic": False, "source": "pillar4",
         "used_snap": True, "latency_s": 0.2},
        {"label": "locate", "route": "sweep", "correct": False, "synthetic": False, "source": "pillar2",
         "used_snap": True, "latency_s": 0.4},
        {"label": "ast_grep", "route": "ast_grep", "correct": True, "synthetic": True, "source": "templated",
         "used_snap": False, "latency_s": 0.0},
    ]
    out = router_bench.summarize(rows)
    assert out["accuracy"] == 0.6667 and out["accuracy_real_queries"] == 0.5 and out["no_model_call"] == 1
    assert out["confusion"]["locate"] == {"locate": 1, "sweep": 1} and out["by_label"]["ast_grep"]["accuracy"] == 1.0


def test_doctor_reports_routes_without_calling_the_api_or_printing_the_key(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from zerogrep.cli import app

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("def f():\n    return 1\n")
    monkeypatch.setenv("SUBQ_API_KEY", "sk-test-do-not-print")
    res = CliRunner().invoke(app, ["doctor", "--root", str(tmp_path), "--json"])
    assert res.exit_code == 0, res.output
    assert "sk-test-do-not-print" not in res.output
    report = json.loads(res.output)
    assert report["subq_api_key"] == "set" and report["files_indexed"] == 1 and report["functions"] == 1
    assert report["locate_sweeps"] == "every file"
    assert report["routes"]["locate"]["ready"] is True and report["routes"]["savant_ram"]["ready"] is False


def test_gate_spends_its_whole_budget_even_when_the_task_shares_a_word_with_few_files():
    from zerogrep.index.skeleton import build_skeleton
    from zerogrep.tools.locate import RepoView
    from zerogrep.tools.scale import narrow_view

    files = {f"src/mod_{i}.py": f"def handler_{i}():\n    return {i}\n" for i in range(30)}
    files.update({f"tests/test_mod_{i}.py": f"def test_{i}():\n    assert True\n" for i in range(30)})
    files["src/retry.py"] = "def backoff(attempt):\n    return 2 ** attempt\n"
    view = RepoView(files, build_skeleton(files), 0.0)
    narrowed = narrow_view(view, "make the retry backoff configurable", limit=40)
    assert len(narrowed.files) == 40 and "src/retry.py" in narrowed.files  # the named file, then a full budget
    kept_tests = [p for p in narrowed.files if p.startswith("tests/")]
    assert all(f"src/mod_{i}.py" in narrowed.files for i in range(30)) and len(kept_tests) == 9  # source before tests
    assert narrow_view(view, "anything", limit=1000) is view  # a small tree is never narrowed


def test_mentioned_files_reads_dot_directories_long_extensions_and_names_with_several_dots():
    files = [".github/workflows/ci.yml", "docs/ci.yml", "src/app/user.service.ts", "src/app/service.ts",
             "ios/AppDelegate.swift", "pkg/helpers.py", "a/b/c.py", "build.gradle", "x/build.gradle"]
    assert mentioned_files("the job in .github/workflows/ci.yml fails", files) == [".github/workflows/ci.yml"]
    # the whole name is the mention: `service.ts` inside it is not
    assert mentioned_files("user.service.ts throws on login", files) == ["src/app/user.service.ts"]
    assert mentioned_files("service.ts throws on login", files) == ["src/app/service.ts"]
    assert mentioned_files("AppDelegate.swift crashes at launch", files) == ["ios/AppDelegate.swift"]
    assert mentioned_files("pkg.helpers.py and ../b/c.py and ./a/b/c.py", files) == ["pkg/helpers.py", "a/b/c.py"]
    assert mentioned_files("build.gradle is wrong", files) == []  # two files carry the name: not a mention of either


def test_defining_files_sees_definitions_outside_python_and_reads_python_as_before():
    from zerogrep.index.lexical import defined_names

    go = "func (s *Server) HandleRequest(w http.ResponseWriter, r *http.Request) {\ntype ServerConfig struct {"
    assert defined_names("srv/server.go", go) == {"HandleRequest", "ServerConfig"}  # not the parameter types
    ts = "export const useThing = (a) => {\nasync fetchUser(id) {\nstatic async load<T>(x: T) {\ninterface PropsBag {"
    assert defined_names("web/a.ts", ts) == {"useThing", "fetchUser", "load", "PropsBag"}
    assert defined_names("A.java", "public Map<String, Integer> countsByName() {\nvoid testAddsOne() {") == {
        "countsByName", "testAddsOne"}
    assert defined_names("a.cpp", "void Foo::barBaz(int x) const {\n#define MAX_OF(a, b) ((a) > (b))") == {"barBaz", "MAX_OF"}
    assert defined_names("a.rs", "pub fn parse_config(p: &Path) -> Config {\nimpl<T> Parser for ConfigFile {") == {
        "parse_config"}
    assert defined_names("pkg/cache.py", "class Cache:\n    def evict_oldest(self)") == {"Cache", "evict_oldest"}
    assert defined_names("docs/guide.md", "# Using parse_config(path)\n## The Cache class") == set()  # prose defines nothing
    outlines = {"srv/server.go": go, "web/a.ts": ts, "pkg/cache.py": "class Cache:\n    def evict_oldest(self)"}
    assert defining_files("HandleRequest returns 500 when fetchUser times out", outlines) == ["srv/server.go", "web/a.ts"]
    assert defining_files("`evict_oldest` drops the wrong entry", outlines) == ["pkg/cache.py"]


def test_outlines_find_generic_and_package_private_java_methods_and_one_line_c_functions():
    from zerogrep.index.outline_code import definitions

    java = """public class Counter {
    private final Map<String, Integer> seen = new HashMap<>();
    public Map<String, Integer> counts() {
        return seen;
    }
    void testAddsOne() {
        if (seen.isEmpty()) {
            seen.put("a", 1);
        } else if (seen.size() > 3) {
            throw new IllegalStateException("x");
        }
        for (String k : seen.keySet()) {
            System.out.println(k);
        }
        Runnable r = new Runnable() {
            public void run() {
            }
        };
    }
    String[] names(int n) {
        return new String[n];
    }
    int total = compute(a);
}""".split("\n")  # noqa: SIM905
    assert [n for _, n, _ in definitions("src/Counter.java", java)] == ["Counter", "counts", "testAddsOne", "run", "names"]
    cs = ["public class Repo {", "    public async Task<Dictionary<string, int>> GetAsync(int id)", "    {",
          "        using (var x = Open()) {", "        }", "    }", "}"]
    assert [n for _, n, _ in definitions("Repo.cs", cs)] == ["Repo", "GetAsync"]
    c = ["static int add(int a, int b) { return a + b; }", "static inline void noop(void) {}",
         "int main(int argc, char **argv)", "{", "    if (argc > 1) { return 1; }", "    return add(1, 2);", "}",
         'MODULE_LICENSE("GPL");', "static const int tbl[] = { 1, 2 };"]
    assert [n for _, n, _ in definitions("x.c", c)] == ["add", "noop", "main"]


def _router_result():
    return {"pillar": "router", "status": "measured", "mode": "test", "generated_at": "2026-12-14T15:48:14Z",
            "summary": {"n": 396, "accuracy": 0.9975, "accuracy_real_queries": 0.9973, "n_real_queries": 367,
                        "by_label": {"locate": {"n": 348, "accuracy": 0.9971}}, "confusion": {"locate": {"ast_grep": 1}},
                        "by_source": {}, "no_model_call": 8, "timed_decisions": 89, "median_latency_s": 0.24,
                        "usd_per_model_decision": 0.000014}}


def _rival(correct, latency=None, cost=0.0, n=396):
    return {"n": n, "correct": correct, "accuracy": round(correct / n, 4), "accuracy_real_queries": 1.0,
            "median_latency_s": latency, "usd_per_1000_decisions": cost, "errors": 0}


def test_router_table_names_a_rival_that_routed_more_queries_correctly():
    from scripts import render_readme_tables as rt

    rivals = {"status": "measured", "mode": "test",
              "summary": {"savant_llm": _rival(396, 1.56, 0.0895), "always_locate": _rival(348)}}
    block = rt.render_router(_router_result(), rivals)
    assert "| **ZeroGrep router** (shape rules, then one Snap question) | 99.8% | 395 of 396 |" in block
    assert "routed 1 more of 396 correctly" in block
    assert "6.5× the latency" in block and "within single-query noise" in block
    rivals["summary"]["savant_llm"] = _rival(390, 1.56, 0.0895)
    block = rt.render_router(_router_result(), rivals)
    assert "No rival routed more queries correctly" in block and "routed 1 more" not in block
    # rivals scored on a different number of queries are not put next to it
    rivals["summary"]["savant_llm"] = _rival(300, 1.56, 0.0895, n=300)
    assert "Other routers" not in rt.render_router(_router_result(), rivals)
    assert "Other routers" not in rt.render_router(_router_result())
    m = rt._public_metrics({"router": _router_result(), "router_rivals": {"status": "measured", "summary": {
        "savant_llm": _rival(396)}}})
    assert m["router_rival_best"] == 1.0
    assert "(the best of four rival routers: 100.0%)" in "\n".join(rt._public_clauses(m))


def test_contextbench_table_adds_the_precise_row_only_for_the_same_tasks():
    from scripts import render_readme_tables as rt

    arm = {"n": 500, "recall": 0.7317, "precision": 0.3625, "f1": 0.4328, "recall@10": 0.79, "hit@1": 0.86,
           "mean_returned_files": 5.07, "median_latency_s": 5.6, "mean_cost_usd": 0.021}
    cb = {"status": "measured", "mode": "test", "generated_at": "2026-12-14T16:40:00Z", "config": {},
          "summary": {"zerogrep_locate": arm}}
    pr = {"status": "measured", "mode": "test", "config": {"candidates_read": 10, "reads_in_flight": 9},
          "summary": {"zerogrep_precise": {**arm, "recall": 0.55, "precision": 0.75, "f1": 0.61, "fell_back": 30,
                                           "mean_returned_files": 2.2, "median_latency_s": 30.0}}}
    block = "\n".join(rt._pub_cb(cb, pr))
    assert "| **ZeroGrep `locate --precise`** (the same ranking, then one Savant read) | 0.550 | 0.750 | 0.610 |" in block
    assert "not as clean" in block and "30 reads timed out" in block
    assert "F1 0.610 is below 3 of 8 published agent runs; the default answer is below 6 of 8" in block
    assert "comparison across papers" in block
    assert rt._cb_vs_published(0.65) == "above all 8 published agent runs (best 0.63)"
    lo, hi = rt._mean_ci([0.0, 1.0] * 50)
    assert 0.35 < lo < 0.5 < hi < 0.65 and rt._mean_ci([0.0, 1.0] * 50) == (lo, hi) and rt._mean_ci([1.0]) is None
    pr["runs"] = [{"f1": 0.4}] * 250 + [{"f1": 0.9}] * 250  # mean 0.65, interval roughly 0.63 to 0.67
    pr["summary"]["zerogrep_precise"]["f1"] = 0.65
    tie = "\n".join(rt._pub_cb(cb, pr))
    assert "above all 8 published agent runs (best 0.63), but the interval includes the best one" in tie
    pr["summary"]["zerogrep_precise"]["f1"] = 0.61
    pr.pop("runs")
    m = rt._public_metrics({"public_cb": cb, "public_cb_precise": pr})
    assert m["cbp_f1"] == 0.61 and "`--precise`" in "\n".join(rt._public_clauses(m))
    pr["summary"]["zerogrep_precise"]["n"] = 30  # a dev run, or a partial one, is never shown next to the 500
    assert "--precise" not in "\n".join(rt._pub_cb(cb, pr))
    pr["summary"]["zerogrep_precise"]["n"], pr["mode"] = 500, "dev"
    assert "--precise" not in "\n".join(rt._pub_cb(cb, pr))


def test_rival_keyword_router_and_its_summary():
    from benchmarks import router_baselines as rb

    assert rb.keyword_route("find `isinstance($X, str)` calls") == "ast_grep"
    assert rb.keyword_route("parse_config") == "local_rg"
    assert rb.keyword_route("Where is `clamp` defined?") == "local_rg"
    assert rb.keyword_route("List every function that catches Exception and never logs it") == "sweep"
    assert rb.keyword_route("Why is the retry loop written this way?") == "savant_ram"
    assert rb.keyword_route("Resolve the GitHub issue below: timeouts are ignored on redirect") == "locate"
    rows = [{"arm": "keyword_rules", "label": "locate", "synthetic": False, "route": "locate", "correct": True,
             "used_model": False, "cost_usd": 0.0, "error": None, "latency_s": None},
            {"arm": "keyword_rules", "label": "sweep", "synthetic": True, "route": "locate", "correct": False,
             "used_model": False, "cost_usd": 0.0, "error": None, "latency_s": None},
            {"arm": "savant_llm", "label": "locate", "synthetic": False, "route": None, "correct": False,
             "used_model": False, "cost_usd": 0.0, "error": "TimeoutError: x", "latency_s": 9.0}]
    s = rb.summarize(rows)
    assert s["keyword_rules"]["accuracy"] == 0.5 and s["keyword_rules"]["accuracy_real_queries"] == 1.0
    assert s["keyword_rules"]["median_latency_s"] is None and s["keyword_rules"]["model_calls"] == 0
    assert s["savant_llm"]["errors"] == 1 and s["savant_llm"]["correct"] == 0  # a failed call is a wrong decision
    assert "always_locate" not in s
