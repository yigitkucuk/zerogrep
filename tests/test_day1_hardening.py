"""Regression tests for Day 1 hardening fixes (security, packer, CLI/MCP, grounding, sweep, locate)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import chat_completion, git, write
from typer.testing import CliRunner

from zerogrep.cache.delta_tail import RepoRAMSession
from zerogrep.cli import app
from zerogrep.clients.savant import SavantClient, SavantParseError, parse_json_content
from zerogrep.clients.snap import SnapClient
from zerogrep.config import Settings
from zerogrep.index.skeleton import outline_file
from zerogrep.mcp_server import tokens_read
from zerogrep.packer.canonical import (
    ExtraRepo,
    PackConfig,
    pack,
    parse_snapshot_files,
    scan_repo,
)
from zerogrep.packer.secrets import redact_secrets
from zerogrep.telemetry.ledger import Ledger
from zerogrep.tools.primitives import ZeroGrepEngine
from zerogrep.tools.sweep import SnapSweeper, compile_rule, confirm_candidates
from zerogrep.verify.grounding import Citation, CitationStatus, GroundingVerifier, find_quote, quote_lines


def test_single_line_pem_and_inline_secret_redaction() -> None:
    pem = "cfg = '-----BEGIN PRIVATE KEY-----MIIEvQIBADANBgkqhkiG9w0-----END PRIVATE KEY-----'"
    red, counts = redact_secrets(pem)
    assert "MIIEvQIBADAN" not in red and "[REDACTED:private_key]" in red and counts["private_key"] == 1
    assert len(red.splitlines()) == 1


def test_git_history_redacts_secrets_and_excludes_secret_files(tmp_path: Path) -> None:
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@example.com")
    git(r, "config", "user.name", "T")
    tok = "sk-subq-" + "z" * 24
    write(r, "app.py", f"KEY = '{tok}'\n")
    write(r, "secret.pem", "-----BEGIN RSA PRIVATE KEY-----\nabcdef123456\n-----END RSA PRIVATE KEY-----\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", f"add key {tok}")
    res = pack(PackConfig(root=r))
    assert tok not in res.body
    assert "abcdef123456" not in res.body
    assert "[REDACTED:subq_api_key]" in res.body


def test_symlink_escape_is_blocked_in_scan_and_grounding(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("TOP_SECRET_DATA\n")
    r = tmp_path / "repo"
    r.mkdir()
    write(r, "ok.py", "x = 1\n")
    os.symlink(outside, r / "leak.txt")
    files, report = scan_repo(r)
    assert "ok.py" in files and "leak.txt" not in files
    assert report.skipped["outside_root"] == 1

    write(r, ".env", "SUBQ_API_KEY=sk-subq-" + "a" * 24 + "\n")
    gv = GroundingVerifier(r)
    assert gv.resolve(".env") is None
    assert gv.resolve("leak.txt") is None


def test_bulk_data_files_skipped_and_history_file_tags_ignored(tmp_path: Path) -> None:
    r = tmp_path / "r"
    r.mkdir()
    write(r, "app.py", "def run():\n    return 1\n")
    write(r, "small.json", json.dumps({"ok": True}))
    write(r, "dump.json", json.dumps({"rows": [{"i": i, "v": "x" * 20} for i in range(1500)],}, indent=1))
    res = pack(PackConfig(root=r))
    assert "app.py" in res.files and "small.json" in res.files
    assert "dump.json" not in res.files
    assert res.manifest.scan["primary"]["skipped"]["bulk_data"] == 1

    fake_snap = (
        '<repository name="r" head="abc">\n'
        '<T2_SOURCE>\n<file path="app.py" tier="source" lines="1">\n1| x = 1\n</file>\n</T2_SOURCE>\n'
        '<T4_GIT_HISTORY>\n<commit hash="111111111111" date="2026-01-01">\n'
        '<file path="spoof.py" tier="source" lines="1">\n1| evil\n</file>\n</commit>\n</T4_GIT_HISTORY>\n'
        "</repository>\n"
    )
    parsed = parse_snapshot_files(fake_snap)
    assert set(parsed) == {"app.py"}


def test_open_or_create_rebuilds_when_config_changes(repo: Path, tmp_path: Path) -> None:
    dep = tmp_path / "dep"
    write(dep, "d.py", "D = 1\n")
    sd = tmp_path / "state"
    s1 = RepoRAMSession.open_or_create(PackConfig(root=repo), sd)
    assert "dep/d.py" not in s1.base_files
    s2 = RepoRAMSession.open_or_create(PackConfig(root=repo, extra_repos=[ExtraRepo("dep", dep)]), sd)
    assert "dep/d.py" in s2.base_files and s2.base_sha256 != s1.base_sha256


def test_empty_env_var_does_not_clobber_dotenv_and_model_overrides_work(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / ".env").write_text(
        'SUBQ_API_KEY="sk-subq-fromdotenv123456"\n'
        "ZEROGREP_SAVANT_MODEL=subq-savant-1.4-custom\n"
        "ZEROGREP_SNAP_MODEL=subq-snap-1.3-custom\n"
    )
    monkeypatch.setenv("SUBQ_API_KEY", "")
    monkeypatch.delenv("ZEROGREP_SAVANT_MODEL", raising=False)
    monkeypatch.delenv("ZEROGREP_SNAP_MODEL", raising=False)
    st = Settings.from_env(tmp_path)
    assert st.api_key == "sk-subq-fromdotenv123456"
    sav = SavantClient(st, transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))
    snp = SnapClient(st, transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})))
    assert sav.model == "subq-savant-1.4-custom" and snp.model == "subq-snap-1.3-custom"


def test_parse_json_rejects_arrays_and_complete_accumulates_retry_cost(settings) -> None:
    with pytest.raises(SavantParseError):
        parse_json_content("```json\n[1, 2, 3]\n```")
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=chat_completion("", prompt_tokens=1000, completion=500, finish="length"))
        return httpx.Response(200, json=chat_completion('{"ok": true}', prompt_tokens=1000, completion=200))

    sav = SavantClient(settings, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    schema = ("ack", {"type": "object", "properties": {"ok": {"type": "boolean"}},
                      "required": ["ok"], "additionalProperties": False})
    res = sav.complete([{"role": "user", "content": "hi"}], schema=schema, reasoning_effort="low")
    assert res.usage.prompt_tokens == 2000 and res.usage.completion_tokens == 700
    assert res.cost_usd > 0 and calls["n"] == 2


def test_grounding_a_b_dirs_middle_line_and_dotted_symbol(tmp_path: Path) -> None:
    r = tmp_path / "r"
    write(r, "a/mod.py", "class Baz:\n    def bar(self):\n        return 1\n# only_in_comment\n")
    write(r, "b/other.py", "X = 2\n")
    write(r, "test/router_test.go", "package a\nfunc TestBar() { _ = handle_bar }\n")
    gv = GroundingVerifier(r)
    assert gv.resolve("a/mod.py") is not None and gv.resolve("a/mod.py")[1] == "a/mod.py"
    assert gv.resolve("b/other.py") is not None and gv.resolve("b/other.py")[1] == "b/other.py"
    assert gv.verify(Citation(file="a/mod.py", start_line=1, end_line=3, symbol="Foo.bar")).status == CitationStatus.UNGROUNDED
    assert gv.verify(Citation(file="a/mod.py", start_line=1, end_line=3, symbol="Baz.bar")).status == CitationStatus.EXACT
    assert gv.verify(Citation(file="a/mod.py", start_line=4, end_line=4, symbol="only_in_comment")).status == CitationStatus.UNGROUNDED
    assert "test/router_test.go" in gv.related_tests(["Baz.handle_bar"], ["a/router.py"])

    lines = ["def f():", "    alpha = compute_value(1)", "    return alpha"]
    assert find_quote(lines, quote_lines("def f():\nalpha\nreturn alpha"), 0, 2) is None
    assert find_quote(lines, quote_lines("def f():\nalpha = compute_value(1)\nreturn alpha"), 0, 2) == (1, 3)


def test_grounding_redacts_inline_secrets_in_snippets(tmp_path: Path) -> None:
    r = tmp_path / "r"
    tok = "sk-subq-" + "k" * 24
    write(r, "cfg.py", f"TOKEN = '{tok}'\n")
    gv = GroundingVerifier(r)
    v = gv.verify(Citation(file="cfg.py", start_line=1, end_line=1, quote="TOKEN ="))
    snip = gv.snippet(v)
    assert snip and tok not in snip and "[REDACTED:subq_api_key]" in snip


def test_cache_status_does_not_pack_and_doctor_is_truthful(tmp_path: Path, monkeypatch) -> None:
    r = tmp_path / "r"
    write(r, "pkg/a.py", "def f():\n    return 1\n")
    sd = tmp_path / "state"
    eng = ZeroGrepEngine(r, settings=Settings(api_key="sk-subq-" + "x" * 20), state_dir=sd)
    st = eng.cache_status()
    assert st["initialized"] is False and st["warmed"] is False and not (sd / "session.json").exists()

    # compact without session exits cleanly with friendly message
    res_c = CliRunner().invoke(app, ["compact", "--root", str(r)])
    assert res_c.exit_code == 1 and "No session yet" in res_c.output

    # doctor reports "packed; run zerogrep warm" after init, not "warm prefix found"
    monkeypatch.setenv("SUBQ_API_KEY", "sk-subq-" + "x" * 20)
    CliRunner().invoke(app, ["init", "--root", str(r)])
    res_d = CliRunner().invoke(app, ["doctor", "--root", str(r), "--json"])
    rep = json.loads(res_d.output)
    assert "zerogrep warm" in rep["routes"]["savant_ram"]["note"]


def test_verify_change_redacts_and_handles_non_git_and_clean_invariants(tmp_path: Path, settings) -> None:
    non_git = tmp_path / "plain"
    write(non_git, "a.py", "x = 1\n")
    eng = ZeroGrepEngine(non_git, settings=settings, state_dir=tmp_path / "s1")
    out = eng.verify_change("check")
    assert out.abstained and out.verdict == "revise"

    # Explicit diff with inline secret gets redacted before hitting Savant
    tok = "sk-subq-" + "m" * 24
    captured: list[str] = []

    def sse_handler(req: httpx.Request) -> httpx.Response:
        captured.append(req.content.decode())
        body = json.dumps({"abstain": False, "abstain_reason": "", "summary": "ok", "verdict": "pass",
                           "findings": [], "plan_steps": [], "recommended_tests": []})
        chunk = f"data: {json.dumps({'choices': [{'delta': {'content': body}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 50, 'completion_tokens': 10}})}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=chunk, headers={"content-type": "text/event-stream"})

    sav = SavantClient(settings, transport=httpx.MockTransport(sse_handler), sleep=lambda s: None)
    eng2 = ZeroGrepEngine(non_git, settings=settings, savant=sav, state_dir=tmp_path / "s2")
    diff = f"diff --git a/a.py b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = '{tok}'\n"
    res = eng2.verify_change("test", diff=diff)
    assert res.verdict == "pass" and captured and tok not in captured[0]

    # Clean check_invariants (0 raw findings + summary) does NOT falsely abstain
    inv_payload = {"abstain": False, "abstain_reason": "", "summary": "No invariant violations found.",
                   "findings": [], "plan_steps": []}
    sav_inv = SavantClient(settings, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=chat_completion(json.dumps(inv_payload)))), sleep=lambda s: None)
    snp_inv = SnapClient(settings, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"answers": {"sufficient_evidence": {"type": "noul", "noul": 0.01}}})),
        sleep=lambda s: None)
    eng3 = ZeroGrepEngine(non_git, settings=settings, savant=sav_inv, snap=snp_inv, state_dir=tmp_path / "s3")
    inv_brief = eng3.check_invariants("small refactor")
    assert not inv_brief.abstained and "No invariant violations" in inv_brief.summary


def test_sweep_split_thread_safety_under_prefix_and_deadline_none(tmp_path: Path, settings) -> None:
    files = {f"src/f{i}.py": f"def fn_{i}():\n    return {i}\n" for i in range(6)}
    files["src_old/legacy.py"] = "def old_fn():\n    return 0\n"
    outlines = {p: outline_file(p, t) for p, t in files.items()}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        if len(body["state"].get("files", [])) > 2:
            return httpx.Response(413, text="too large")
        return httpx.Response(200, json={"answers": {k: {"type": "noul", "noul": 0.1} for k in body["questions"]}, "usage": {"input_tokens": 10}})

    snp = SnapClient(settings, transport=httpx.MockTransport(handler), sleep=lambda s: None)
    sw = SnapSweeper(snp)
    res = sw.sweep_functions("rule", files, outlines)
    assert res.units_scanned == 7 and len(res.verdicts) == 7

    # deadline_s=None on failed confirm_candidates / compile_rule does not raise TypeError
    from zerogrep.clients.savant import SavantDeadlineError

    class BoomSavant:
        def complete(self, *a: Any, **kw: Any) -> Any:
            raise SavantDeadlineError("cut")

    c_out = confirm_candidates(BoomSavant(), "rule", res.verdicts[:1], files, deadline_s=None, attempts=1)
    assert c_out["errors"] and "deadline" in c_out["errors"][0]
    cp_out = compile_rule(BoomSavant(), "rule", deadline_s=None, attempts=1)
    assert cp_out["error"] and "deadline" in cp_out["error"]

    # under="./src" must NOT match src_old/legacy.py
    r = tmp_path / "repo"
    for p, t in files.items():
        write(r, p, t)
    seen_files: set[str] = set()

    def focus_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        for fn in body["state"].get("functions", []):
            seen_files.add(fn["file"])
        return httpx.Response(200, json={"answers": {k: {"type": "noul", "noul": 0.0} for k in body["questions"]}, "usage": {"input_tokens": 10}})

    eng = ZeroGrepEngine(r, settings=settings,
                         snap=SnapClient(settings, transport=httpx.MockTransport(focus_handler), sleep=lambda s: None),
                         state_dir=tmp_path / "st")
    eng.sweep("rule", under="./src")
    assert all(p.startswith("src/") for p in seen_files) and "src_old/legacy.py" not in seen_files


def test_skeleton_match_case_tokens_read_and_ledger_cap(tmp_path: Path) -> None:
    src = "def outer(x):\n    match x:\n        case 1:\n            def inner():\n                return 1\n"
    ol = outline_file("m.py", src)
    assert {u.qualname for u in ol.functions} == {"outer", "outer.inner"}

    brief_like = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=2_540_000))
    assert tokens_read(brief_like) == 2_540_000
    assert tokens_read(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=0))) == 0

    led = Ledger(tmp_path / "l.jsonl", max_memory=5)
    for i in range(12):
        led.record("snap", i=i)
    assert len(led.entries) == 5 and len(list(led.iter_file())) == 12


def test_cli_verify_exists_and_uses_root_dotenv(tmp_path: Path, monkeypatch) -> None:
    r = tmp_path / "r"
    write(r, "a.py", "x = 1\n")
    (r / ".env").write_text("SUBQ_API_KEY=sk-subq-" + "q" * 24 + "\n")
    monkeypatch.delenv("SUBQ_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    # verify exits 0 on non-git repo (returns abstained brief) rather than exit 2 for missing key
    res = CliRunner().invoke(app, ["verify", "--root", str(r), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["abstained"] is True and data["verdict"] == "revise"


def test_pack_budget_fallback_uses_focus_pack(tmp_path: Path, settings) -> None:
    r = tmp_path / "huge"
    write(r, "pkg/a.py", "def alpha():\n" + "    x = 1\n" * 80)
    write(r, "pkg/b.py", "def beta():\n" + "    y = 2\n" * 80)
    payload = {"abstain": False, "abstain_reason": "", "summary": "Found alpha.", "findings": [], "plan_steps": []}
    sav = SavantClient(settings, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json=chat_completion(json.dumps(payload)))), sleep=lambda s: None)
    snp = SnapClient(settings, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, json={"answers": {k: {"type": "noul", "noul": 0.9} for k in json.loads(req.content)["questions"]}, "usage": {"input_tokens": 10}})),
        sleep=lambda s: None)
    eng = ZeroGrepEngine(r, settings=settings, savant=sav, snap=snp,
                         pack_config=PackConfig(root=r, max_tokens=50), state_dir=tmp_path / "st")
    brief = eng.surgical_brief("fix alpha")
    assert brief.cache.get("mode") == "focus_pack_fallback"
