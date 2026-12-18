"""Gate 1 - deterministic local citation verifier & slicer.

Every `{file, start_line, end_line, symbol, quote}` a model returns is checked against the
live working tree:

  EXACT       quote found inside [start_line, end_line] (and, for .py files, the symbol
              exists in the AST / file text)
  SHIFTED     quote found within +/-25 lines, or uniquely elsewhere in the file after a
              live edit -> re-anchored to the real disk line numbers
  UNGROUNDED  file missing, quote/symbol not on disk -> dropped (quarantined)

Only verified citations reach the coding agent, each hydrated with a short verbatim
snippet read from disk.
"""

from __future__ import annotations

import ast
import re
import subprocess
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field

from zerogrep.config import (
    BRIEF_MAX_SNIPPET_TOKENS,
    GROUNDING_CONTEXT_LINES,
    GROUNDING_MAX_SNIPPET_LINES,
    GROUNDING_SHIFT_WINDOW,
)
from zerogrep.packer.secrets import is_secret_filename, read_text_file, redact_secrets, to_lines

_LINE_PREFIX = re.compile(r"^\s*\d+\s*\|\s?")
_WS = re.compile(r"\s+")
_MIN_QUOTE_CHARS = 4
_MIN_RELOCATE_CHARS = 12


class CitationStatus(StrEnum):
    EXACT = "EXACT"
    SHIFTED = "SHIFTED"
    UNGROUNDED = "UNGROUNDED"


class Citation(BaseModel):
    file: str
    start_line: int = 0
    end_line: int = 0
    symbol: str = ""
    quote: str = ""
    why: str = ""


class VerifiedCitation(Citation):
    status: CitationStatus
    original_start: int = 0
    original_end: int = 0
    resolved_path: str = ""
    evidence: str = ""  # quote | symbol | range_only
    snippet: str | None = None
    reason: str = ""


class GroundingStats(BaseModel):
    total_raw: int = 0
    exact: int = 0
    shifted: int = 0
    stripped: int = 0
    grounding_rate: float = 0.0
    commits_raw: int = 0
    commits_verified: int = 0
    commits_stripped: int = 0

    def add(self, other: GroundingStats) -> None:
        for f in ("total_raw", "exact", "shifted", "stripped", "commits_raw", "commits_verified",
                  "commits_stripped"):
            setattr(self, f, getattr(self, f) + getattr(other, f))
        self.finalize()

    def finalize(self) -> GroundingStats:
        self.grounding_rate = round((self.exact + self.shifted) / self.total_raw, 4) if self.total_raw else 1.0
        return self


class GroundingResult(BaseModel):
    verified: list[VerifiedCitation] = Field(default_factory=list)
    stripped: list[VerifiedCitation] = Field(default_factory=list)
    stats: GroundingStats = Field(default_factory=GroundingStats)


def normalize(s: str) -> str:
    return _WS.sub(" ", s).strip()


def quote_lines(quote: str) -> list[str]:
    out = []
    for line in (quote or "").replace("\r\n", "\n").split("\n"):
        line = _LINE_PREFIX.sub("", line) if _LINE_PREFIX.match(line) else line
        n = normalize(line)
        if n and n not in ("...", "…"):
            out.append(n)
    return out


def find_quote(lines: list[str], qlines: list[str], lo: int, hi: int) -> tuple[int, int] | None:
    """Find the quote (list of normalized lines) whose first line starts at a 0-based index in
    [lo, hi]. Middle lines must match whole disk lines; first/last may be partial. Blank disk
    lines are skipped. Returns 1-based (start, end) or None."""
    if not qlines:
        return None
    norm = [normalize(x) for x in lines]
    lo, hi = max(0, lo), min(len(lines) - 1, hi)
    for i in range(lo, hi + 1):
        if not norm[i] or qlines[0] not in norm[i]:
            continue
        if len(qlines) == 1:
            return i + 1, i + 1
        k = i + 1
        ok = True
        for j, q in enumerate(qlines[1:], 1):
            while k < len(norm) and not norm[k]:
                k += 1
            if k >= len(norm):
                ok = False
                break
            last = j == len(qlines) - 1
            if not ((q in norm[k]) if last else (q == norm[k])):
                ok = False
                break
            k += 1
        if ok:
            return i + 1, k
    return None


def _find_all(lines: list[str], qlines: list[str]) -> list[tuple[int, int]]:
    hits = []
    i = 0
    while i < len(lines):
        r = find_quote(lines, qlines, i, len(lines) - 1)
        if r is None:
            break
        hits.append(r)
        i = r[0]  # continue after this start (r[0] is 1-based => next 0-based index)
    return hits


@lru_cache(maxsize=512)
def _python_symbols(text: str) -> tuple[dict[str, tuple[int, int]], bool]:
    """Map of symbol -> (start, end) lines from the Python AST, incl. Class.method names."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return {}, False
    out: dict[str, tuple[int, int]] = {}

    def visit(node: ast.AST, prefix: str = "") -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                name = f"{prefix}{child.name}"
                span = (child.lineno, getattr(child, "end_lineno", child.lineno) or child.lineno)
                out.setdefault(name, span)
                out.setdefault(child.name, span)
                visit(child, name + ".")
            elif isinstance(child, ast.Assign | ast.AnnAssign | ast.AugAssign):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                for t in targets:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name):
                            span = (child.lineno, getattr(child, "end_lineno", child.lineno) or child.lineno)
                            out.setdefault(f"{prefix}{n.id}", span)
                            out.setdefault(n.id, span)
            elif isinstance(child, ast.Import | ast.ImportFrom):
                for a in child.names:
                    nm = (a.asname or a.name).split(".")[0]
                    out.setdefault(nm, (child.lineno, child.lineno))
            else:
                visit(child, prefix)

    visit(tree)
    return out, True


@lru_cache(maxsize=512)
def _python_function_spans(text: str) -> tuple[tuple[int, int, int], ...]:
    """Return (first_line_incl_decorators, def_line, end_line) for every Python def/async def."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return ()
    spans: list[tuple[int, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            first = min([d.lineno for d in node.decorator_list] + [node.lineno])
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            spans.append((first, node.lineno, end))
    return tuple(spans)


def _enclosing_function_span(text: str, start_line: int, end_line: int) -> tuple[int, int] | None:
    """Return the innermost Python function (first_line, end_line) enclosing [start_line, end_line]."""
    spans = _python_function_spans(text)
    if not spans:
        return None
    full = [s for s in spans if s[0] <= start_line and end_line <= s[2]]
    cands = full or [s for s in spans if s[0] <= start_line <= s[2]]
    if not cands:
        return None
    best = min(cands, key=lambda s: (s[2] - s[0], -s[0]))
    return best[0], best[2]


class GroundingVerifier:
    def __init__(self, root: Path, extra_repos: dict[str, Path] | None = None,
                 shift_window: int = GROUNDING_SHIFT_WINDOW, context_lines: int = GROUNDING_CONTEXT_LINES,
                 max_snippet_tokens: int = BRIEF_MAX_SNIPPET_TOKENS,
                 max_snippet_lines: int = GROUNDING_MAX_SNIPPET_LINES) -> None:
        self.root = Path(root).resolve()
        self.extra = {k: Path(v).resolve() for k, v in (extra_repos or {}).items()}
        self.shift_window = shift_window
        self.context_lines = context_lines
        self.max_snippet_tokens = max_snippet_tokens
        self.max_snippet_lines = max_snippet_lines
        self._file_cache: dict[Path, list[str] | None] = {}

    # ---------------------------------------------------------------- path resolution
    @staticmethod
    def _clean(path: str) -> str:
        p = (path or "").strip().strip("`'\"").replace("\\", "/")
        p = re.sub(r":\d+(-\d+)?$", "", p)
        while p.startswith("./") and len(p) > 2:
            p = p[2:]
        return p.lstrip("/")

    def _within(self, base: Path, rel: str) -> Path | None:
        if is_secret_filename(Path(rel).name):
            return None
        try:
            cand = (base / rel).resolve()
            cand.relative_to(base)
        except (ValueError, OSError):
            return None
        return cand if cand.is_file() else None

    def _resolve_one(self, rel: str) -> tuple[Path, str] | None:
        if not rel or ".." in Path(rel).parts:
            return None
        head, _, rest = rel.partition("/")
        if head in self.extra and rest:
            p = self._within(self.extra[head], rest)
            if p:
                return p, rel
        p = self._within(self.root, rel)
        if p:
            return p, rel
        for name, base in self.extra.items():  # tolerate a missing repo-name prefix
            p = self._within(base, rel)
            if p:
                return p, f"{name}/{rel}"
        return None

    def resolve(self, path: str) -> tuple[Path, str] | None:
        """Return (absolute path, canonical snapshot path) or None. Never escapes the roots."""
        rel = self._clean(path)
        hit = self._resolve_one(rel)
        if hit is not None:
            return hit
        # Fall back to stripping git diff `a/`/`b/` prefixes only when the literal path does not exist.
        if rel.startswith(("a/", "b/")) and len(rel) > 2:
            return self._resolve_one(rel[2:])
        return None

    def read_lines(self, abspath: Path) -> list[str] | None:
        if abspath not in self._file_cache:
            text, reason = read_text_file(abspath)
            if text is not None and not reason:
                text, _ = redact_secrets(text)
                self._file_cache[abspath] = to_lines(text)
            else:
                self._file_cache[abspath] = None
        return self._file_cache[abspath]

    def invalidate(self) -> None:
        self._file_cache.clear()

    # ---------------------------------------------------------------- verification
    def verify(self, c: Citation) -> VerifiedCitation:
        start, end = int(c.start_line or 0), int(c.end_line or 0)
        if end and start and end < start:
            start, end = end, start
        base = VerifiedCitation(**c.model_dump(), status=CitationStatus.UNGROUNDED,
                                original_start=c.start_line, original_end=c.end_line)
        resolved = self.resolve(c.file)
        if resolved is None:
            base.reason = "file not found in working tree"
            return base
        abspath, canon = resolved
        base.resolved_path = canon
        base.file = canon
        lines = self.read_lines(abspath)
        if lines is None:
            base.reason = "file unreadable or binary"
            return base
        n = len(lines)
        qlines = quote_lines(c.quote)
        qtext = " ".join(qlines)
        symbol = (c.symbol or "").strip().strip("`").removesuffix("()")
        if not start:
            start = 1
        if not end:
            end = start

        if qlines and len(qtext) >= _MIN_QUOTE_CHARS:
            hit = find_quote(lines, qlines, start - 1, min(end, n) - 1) if start <= n else None
            if hit:
                status = CitationStatus.EXACT
                new_start, new_end = start, min(max(end, hit[1]), n)
            else:
                w = self.shift_window
                hit = find_quote(lines, qlines, start - 1 - w, end - 1 + w)
                if hit is None and len(qtext) >= _MIN_RELOCATE_CHARS:
                    hits = _find_all(lines, qlines)
                    hit = hits[0] if len(hits) == 1 else None
                if hit is None:
                    base.reason = "quote not found on disk"
                    return base
                status = CitationStatus.SHIFTED
                span = max(0, end - start)
                new_start, new_end = hit[0], max(hit[1], min(n, hit[0] + min(span, 60)))
            if symbol and not self._symbol_present(abspath, lines, symbol):
                base.reason = f"symbol {symbol!r} not found in file"
                return base
            base.status, base.start_line, base.end_line, base.evidence = status, new_start, new_end, "quote"
            return base

        if symbol:
            span = self._symbol_span(abspath, lines, symbol)
            if span is None:
                base.reason = f"symbol {symbol!r} not found in file"
                return base
            s0, e0 = span
            if start <= s0 <= end or s0 <= start <= e0:
                base.status = CitationStatus.EXACT
                base.start_line, base.end_line = max(1, min(start, s0)), min(n, max(end, s0))
            else:
                base.status = CitationStatus.SHIFTED
                base.start_line, base.end_line = s0, min(e0, s0 + 60)
            base.evidence = "symbol"
            return base

        if 1 <= start <= n:
            base.status = CitationStatus.SHIFTED
            base.start_line, base.end_line = start, min(max(end, start), n)
            base.evidence = "range_only"
            base.reason = "line range in bounds; no quote or symbol provided"
            return base
        base.reason = "line range outside file and no quote/symbol to re-anchor"
        return base

    def _symbol_span(self, abspath: Path, lines: list[str], symbol: str) -> tuple[int, int] | None:
        if abspath.suffix == ".py":
            table, ok = _python_symbols("\n".join(lines))
            if ok:
                if symbol in table:
                    return table[symbol]
                if "." in symbol:
                    # Allow module-prefixed names (e.g. `pkg.app.Router.dispatch` -> `Router.dispatch`)
                    # without confusing `Foo.bar` with `Baz.bar`.
                    parts = symbol.split(".")
                    path_tokens = {p.lower() for p in (*abspath.parts[:-1], abspath.stem)}
                    for i in range(1, len(parts)):
                        if i == len(parts) - 1 and parts[0].lower() not in path_tokens:
                            break
                        cand = ".".join(parts[i:])
                        if cand in table:
                            return table[cand]
                return None
        leaf = re.escape(symbol.split(".")[-1])
        pat = re.compile(rf"\b(?:def|class|function|func|fn|const|let|var|type|interface|struct|enum)\s+{leaf}\b")
        for i, line in enumerate(lines, 1):
            if pat.search(line):
                return i, i
        if abspath.suffix == ".py" and "." in symbol:
            return None
        word = re.compile(rf"\b{leaf}\b")
        for i, line in enumerate(lines, 1):
            stripped = line.lstrip()
            if stripped.startswith(("#", "//", "/*", "*")):
                continue
            if word.search(line):
                return i, i
        return None

    def _symbol_present(self, abspath: Path, lines: list[str], symbol: str) -> bool:
        return self._symbol_span(abspath, lines, symbol) is not None

    # ---------------------------------------------------------------- snippets
    def snippet_bounds(self, v: VerifiedCitation) -> tuple[int, int] | None:
        resolved = self.resolve(v.file)
        if not resolved:
            return None
        abspath = resolved[0]
        lines = self.read_lines(abspath) or []
        n = len(lines)
        if n == 0:
            return None
        lo = max(1, v.start_line - self.context_lines)
        hi = min(n, v.end_line + self.context_lines)
        if abspath.suffix in (".py", ".pyi"):
            fn_span = _enclosing_function_span("\n".join(lines), v.start_line, v.end_line)
            if fn_span is not None:
                fn_lo, fn_hi = max(1, fn_span[0]), min(n, fn_span[1])
                if fn_hi - fn_lo + 1 <= self.max_snippet_lines:
                    lo, hi = min(fn_lo, v.start_line), max(fn_hi, v.end_line)
                else:
                    lo = max(fn_lo, v.start_line - self.context_lines)
                    hi = min(fn_hi, v.end_line + self.context_lines)
                    pad = self.max_snippet_lines - (hi - lo + 1)
                    if pad > 0:
                        before = min(pad // 2, lo - fn_lo)
                        lo -= before
                        after = min(pad - before, fn_hi - hi)
                        hi += after
                        rem = self.max_snippet_lines - (hi - lo + 1)
                        if rem > 0:
                            lo = max(fn_lo, lo - rem)
        if hi - lo + 1 > self.max_snippet_lines:
            cited_len = max(1, v.end_line - v.start_line + 1)
            if cited_len >= self.max_snippet_lines:
                lo = max(1, v.start_line)
                hi = min(n, lo + self.max_snippet_lines - 1)
            else:
                extra = self.max_snippet_lines - cited_len
                lo = max(1, v.start_line - extra // 2)
                hi = min(n, lo + self.max_snippet_lines - 1)
                if hi < v.end_line:
                    hi = min(n, v.end_line)
                    lo = max(1, hi - self.max_snippet_lines + 1)
        return lo, hi

    def snippet(self, v: VerifiedCitation) -> str | None:
        resolved = self.resolve(v.file)
        if not resolved:
            return None
        bounds = self.snippet_bounds(v)
        if not bounds:
            return None
        lines = self.read_lines(resolved[0]) or []
        lo, hi = bounds
        width = len(str(hi))
        return "\n".join(f"{i:>{width}}| {lines[i - 1]}" for i in range(lo, hi + 1))

    def verify_all(self, citations: list[Citation], hydrate: bool = True,
                   snippet_budget_tokens: int | None = None,
                   seen_spans: set[tuple[str, int, int]] | None = None,
                   budget_state: list[int] | None = None) -> GroundingResult:
        res = GroundingResult()
        budget_chars = int((snippet_budget_tokens or self.max_snippet_tokens) * 3.5)
        used = budget_state[0] if budget_state is not None else 0
        seen = seen_spans if seen_spans is not None else set()
        for c in citations:
            v = self.verify(c)
            res.stats.total_raw += 1
            if v.status == CitationStatus.UNGROUNDED:
                res.stats.stripped += 1
                res.stripped.append(v)
                continue
            if v.status == CitationStatus.EXACT:
                res.stats.exact += 1
            else:
                res.stats.shifted += 1
            bounds = self.snippet_bounds(v) if hydrate else None
            key = (v.file, bounds[0], bounds[1]) if bounds else (v.file, v.start_line, v.end_line)
            if hydrate and key not in seen:
                snip = self.snippet(v)
                if snip and used + len(snip) <= budget_chars:
                    v.snippet = snip
                    used += len(snip)
                    seen.add(key)
            res.verified.append(v)
        if budget_state is not None:
            budget_state[0] = used
        res.stats.finalize()
        return res

    # ---------------------------------------------------------------- related tests
    def related_tests(self, symbols: list[str] | set[str], edited_files: list[str] | set[str] = (),
                      limit: int = 12) -> list[str]:
        """Deterministic, zero-API lookup of existing test files/node IDs pinning `symbols` or `edited_files`."""
        from zerogrep.packer.canonical import TEST_DIRS, TEST_FILE_RE

        terms: list[str] = []
        for s in symbols:
            clean = (s or "").strip().strip("`").removesuffix("()")
            leaf = clean.split(".")[-1]
            if len(leaf) >= 4 and not leaf.startswith("__"):
                terms.append(leaf)
        stems: list[str] = []
        for f in edited_files:
            stem = Path(f).stem
            if len(stem) >= 4 and stem not in ("__init__", "utils", "base", "types", "main"):
                stems.append(stem)
        terms = list(dict.fromkeys(terms))[:12]
        stems = list(dict.fromkeys(stems))[:6]
        if not terms and not stems:
            return []
        skip_dirs = {
            "node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__",
            ".tox", ".mypy_cache", ".pytest_cache", ".bench_cache", "target", "vendor",
        }
        import os

        test_paths: list[Path] = []
        for dname in sorted(TEST_DIRS):
            td = self.root / dname
            if not td.is_dir():
                continue
            for dp, dn, fn in os.walk(td):
                dn[:] = [d for d in dn if d not in skip_dirs and not d.startswith(".")]
                for fname in fn:
                    if TEST_FILE_RE.match(fname) and fname != "conftest.py":
                        test_paths.append(Path(dp) / fname)
        if not test_paths:
            # Also catch colocated test files (e.g. Go `*_test.go`, JS/TS `*.test.ts`, Rust/Python).
            for dp, dn, fn in os.walk(self.root):
                dn[:] = [d for d in dn if d not in skip_dirs and not d.startswith(".")]
                for fname in fn:
                    if TEST_FILE_RE.match(fname) and fname != "conftest.py":
                        test_paths.append(Path(dp) / fname)
        test_paths = sorted(set(test_paths))
        if not test_paths:
            return []
        # Whole-word matching + document-frequency rarity filter so generic names (e.g. FastAPI, post) don't flood results.
        term_re = {t: re.compile(rf"\b{re.escape(t)}\b") for t in terms}
        df: dict[str, int] = dict.fromkeys(terms, 0)
        file_texts: list[tuple[str, list[str], str]] = []
        for p in test_paths:
            try:
                rel = str(p.relative_to(self.root)).replace("\\", "/")
            except ValueError:
                continue
            lines = self.read_lines(p)
            if not lines:
                continue
            text = "\n".join(lines)
            file_texts.append((rel, lines, text))
            for t, pat in term_re.items():
                if pat.search(text):
                    df[t] += 1
        max_df = max(3, int(len(file_texts) * 0.25))
        rare_terms = [t for t in terms if 0 < df[t] <= max_df]
        if not rare_terms and not stems:
            rare_terms = [t for t in terms if df[t] > 0][:3]
        scored: list[tuple[int, str, str]] = []
        for rel, lines, text in file_texts:
            matched_terms = [t for t in rare_terms if term_re[t].search(text)]
            # Rarer symbols weigh more than common ones.
            file_hits = sum(max(1, 10 - int(10 * df[t] / max(1, len(file_texts)))) for t in matched_terms)
            file_hits += sum(3 for st in stems if st in rel)
            if file_hits == 0:
                continue
            if not rel.endswith(".py"):
                scored.append((file_hits, rel, rel))
                continue
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError):
                scored.append((file_hits, rel, rel))
                continue
            found_fn = False
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_"):
                    lo = max(0, node.lineno - 1)
                    hi = min(len(lines), getattr(node, "end_lineno", node.lineno) or node.lineno)
                    body = "\n".join(lines[lo:hi])
                    fn_hits = sum(3 for t in matched_terms if term_re[t].search(body)) + sum(2 for st in stems if st in rel)
                    if fn_hits > 0:
                        found_fn = True
                        scored.append((fn_hits * 10 + file_hits, f"{rel}::{node.name}", rel))
            if not found_fn:
                scored.append((file_hits, rel, rel))
        scored.sort(key=lambda x: (-x[0], x[1]))
        out: list[str] = []
        per_file: dict[str, int] = {}
        for _, node_id, rel in scored:
            if per_file.get(rel, 0) >= 3:
                continue
            per_file[rel] = per_file.get(rel, 0) + 1
            out.append(node_id)
            if len(out) >= limit:
                break
        return out

    # ---------------------------------------------------------------- commits
    def verify_commit(self, ref: str) -> str | None:
        """Return the full hash if `ref` names a real commit in the primary or an extra repo."""
        ref = (ref or "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{6,40}", ref):
            return None
        for base in (self.root, *self.extra.values()):
            try:
                out = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                                     cwd=base, capture_output=True, text=True, timeout=15)
            except (OSError, subprocess.SubprocessError):
                continue
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        return None
