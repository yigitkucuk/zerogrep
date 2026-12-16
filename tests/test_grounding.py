from __future__ import annotations

from pathlib import Path

from conftest import git, write

from zerogrep.verify.grounding import Citation, CitationStatus, GroundingVerifier, find_quote, quote_lines


def v(repo: Path, **kw) -> GroundingVerifier:
    return GroundingVerifier(repo, **kw)


def test_exact_quote_in_range_strips_line_prefixes(repo: Path) -> None:
    gv = v(repo)
    c = Citation(file="pkg/app.py", start_line=13, end_line=15, symbol="Router.add_route",
                 quote="13|     def add_route(self, path: str, handler) -> None:\n14|         if not path.startswith(\"/\"):")
    r = gv.verify(c)
    assert r.status == CitationStatus.EXACT, r.reason
    assert (r.start_line, r.end_line) == (13, 15)
    assert r.evidence == "quote"


def test_shifted_within_window_is_reanchored(repo: Path) -> None:
    gv = v(repo)
    r = gv.verify(Citation(file="./pkg/app.py", start_line=30, end_line=31, quote="def helper(x: int) -> int:"))
    assert r.status == CitationStatus.SHIFTED
    lines = (repo / "pkg/app.py").read_text().split("\n")
    assert lines[r.start_line - 1].startswith("def helper")
    assert r.original_start == 30


def test_relocated_after_live_edit(repo: Path) -> None:
    write(repo, "pkg/app.py", "\n" * 80 + (repo / "pkg/app.py").read_text())
    r = v(repo).verify(Citation(file="pkg/app.py", start_line=24, end_line=25,
                                quote='raise ValueError("paths must start with /")'))
    assert r.status == CitationStatus.SHIFTED and r.start_line > 80


def test_ungrounded_cases(repo: Path) -> None:
    gv = v(repo)
    assert gv.verify(Citation(file="pkg/nope.py", start_line=1, end_line=2, quote="x")).status == "UNGROUNDED"
    r = gv.verify(Citation(file="pkg/app.py", start_line=5, end_line=8, quote="def imaginary_function(arg):"))
    assert r.status == CitationStatus.UNGROUNDED and "quote" in r.reason
    r2 = gv.verify(Citation(file="pkg/app.py", start_line=24, end_line=25, symbol="does_not_exist",
                            quote="def helper(x: int) -> int:"))
    assert r2.status == CitationStatus.UNGROUNDED and "symbol" in r2.reason
    r3 = gv.verify(Citation(file="pkg/app.py", start_line=500, end_line=510))
    assert r3.status == CitationStatus.UNGROUNDED


def test_symbol_only_uses_ast(repo: Path) -> None:
    r = v(repo).verify(Citation(file="pkg/app.py", start_line=1, end_line=1, symbol="Router.dispatch"))
    assert r.status == CitationStatus.SHIFTED and r.evidence == "symbol"
    lines = (repo / "pkg/app.py").read_text().split("\n")
    assert "def dispatch" in lines[r.start_line - 1]
    r2 = v(repo).verify(Citation(file="pkg/app.py", start_line=5, end_line=5, symbol="MAX_ITEMS"))
    assert r2.status == CitationStatus.EXACT


def test_path_traversal_and_absolute_paths_blocked(repo: Path, tmp_path: Path) -> None:
    write(tmp_path, "outside.py", "secret = 1\n")
    gv = v(repo)
    assert gv.verify(Citation(file="../outside.py", start_line=1, end_line=1, quote="secret = 1")).status == \
        CitationStatus.UNGROUNDED
    assert gv.resolve(str(tmp_path / "outside.py")) is None


def test_extra_repo_resolution(repo: Path, tmp_path: Path) -> None:
    lib = tmp_path / "libx"
    write(lib, "libx/core.py", "def core():\n    return 1\n")
    gv = GroundingVerifier(repo, {"libx": lib})
    r = gv.verify(Citation(file="libx/libx/core.py", start_line=1, end_line=2, quote="def core():"))
    assert r.status == CitationStatus.EXACT and r.file == "libx/libx/core.py"
    r2 = gv.verify(Citation(file="libx/core.py", start_line=1, end_line=2, quote="def core():"))
    assert r2.status == CitationStatus.EXACT and r2.file == "libx/libx/core.py"


def test_verify_all_stats_and_snippets(repo: Path) -> None:
    gv = v(repo, context_lines=2)
    res = gv.verify_all([
        Citation(file="pkg/util.py", start_line=1, end_line=2, quote="def slugify(text: str) -> str:"),
        Citation(file="pkg/util.py", start_line=40, end_line=41, quote="def clamp(value: int, lo: int = 0, hi: int = 100) -> int:"),
        Citation(file="pkg/ghost.py", start_line=1, end_line=1, quote="ghost"),
    ])
    assert (res.stats.exact, res.stats.shifted, res.stats.stripped) == (1, 1, 1)
    assert res.stats.grounding_rate == round(2 / 3, 4)
    assert res.verified[0].snippet and "1| def slugify" in res.verified[0].snippet
    assert len(res.stripped) == 1


def test_find_quote_multiline_and_partial() -> None:
    lines = ["def f():", "", "    a = 1", "    return a + 2", "x"]
    assert find_quote(lines, quote_lines("a = 1\nreturn a"), 0, 4) == (3, 4)
    assert find_quote(lines, quote_lines("a = 1\nreturn b"), 0, 4) is None


def test_commit_verification(repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD").strip()
    gv = v(repo)
    assert gv.verify_commit(head[:12]) == head
    assert gv.verify_commit("deadbeefdead") is None
    assert gv.verify_commit("not-a-hash") is None


def test_snippet_hydrates_full_python_function_body_and_caps_huge_functions(repo: Path) -> None:
    from zerogrep.config import BRIEF_MAX_SNIPPET_TOKENS, GROUNDING_CONTEXT_LINES
    from zerogrep.tools.primitives import PRIMITIVE_DEFAULT_EFFORT

    assert GROUNDING_CONTEXT_LINES == 20 and BRIEF_MAX_SNIPPET_TOKENS == 6_000
    assert PRIMITIVE_DEFAULT_EFFORT["surgical_brief"] == "low"
    assert PRIMITIVE_DEFAULT_EFFORT["blast_radius"] == "high"
    assert PRIMITIVE_DEFAULT_EFFORT["check_invariants"] == "high"
    assert PRIMITIVE_DEFAULT_EFFORT["git_archaeology"] == "high"

    body = "\n".join(f"    x += {i}" for i in range(45))
    big_body = "\n".join(f"    y += {i}" for i in range(180))
    src = (
        "def dec(fn):\n    return fn\n\n"
        "@dec\n"
        "def medium_fn(x: int) -> int:\n"
        f"{body}\n"
        "    return x\n\n"
        "def huge_fn(y: int) -> int:\n"
        f"{big_body}\n"
        "    return y\n"
    )
    write(repo, "pkg/funcs.py", src)
    gv = v(repo)
    res = gv.verify_all([
        Citation(file="pkg/funcs.py", start_line=15, end_line=16, quote="x += 9"),
        Citation(file="pkg/funcs.py", start_line=150, end_line=151, quote="y += 95"),
    ])
    snip_med = res.verified[0].snippet or ""
    assert "@dec" in snip_med and "def medium_fn(x: int) -> int:" in snip_med and "return x" in snip_med
    snip_huge = res.verified[1].snippet or ""
    assert "y += 95" in snip_huge and len(snip_huge.splitlines()) <= gv.max_snippet_lines
