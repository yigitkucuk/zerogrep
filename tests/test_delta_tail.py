from __future__ import annotations

from pathlib import Path

from conftest import write

from zerogrep.cache.delta_tail import SYSTEM_PROMPT, RepoRAMSession
from zerogrep.packer.canonical import PackConfig
from zerogrep.tokens import TokenCounter

COUNTER = TokenCounter(multiplier=1.08)


def _session(repo: Path, tmp_path: Path, **kw) -> RepoRAMSession:
    return RepoRAMSession.create(PackConfig(root=repo), tmp_path / "state", COUNTER, **kw)


def test_prefix_is_byte_identical_across_edits(repo: Path, tmp_path: Path) -> None:
    s = _session(repo, tmp_path)
    m0 = s.build_messages("<query>q0</query>")
    sha0 = s.prefix_sha256()
    for i in range(3):
        write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text() + f"\nEDIT_{i} = {i}\n")
        assert s.refresh() is not None
        m = s.build_messages(f"<query>q{i}</query>")
        assert m[0] == m0[0] and m[1] == m0[1]  # messages[0..1] never mutate
        assert s.prefix_sha256() == sha0
    assert m0[0]["content"] == SYSTEM_PROMPT
    assert m0[1]["content"].startswith(f'<base_snapshot sha256="{s.base_sha256}">')


def test_lww_revisions_are_cumulative_against_base(repo: Path, tmp_path: Path) -> None:
    s = _session(repo, tmp_path)
    assert s.refresh() is None  # clean tree -> no delta
    write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text().replace("hi: int = 100", "hi: int = 250"))
    d1 = s.refresh()
    assert d1 and d1.rev == 1 and d1.changed_files == ["pkg/util.py"]
    assert "-def clamp(value: int, lo: int = 0, hi: int = 100) -> int:" in d1.diff_text
    assert "+def clamp(value: int, lo: int = 0, hi: int = 250) -> int:" in d1.diff_text
    assert s.refresh() is None  # unchanged since rev 1
    write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text().replace("hi: int = 250", "hi: int = 999"))
    d2 = s.refresh()
    assert d2 and d2.rev == 2
    # rev 2 is a full diff against the BASE (100 -> 999), so the highest rev alone is authoritative.
    assert "-def clamp(value: int, lo: int = 0, hi: int = 100) -> int:" in d2.diff_text
    assert "+def clamp(value: int, lo: int = 0, hi: int = 999) -> int:" in d2.diff_text
    tail = s.build_messages("<query>Q</query>")[2]["content"]
    assert tail.index('<delta rev="1"') < tail.index('<delta rev="2"') < tail.index("<query>")


def test_revert_delete_and_new_files(repo: Path, tmp_path: Path) -> None:
    s = _session(repo, tmp_path)
    original = (repo / "pkg/util.py").read_text()
    write(repo, "pkg/util.py", original + "\nY = 2\n")
    assert s.refresh().rev == 1
    write(repo, "pkg/util.py", original)
    d = s.refresh()
    assert d and "reverted: file is identical to the base snapshot" in d.diff_text
    (repo / "pkg/app.py").unlink()
    write(repo, "pkg/new_mod.py", "def brand_new():\n    return 7\n")
    d3 = s.refresh()
    assert d3 and set(d3.changed_files) == {"pkg/app.py", "pkg/new_mod.py"}
    assert "+++ /dev/null" in d3.diff_text and "--- /dev/null" in d3.diff_text
    assert s.refresh() is None


def test_overrides_and_persistence(repo: Path, tmp_path: Path) -> None:
    s = _session(repo, tmp_path)
    sha = s.prefix_sha256()
    d = s.refresh(overrides={"pkg/app.py": (repo / "pkg/app.py").read_text().replace("* 2", "* 3")})
    assert d and d.changed_files == ["pkg/app.py"]
    s.record_usage(prompt_tokens=1_000_000, cached_tokens=990_000, completion_tokens=1000)
    s.save()
    loaded = RepoRAMSession.load(tmp_path / "state", COUNTER)
    assert loaded.prefix_sha256() == sha
    assert loaded.base_message == s.base_message
    assert [x.rev for x in loaded.deltas] == [1]
    assert loaded.status()["session_cache_hit_rate"] == 0.99
    # The override is not on disk, so the live tree now differs from rev 1 -> rev 2 reverts it.
    d2 = loaded.refresh()
    assert d2 and d2.rev == 2 and "reverted" in d2.diff_text
    st = loaded.status()
    assert st["base_tokens"] > 0 and st["delta_rev"] == 2 and st["estimated_savings_usd"] > 0


def test_compaction_policy(repo: Path, tmp_path: Path) -> None:
    s = _session(repo, tmp_path, compaction_threshold=10, max_deltas=30)
    assert not s.needs_compaction
    write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text() + "\n" + "Z = 3\n" * 20)
    s.refresh()
    assert s.needs_compaction
    old = s.base_sha256
    s.compact_snapshot()
    assert s.base_sha256 != old and s.deltas == [] and not s.needs_compaction
    s2 = _session(repo, tmp_path, compaction_threshold=10**9, max_deltas=2)
    for i in range(3):
        write(repo, "pkg/util.py", (repo / "pkg/util.py").read_text() + f"\nW{i} = 1\n")
        s2.refresh()
    assert s2.needs_compaction


def test_dropped_paths_are_ignored(repo: Path, tmp_path: Path) -> None:
    from zerogrep.packer.canonical import pack

    full = pack(PackConfig(root=repo), COUNTER)
    budget = full.manifest.est_tokens - full.manifest.tiers["T4_GIT_HISTORY"]["est_tokens"] \
        - full.manifest.tiers["T3_TESTS"]["est_tokens"] - 1
    s = RepoRAMSession.create(PackConfig(root=repo, max_tokens=budget), tmp_path / "st2", COUNTER)
    assert "tests/test_app.py" in s.manifest.excluded_paths
    write(repo, "tests/test_app.py", (repo / "tests/test_app.py").read_text() + "\n# edit\n")
    assert s.refresh() is None
