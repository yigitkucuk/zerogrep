"""Regression tests for Day 4 upgrades (ensemble, graph, audit, delta_tail, sweep_confirm, triage, bug_sweep, MCP)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace as NS

from zerogrep.cache.delta_tail import RepoRAMSession
from zerogrep.clients.savant import SavantResult, SavantUsage
from zerogrep.index.graph import expand_graph_neighbors
from zerogrep.mcp_server import _effort, with_context_note
from zerogrep.packer.canonical import PackConfig
from zerogrep.tools.audit import PR_SCHEMA, audit_security, extract_repo_spans, review_pr
from zerogrep.tools.bug_sweep import hunt_bugs
from zerogrep.tools.ensemble import (
    annotate_votes,
    build_two_regime_pack,
    compact_call_graph,
    compute_stagger_s,
    dedup_union_findings,
    run_prefix_cached_rolls,
    shuffle_unified_diff,
    verify_with_fallback,
)
from zerogrep.tools.triage import triage_commits


def _fake_result(parsed: dict, *, prompt: int = 1000, cached: int = 0, cost: float = 0.001) -> SavantResult:
    return SavantResult(
        content=json.dumps(parsed),
        parsed=parsed,
        finish_reason="stop",
        usage=SavantUsage(prompt_tokens=prompt, cached_tokens=cached, completion_tokens=50, reasoning_tokens=20),
        latency_s=0.1,
        ttft_s=0.05,
        cost_usd=cost,
        uncached_equivalent_usd=cost * 2,
        reasoning_chars=20,
        attempts=1,
        max_tokens_used=20_000,
        model="subq-savant-1.4",
    )


def test_ensemble_stagger_votes_dedup_shuffle_and_callgraph() -> None:
    assert compute_stagger_s(10_000, 3) == 0.0
    assert compute_stagger_s(16_000, 3) > 0.0
    assert compute_stagger_s(3_000_000, 3) == 25.0

    rolls = [
        [{"path": "a.py", "line": 10, "category": "bug", "confidence": "medium", "description": "null deref here"}],
        [{"path": "a.py", "line": 11, "category": "bug", "confidence": "high", "description": "null deref here"}],
        [{"path": "b.py", "line": 50, "category": "security", "confidence": "low", "description": "solo issue"}],
    ]
    ann = annotate_votes(rolls, line_bucket=3)
    assert ann[0]["votes"] == 2 and ann[0]["of_rolls"] == 3
    union = dedup_union_findings(rolls, line_bucket=3, min_votes=2)
    assert len(union) == 1 and union[0]["path"] == "a.py" and union[0]["confidence"] == "high"

    diff = "diff --git a/a.py b/a.py\n+1\ndiff --git a/b.py b/b.py\n+2\ndiff --git a/c.py b/c.py\n+3\ndiff --git a/d.py b/d.py\n+4\n"
    shuf = {shuffle_unified_diff(diff, seed=s) for s in range(6)}
    assert len(shuf) >= 2 and all("diff --git a/c.py b/c.py" in x for x in shuf)

    cg = json.dumps({"nodes": [{"id": "1", "name": "login", "file": "auth.py", "line": 5}, {"id": "2", "name": "verify", "file": "tok.py", "line": 12}], "edges": [{"source": "1", "target": "2"}]})
    out = compact_call_graph(cg)
    assert "login (auth.py:5) -> verify (tok.py:12)" in out


def test_ensemble_native_complete_many_and_verify_fallback() -> None:
    seen_n = []

    class FakeMany:
        def complete_many(self, msgs, *, n=1, **kw):
            seen_n.append(n)
            return [_fake_result({"findings": [{"i": i}]}, prompt=500, cost=0.01) for i in range(n)]

    res = run_prefix_cached_rolls(FakeMany(), [{"role": "user", "content": "repo"}], "ask", ("s", {}), est_tokens=500, samples=4)
    assert res.used_native_n and seen_n == [4] and len(res.parsed_rolls) == 4
    assert res.usage.prompt_tokens == 500  # 1x prompt tokens, not 4x

    calls = []

    class FakeVerify:
        def complete(self, msgs, *, reasoning_effort="high", **kw):
            calls.append(reasoning_effort)
            if len(calls) < 2:
                raise RuntimeError("boom")
            return _fake_result({"findings": []}, prompt=200, cached=180, cost=0.002)

    vp, u, cost, errs = verify_with_fallback(FakeVerify(), [{"role": "user", "content": "r"}], "v", ("s", {}), est_tokens=200, effort="high", sleep_fn=lambda _: None)
    assert vp == {"findings": []} and calls == ["high", "low"] and len(errs) == 1


def test_graph_reverse_hop_empty_task_and_word_boundary() -> None:
    files = {
        "pkg/auth.py": "def check(): pass\n",
        "pkg/routes.py": "from pkg import auth\nauth.check()\n",
        "pkg/blog.py": "from pkg import author\n",
    }
    outlines = {
        "pkg/auth.py": "def check()",
        "pkg/routes.py": "imports: pkg.auth\n",
        "pkg/blog.py": "imports: pkg.author\n",
    }
    nbrs = expand_graph_neighbors(["pkg/auth.py"], files, outlines, "", limit=10)
    paths = [p for p, _, _ in nbrs]
    assert "pkg/routes.py" in paths
    assert "pkg/blog.py" not in paths  # word boundary blocks `auth` matching `author`


def test_audit_prefix_order_security_filter_and_spans(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("def f(x):\n    return x + 1\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_f(): assert True\n")
    # Sibling directory with matching prefix must be rejected
    sib = tmp_path / "repo-secrets"
    sib.mkdir()
    (sib / "secret.py").write_text("KEY = 'nope'\n")

    assert "test_gap" in PR_SCHEMA[1]["properties"]["findings"]["items"]["properties"]["category"]["enum"]
    assert "doc_defect" in PR_SCHEMA[1]["properties"]["findings"]["items"]["properties"]["category"]["enum"]

    captured: list[list[dict]] = []

    class FakeSavant:
        def complete(self, msgs, **kw):
            captured.append(msgs)
            return _fake_result({"findings": [
                {"path": "src/app.py", "line": 2, "category": "bug", "severity": "high", "confidence": "high", "description": "real"},
                {"path": "does_not_exist.py", "line": 1, "category": "bug", "severity": "high", "confidence": "high", "description": "hallucinated"},
                {"path": "gone.py", "line": 1, "category": "bug", "severity": "medium", "confidence": "high", "description": "deleted file"},
            ]})

    eng = NS(root=repo, savant=FakeSavant(), snap=None, _session=None)
    diff = "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,2 +1,2 @@\n def f(x):\n-    return x\n+    return x + 1\n"
    diff += "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n"
    res = review_pr(eng, diff=diff, samples=1, verify=False)
    assert len(captured) == 1
    # Prefix-cache invariant: static repository is in messages[1], dynamic diff is in messages[2]
    assert "<repository>" in captured[0][1]["content"] and "<pr_diff>" not in captured[0][1]["content"]
    assert "<pr_diff>" in captured[0][2]["content"]
    # Hallucinated path dropped; deleted file in diff & real file kept
    assert {f["path"] for f in res.findings} == {"src/app.py", "gone.py"}

    # Top-level tests/ excluded from audit_security & sibling prefix blocked
    sec_captured: list[str] = []

    class FakeSecSavant:
        def complete(self, msgs, **kw):
            sec_captured.append(msgs[1]["content"])
            return _fake_result({"findings": []})

    eng2 = NS(root=repo, savant=FakeSecSavant(), snap=None, _session=None)
    audit_security(eng2, samples=1, verify=False)
    assert "test_app.py" not in sec_captured[0] and "src/app.py" in sec_captured[0]
    sib_res = audit_security(eng2, under="../repo-secrets", samples=1, verify=False)
    assert sib_res.pack_mode == "none"

    # Two-regime packer respects focus budget
    big = {f"f{i}.py": ("x = 1\n" * 50) for i in range(10)}
    _, chosen, _, mode = build_two_regime_pack(big, "f0", whole_budget=100, focus_budget=600, focus_top_k=3)
    assert mode == "snap_focus" and len(chosen) < 10

    # extract_repo_spans returns dicts & renders symbol/quote
    import zerogrep.tools.span_extract as se
    orig = se.extract_spans
    try:
        se.extract_spans = lambda *a, **k: NS(
            spans=[NS(file="src/app.py", start_line=1, end_line=2, symbol="f", quote="def f(x):", to_dict=lambda: {"file": "src/app.py", "start_line": 1, "end_line": 2, "symbol": "f", "quote": "def f(x):"})],
            cost_usd=0.001,
            usage={"prompt_tokens": 500, "cached_tokens": 400},
        )
        payload, md = extract_repo_spans(eng, "find f", files=["src/app.py"])
        assert isinstance(payload["spans"][0], dict) and payload["spans"][0]["symbol"] == "f"
        assert "`f`" in md and "def f(x):" in md
    finally:
        se.extract_spans = orig


def test_delta_tail_excluded_edit_norm_cfg_and_reload(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n")
    (repo / "big.py").write_text("y = 1\n")
    sd = tmp_path / "state"
    cfg = PackConfig(root=repo, exclude_globs=["*.b", "*.a"])
    s = RepoRAMSession.create(cfg, sd)
    s._excluded.add("big.py")
    s._base_files.pop("big.py", None)
    s.base_hashes.pop("big.py", None)
    # First refresh snapshots excluded file without emitting a delta
    assert s.refresh() is None
    # Editing the excluded file emits a delta on the next refresh
    (repo / "big.py").write_text("y = 2\n")
    d = s.refresh()
    assert d is not None and "big.py" in d.changed_files
    s.save()
    # Reordered exclude_globs reuses the session instead of wiping
    cfg2 = PackConfig(root=repo, exclude_globs=["*.a", "*.b"])
    s2 = RepoRAMSession.open_or_create(cfg2, sd)
    assert s2.base_sha256 == s.base_sha256
    # Cross-process update reloads on refresh
    time.sleep(0.01)
    s2.stats.calls = 99
    s2.save()
    s.refresh()
    assert s.stats.calls == 99


def test_triage_and_hunt_smoke_and_mcp_helpers(tmp_path: Path) -> None:
    repo = tmp_path / "g"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "app.py").write_text("def check(x):\n    return True\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    (repo / "app.py").write_text("def check(x):\n    return x == 'ok'\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "validate token"], cwd=repo, check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()

    class FakeTriage:
        def complete(self, msgs, **kw):
            return _fake_result({"ranked": [
                {"commit": sha, "rank": 1, "raise_alert": True, "confidence": "high", "score": 8.2,
                 "vector": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:N", "vuln_class": "auth-bypass", "rationale": "fixed check"}
            ]})

    eng = NS(root=repo, extra_repos={}, savant=FakeTriage(), snap=None)
    tr = triage_commits(eng, since="HEAD~5", samples=3, min_votes=2, min_score=6.5)
    assert tr.commits_scanned == 2 and len(tr.alerts) == 1 and tr.alerts[0]["votes"] == "3/3"

    class FakeHunt:
        def complete(self, msgs, tag="", **kw):
            if ":v" in tag:
                return _fake_result({"bugs": [{
                    "bug_id": "b1", "title": "wrong check", "contract_type": "docstring",
                    "contract_evidence": "doc", "repro_trace": "x", "confidence": "high", "regression_risk": "low",
                    "edits": [{"path": "app.py", "start_line": 2, "end_line": 2, "old_text": "    return x == 'ok'", "new_text": "    return x == 'good'"}],
                }]})
            return _fake_result({"bugs": [{
                "bug_id": "b1", "title": "wrong check", "path": "app.py", "start_line": 2, "end_line": 2,
                "contract_type": "docstring", "contract_evidence": "doc", "repro_trace": "x", "proposed_fix": "fix",
            }]})

    hr = hunt_bugs(NS(root=repo, savant=FakeHunt()), apply=False)
    assert len(hr.bugs) == 1 and not hr.applied and "-    return x == 'ok'" in hr.combined_diff
    assert "x == 'ok'" in (repo / "app.py").read_text()  # read-only default verified

    assert _effort("", "low") == "low"
    assert _effort("", "high") == "high"
    note = with_context_note(NS(usage=NS(prompt_tokens=1_000_000, cached_tokens=990_000), cost_usd=0.015), "x" * 4000)
    assert "99.0% cached" in note and "1,000× compression" in note and "about 1,000 tokens" in note


def test_choice_rerank_and_complete_many_wiring() -> None:
    from types import SimpleNamespace as NS

    from zerogrep.clients.savant import SavantManyResult, SavantResult, SavantUsage
    from zerogrep.clients.snap import ChoiceAnswer, SnapResponse
    from zerogrep.index.skeleton import FileOutline
    from zerogrep.tools.locate import _choice_rerank, _rrf_fuse
    from zerogrep.tools.narrow import narrow
    from zerogrep.tools.span_extract import extract_spans

    pool = ["a.py", "b.py", "c.py", "d.py"]
    outlines = {p: FileOutline(path=p, lines=10, outline=f"def fn_{p[0]}(): pass") for p in pool}

    class FakeChoiceSnap:
        def decide(self, state, qs, tag=None):
            assert "primary" in qs and "context" in qs
            return SnapResponse(
                answers={
                    "primary": ChoiceAnswer(choice="2", probabilities={"0": 0.05, "1": 0.1, "2": 0.8, "3": 0.05}),
                    "context": ChoiceAnswer(choice="2", probabilities={"0": 0.1, "1": 0.05, "2": 0.8, "3": 0.05}),
                },
                input_tokens=500,
                output_tokens=0,
                latency_s=0.2,
                cost_usd=0.00002,
            )

    ranked, usage = _choice_rerank(FakeChoiceSnap(), "fix fn_c", pool, outlines, tag="t")
    assert ranked is not None and ranked[0] == "c.py" and usage.input_tokens == 500 and usage.questions == 2
    assert _rrf_fuse([pool, ranked], k=10)[0] in ("a.py", "c.py")
    assert "c.py" in _rrf_fuse([pool, ranked], k=10)[:2]

    # Graceful fallback when Snap errors
    assert _choice_rerank(NS(decide=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))), "x", pool, outlines, tag="t")[0] is None

    # narrow() uses complete_many once and accounts usage/cost once
    calls: list[int] = []

    def _sr(parsed: dict) -> SavantResult:
        return SavantResult(
            content=json.dumps(parsed), parsed=parsed, finish_reason="stop", usage=SavantUsage(),
            latency_s=1.0, ttft_s=0.2, cost_usd=0.0, uncached_equivalent_usd=0.0,
            reasoning_chars=10, attempts=1, max_tokens_used=20000, model="subq-savant-1.4",
        )

    class FakeManySavant:
        def complete_many(self, msgs, *, n=3, **kw):
            calls.append(n)
            res = [_sr({"files": [{"file": "a.py", "role": "edit", "why": f"r{i}"}]}) for i in range(n)]
            return SavantManyResult(
                results=res,
                usage=SavantUsage(prompt_tokens=1200, cached_tokens=1000, completion_tokens=200),
                cost_usd=0.001, uncached_equivalent_usd=0.002, latency_s=1.0, ttft_s=0.2,
                attempts=1, model="subq-savant-1.4", streamed=True,
            )

        def complete(self, *a, **kw):
            raise AssertionError("narrow should not fall back to complete() when complete_many succeeds")

    nr = narrow(FakeManySavant(), "fix a", {"a.py": "def f():\n    return 1\n"}, [("a.py", 0.9)], samples=5, min_votes=2)
    assert calls == [5] and nr.edit == ["a.py"] and nr.usage["prompt_tokens"] == 1200 and nr.cost_usd == 0.001

    # span_extract() groups k-1 recall prompts into complete_many + 1 standard complete()
    span_many: list[int] = []
    span_single: list[str] = []

    class FakeSpanSavant:
        def complete_many(self, msgs, *, n=2, **kw):
            span_many.append(n)
            p = {"spans": [{"file": "a.py", "start_line": 1, "end_line": 2, "symbol": "f", "quote": "def f():"}]}
            return SavantManyResult(
                results=[_sr(p) for _ in range(n)],
                usage=SavantUsage(prompt_tokens=800, cached_tokens=0, completion_tokens=50),
                cost_usd=0.0005, uncached_equivalent_usd=0.0005, latency_s=0.5, ttft_s=0.1,
                attempts=1, model="subq-savant-1.4", streamed=True,
            )

        def complete(self, msgs, *, tag="", **kw):
            span_single.append(tag)
            r = _sr({"spans": [{"file": "a.py", "start_line": 1, "end_line": 2, "symbol": "f", "quote": "def f():"}]})
            r.usage = SavantUsage(prompt_tokens=800, cached_tokens=790, completion_tokens=40)
            r.cost_usd = 0.0001
            return r

    sr = extract_spans(FakeSpanSavant(), "fix f", {"a.py": "def f():\n    return 1\n"}, ["a.py"], samples=3)
    assert span_many == [2] and len(span_single) == 1 and sr.usage["prompt_tokens"] == 1600 and sr.spans


def test_build_two_regime_pack_prefilters_over_4000_files(monkeypatch) -> None:
    import zerogrep.index.skeleton as sk
    import zerogrep.tools.locate as loc_mod
    from zerogrep.index.skeleton import FileOutline

    seen_pool: list[int] = []
    locator_called: list[bool] = []

    def fake_skeleton(pool: dict[str, str]):
        seen_pool.append(len(pool))
        return {p: FileOutline(path=p, lines=1, outline=p) for p in pool}

    class FakeLocator:
        def __init__(self, cfg, sweeper, **kw):
            self.focus = kw.get("focus")

        def locate(self, query, **kw):
            locator_called.append(True)
            assert self.focus is not None and len(self.focus._view.files) <= 4_000
            return NS(candidates=[("auth/handler.py", 0.99)])

    monkeypatch.setattr(sk, "build_skeleton", fake_skeleton)
    monkeypatch.setattr(loc_mod, "Locator", FakeLocator)
    files = {f"pkg/f{i:04d}.py": f"def fn_{i}(): return {i}\n" for i in range(4_050)}
    files["auth/handler.py"] = "def check_auth_token(tok): return tok == 'ok'\n"
    _, chosen, _, mode = build_two_regime_pack(
        files,
        "auth token vulnerability",
        sweeper=object(),
        whole_budget=1_000,
        focus_budget=50_000,
        focus_top_k=5,
        graph_expand=False,
    )
    assert mode == "snap_focus"
    assert seen_pool and 0 < seen_pool[0] <= 4_000
    assert locator_called == [True]
    assert "auth/handler.py" in chosen


def test_skim_spans_with_snap_filters_and_keeps_top1() -> None:
    from zerogrep.clients.snap import NoulAnswer, ScoreAnswer
    from zerogrep.tools.span_extract import GroundedSpan, skim_spans_with_snap

    texts = {"a.py": "def a():\n    return 1\n\ndef b():\n    return 2\n\ndef c():\n    return 3\n"}
    spans = [
        GroundedSpan("a.py", 1, 2, "a"),
        GroundedSpan("a.py", 4, 5, "b"),
        GroundedSpan("a.py", 7, 8, "c"),
    ]

    class FakeSnap:
        def __init__(self, scores, nouls):
            self.scores = scores
            self.nouls = nouls
            self.calls = 0

        def decide(self, state, qs, *, tag=""):
            self.calls += 1
            assert "a.py:1-2" in state and "s0" in qs and "n0" in qs and "top" in qs
            ans = {}
            for i, (sc, pn) in enumerate(zip(self.scores, self.nouls, strict=True)):
                ans[f"s{i}"] = ScoreAnswer(score=sc)
                ans[f"n{i}"] = NoulAnswer(noul=pn)
            return NS(answers=ans, cost_usd=0.001, input_tokens=400)

    kept, meta = skim_spans_with_snap(FakeSnap([0.4, 2.1, 1.2], [0.1, 0.9, 0.5]), "fix b", texts, spans)
    assert [s.symbol for s in kept] == ["b", "c"]
    assert meta["applied"] is True and meta["before"] == 3 and meta["after"] == 2 and meta["cost_usd"] == 0.001

    # When all spans fall below min_score, retain the single highest-ranked span
    kept_low, meta_low = skim_spans_with_snap(FakeSnap([0.2, 0.9, 0.5], [0.1, 0.7, 0.2]), "fix b", texts, spans)
    assert [s.symbol for s in kept_low] == ["b"] and meta_low["after"] == 1

    # Single-span or missing Snap passes through untouched without calling decide()
    kept_one, meta_one = skim_spans_with_snap(None, "fix a", texts, spans[:1])
    assert len(kept_one) == 1 and meta_one["applied"] is False


def test_fulltext_choice_rerank_orders_and_tracks_cost() -> None:
    from zerogrep.clients.snap import ChoiceAnswer
    from zerogrep.tools.locate import _fulltext_choice_rerank

    files = {"a.py": "def a(): pass\n", "b.py": "def b(): pass\n", "c.py": "def c(): pass\n"}

    class FakeSnap:
        def decide(self, state, qs, *, tag=""):
            assert "primary" in qs and "context" in qs
            assert "def b(): pass" in state
            return NS(
                answers={
                    "primary": ChoiceAnswer(choice="2", probabilities={"0": 0.1, "1": 0.2, "2": 0.7}),
                    "context": ChoiceAnswer(choice="1", probabilities={"0": 0.1, "1": 0.6, "2": 0.3}),
                },
                calls=1,
                input_tokens=1200,
                cost_usd=0.0005,
            )

    ranked, usage = _fulltext_choice_rerank(FakeSnap(), "fix c", ["a.py", "b.py", "c.py"], files, tag="t")
    assert ranked == ["c.py", "b.py", "a.py"]
    assert usage.snap_calls == 1 and usage.questions == 2 and usage.cost_usd == 0.0005


def test_review_pr_exhaustive_fans_out_micro_batches(tmp_path: Path) -> None:
    for name in ("a.py", "b.py", "c.py"):
        (tmp_path / name).write_text(f"def f_{name[0]}():\n    return 1\n")
    diff = "\n".join(
        f"diff --git a/{n} b/{n}\n--- a/{n}\n+++ b/{n}\n@@ -1,2 +1,2 @@\n def f_{n[0]}():\n-    return 0\n+    return 1\n"
        for n in ("a.py", "b.py", "c.py")
    )
    tags: list[str] = []

    class FakeSavant:
        def complete(self, msgs, *, tag="", **kw):
            tags.append(tag)
            return _fake_result({"findings": []})

    engine = NS(root=tmp_path, savant=FakeSavant(), snap=None, session=None)
    res = review_pr(engine, diff=diff, samples=1, verify=False, exhaustive=True, batch_files=2, batch_workers=2)
    assert not res.errors
    assert any(t.startswith("review_pr:") and not t.startswith("review_pr:b") for t in tags)
    assert any(t.startswith("review_pr:b0") for t in tags)
    assert any(t.startswith("review_pr:b1") for t in tags)


def test_review_pr_residual_pass_and_no_drop_batches(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return 1\n\ndef g():\n    return 2\n")
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 0\n+    return 1\n"
    seen_prompts: list[tuple[str, str]] = []

    class FakeSavant:
        def complete(self, msgs, *, tag="", **kw):
            body = msgs[-1]["content"]
            seen_prompts.append((tag, body))
            if tag.startswith("review_pr:resid"):
                return _fake_result({
                    "findings": [
                        # Duplicate of initial finding (should be deduped)
                        {"path": "a.py", "line": 2, "category": "bug", "severity": "high", "confidence": "high", "description": "dup"},
                        # Genuine new finding
                        {"path": "a.py", "line": 5, "category": "bug", "severity": "high", "confidence": "high", "description": "missed bug in g"},
                    ]
                })
            return _fake_result({
                "findings": [
                    {"path": "a.py", "line": 2, "category": "bug", "severity": "high", "confidence": "high", "description": "initial bug in f"},
                ]
            })

    engine = NS(root=tmp_path, savant=FakeSavant(), snap=None, session=None)
    res = review_pr(engine, diff=diff, samples=1, verify=False, residual_pass=True)
    assert not res.errors
    assert any(t.startswith("review_pr:resid") and "initial bug in f" in p for t, p in seen_prompts)
    assert sorted(f["line"] for f in res.findings) == [2, 5]


def test_propagate_sibling_findings_catches_matching_siblings() -> None:
    from zerogrep.clients.snap import NoulAnswer, ScoreAnswer
    from zerogrep.tools.audit import propagate_sibling_findings

    changed = ["pkgs/a/pyproject.toml", "pkgs/b/pyproject.toml", "pkgs/c/pyproject.toml"]
    diff = "\n".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -10,1 +10,1 @@\n-core>=0.1.0a1\n+core>=0.1.0\n"
        for p in changed
    )
    findings = [
        {"path": "pkgs/a/pyproject.toml", "line": 10, "category": "bug", "severity": "high", "confidence": "high", "description": "PEP 440 excludes alpha"},
    ]

    class FakeSnap:
        def decide(self, state, qs, *, tag=""):
            assert "pkgs/a/pyproject.toml" in state and "pkgs/b/pyproject.toml" in state and "pkgs/c/pyproject.toml" in state
            return NS(
                answers={
                    "n0": NoulAnswer(noul=0.97), "s0": ScoreAnswer(score=2.9),  # b matches!
                    "n1": NoulAnswer(noul=0.20), "s1": ScoreAnswer(score=0.5),  # c absent
                },
                cost_usd=0.0004,
            )

    added, cost = propagate_sibling_findings(FakeSnap(), diff, changed, findings)
    assert cost == 0.0004 and len(added) == 1
    assert added[0]["path"] == "pkgs/b/pyproject.toml" and added[0]["line"] == 10
    assert "pkgs/a/pyproject.toml" in added[0]["description"]
