from __future__ import annotations

import re
from pathlib import Path

import pytest
from conftest import git, write

from zerogrep.packer.canonical import (
    T1,
    T2,
    T3,
    T4,
    ExtraRepo,
    PackBudgetError,
    PackConfig,
    classify,
    pack,
    parse_snapshot_files,
)
from zerogrep.packer.secrets import list_repo_files, redact_secrets, to_lines
from zerogrep.tokens import TokenCounter

COUNTER = TokenCounter(multiplier=1.08)


def test_pack_is_deterministic(repo: Path) -> None:
    a = pack(PackConfig(root=repo), COUNTER)
    b = pack(PackConfig(root=repo), COUNTER)
    assert a.sha256 == b.sha256
    assert a.body == b.body
    # No absolute paths or machine-specific data inside the snapshot.
    assert str(repo) not in a.body
    assert str(Path.home()) not in a.body


def test_sha_changes_with_content(repo: Path) -> None:
    a = pack(PackConfig(root=repo), COUNTER)
    write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text() + "\nX = 1\n")
    b = pack(PackConfig(root=repo), COUNTER)
    assert a.sha256 != b.sha256


def test_hygiene_rules(repo: Path) -> None:
    res = pack(PackConfig(root=repo), COUNTER)
    paths = set(res.files)
    assert "pkg/app.py" in paths and "tests/test_app.py" in paths
    assert ".env.example" in paths
    for banned in (".env", "uv.lock", "pkg/blob.bin", "static/app.min.js", "debug.log", "ignored_dir/secret.py"):
        assert banned not in paths, banned
    assert "sk-live-should-never-be-packed" not in res.body
    # Inline key redacted, other lines untouched, line count preserved.
    cfg = res.files["pkg/config.py"]
    assert "[REDACTED:openai_or_anthropic_key]" in cfg and "TIMEOUT = 30" in cfg
    assert len(to_lines(cfg)) == len(to_lines((repo / "pkg/config.py").read_text()))


def test_nested_gitignore_without_git(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    write(root, "a.py", "x=1\n")
    write(root, ".gitignore", "*.tmp\n")
    write(root, "sub/.gitignore", "private/\nlocal.py\n")
    write(root, "sub/keep.py", "y=1\n")
    write(root, "sub/local.py", "z=1\n")
    write(root, "sub/private/p.py", "p=1\n")
    write(root, "junk.tmp", "j\n")
    write(root, "node_modules/x/index.js", "1\n")
    files, _ = list_repo_files(root)
    assert "a.py" in files and "sub/keep.py" in files
    assert "sub/local.py" not in files and "sub/private/p.py" not in files
    assert "junk.tmp" not in files and not any(f.startswith("node_modules") for f in files)


def test_private_key_redaction_preserves_lines() -> None:
    text = "a\n-----BEGIN RSA PRIVATE KEY-----\nMIIabc\nMIIdef\n-----END RSA PRIVATE KEY-----\nb"
    red, counts = redact_secrets(text)
    assert counts["private_key"] == 1
    assert "MIIabc" not in red and red.count("\n") == text.count("\n")
    other, c2 = redact_secrets("token = 'ghp_" + "a" * 36 + "' ; aws = 'AKIAABCDEFGHIJKLMNOP'")
    assert c2["github_token"] == 1 and c2["aws_access_key"] == 1 and "ghp_" not in other
    subq, c3 = redact_secrets("SUBQ_API_KEY = 'sk-subq-" + "abc123def456ghij7890" + "'")
    assert c3["subq_api_key"] == 1 and "sk-subq-" not in subq and "[REDACTED:subq_api_key]" in subq


def test_tiers_order_and_line_numbering(repo: Path) -> None:
    res = pack(PackConfig(root=repo), COUNTER)
    body = res.body
    positions = [body.index(f"<{t}>") for t in (T1, T2, T3, T4)]
    assert positions == sorted(positions)
    assert classify("tests/test_app.py") == T3
    assert classify("README.md") == T1 and classify("pyproject.toml") == T1
    assert classify("pkg/app.py") == T2
    assert classify(".github/workflows/ci.yml") == T1
    assert '<file path="pkg/app.py" tier="source"' in body
    assert "\n1| \"\"\"Tiny app used by the ZeroGrep test-suite.\"\"\"\n" in body
    src_section = body[body.index(f"<{T2}>"):body.index(f"</{T2}>")]
    paths = re.findall(r'<file path="([^"]+)"', src_section)
    assert paths == sorted(paths)


def test_git_history_chronological_and_code_only(repo: Path) -> None:
    res = pack(PackConfig(root=repo, history_code_commits_only=True), COUNTER)
    hist = res.body[res.body.index(f"<{T4}>"):res.body.index(f"</{T4}>")]
    subjects = re.findall(r'<commit hash="[0-9a-f]{12}" date="[0-9-]+">\n(.*)', hist)
    assert subjects == ["Initial router", "Add util helpers and tests"]  # docs-only commit skipped
    assert "key_diff:" in hist and "+class Router:" in hist
    all_hist = pack(PackConfig(root=repo, history_code_commits_only=False), COUNTER)
    assert "Docs only change" in all_hist.body


def test_snapshot_roundtrip(repo: Path) -> None:
    res = pack(PackConfig(root=repo), COUNTER)
    parsed = parse_snapshot_files(res.body)
    assert set(parsed) == set(res.files)
    for k, v in res.files.items():
        assert parsed[k] == v.rstrip("\n") or parsed[k] == v


def test_budget_trims_history_then_tests_then_docs(repo: Path) -> None:
    full = pack(PackConfig(root=repo), COUNTER)
    hist_tokens = full.manifest.tiers[T4]["est_tokens"]
    # Budget just below the full size: only git history should go.
    res = pack(PackConfig(root=repo, max_tokens=full.manifest.est_tokens - 5), COUNTER)
    assert res.manifest.dropped["commits"] >= 1
    assert res.manifest.dropped["tests"] == 0
    # Budget far below: history, tests and prose docs are dropped deterministically.
    src_only = full.manifest.est_tokens - hist_tokens - full.manifest.tiers[T3]["est_tokens"] - 1
    res2 = pack(PackConfig(root=repo, max_tokens=src_only), COUNTER)
    assert res2.manifest.dropped["commits"] == 2
    assert res2.manifest.dropped["tests"] == 1
    assert "docs/notes.md" in res2.manifest.dropped["paths"]
    assert "tests/test_app.py" in res2.manifest.excluded_paths
    res3 = pack(PackConfig(root=repo, max_tokens=src_only), COUNTER)
    assert res2.sha256 == res3.sha256
    with pytest.raises(PackBudgetError):
        pack(PackConfig(root=repo, max_tokens=50), COUNTER)


def test_extra_repos_are_prefixed(repo: Path, tmp_path: Path) -> None:
    lib = tmp_path / "libx"
    lib.mkdir()
    git(lib, "init", "-q", "-b", "main")
    write(lib, "libx/core.py", "def core():\n    return 1\n")
    git(lib, "add", "-A")
    git(lib, "commit", "-q", "-m", "core")
    res = pack(PackConfig(root=repo, extra_repos=[ExtraRepo("libx", lib, max_commits=5)]), COUNTER)
    assert '<repo name="libx"' in res.body
    assert "libx/libx/core.py" in res.files
    assert '<file path="libx/libx/core.py" tier="extra-source"' in res.body
    assert "<repo_history>" in res.body


def test_token_estimate_uses_multiplier(repo: Path) -> None:
    a = pack(PackConfig(root=repo), TokenCounter(multiplier=1.0))
    b = pack(PackConfig(root=repo), TokenCounter(multiplier=2.0))
    assert a.sha256 == b.sha256  # estimation never changes the bytes
    assert abs(b.manifest.est_tokens - 2 * a.manifest.est_tokens) <= 2
