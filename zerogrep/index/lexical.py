"""The lexical side of `locate`: BM25 over file bodies, plus the files and symbols a task names outright.

The skeleton sweep shows Snap signatures only, so whatever a task quotes from INSIDE a function body - an
error message, a constant, a keyword argument, a traceback frame - is invisible to it. A plain lexical
index sees exactly that, costs nothing and takes milliseconds. `Locator` adds these candidates to the ones
the skeleton sweep ranked highest before Snap re-judges every candidate on its full text, so the lexical
side can only nominate a file; it never decides.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath

from zerogrep.packer.canonical import CODE_EXTS

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_PATHISH = re.compile(r"[\w.\-]+(?:/[\w.\-]+)+")  # a/b/c.py - at least one slash
_DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")  # pkg.module.name
_DEFINED = re.compile(r"\b(?:def|class)\s+([A-Za-z_]\w*)")
# Outlines of other languages are the definition lines themselves (see outline_code.py). A name is what follows a
# definition keyword (Go's receiver skipped), what a const/let/var binds, or, on a line with neither, the
# identifier in front of the first parenthesis: `Map<String, Integer> counts() {`, `void Foo::bar(int x)`.
_CODE_DEFINED = re.compile(r"\b(?:class|func|fn|function|struct|enum|interface|type|trait|mod|module|object|protocol|"
                           r"extension|record|namespace|union|fun|def)\s+(?:\([^)]*\)\s*)?([A-Za-z_$][\w$]*)")
_CODE_BOUND = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=")
_CODE_CALLED = re.compile(r"([A-Za-z_$~][\w$~]*)\s*(?:<[^<>()]*>)?\s*\(")
_FILE_NAME = re.compile(r"[\w\-]+\.[A-Za-z]{1,4}\b")
_FILE_NAME_LONG = re.compile(r"[\w\-]+(?:\.[\w\-]+)*\.[A-Za-z][A-Za-z0-9]{0,7}\b")  # app.component.ts, Foo.swift
_STOP = frozenset("""
a an and are as at be been but by can could did do does for from had has have how i if in into is it its may
me my no not of on or our should so than that the their them then there these they this to was we were what
when where which who why will with would you your
self cls def class return import none true false pass else elif try except raise lambda yield assert
""".split())  # noqa: SIM905
K1, B = 1.2, 0.75
PATH_WEIGHT = 3  # a term in the file's path counts this many times
MAX_SYMBOL_FILES = 5  # a name defined in more files than this says nothing about where to look


def terms(text: str) -> list[str]:
    """Lower-cased identifiers; snake_case and camelCase names also yield their parts."""
    out: list[str] = []
    for w in _WORD.findall(text):
        lw = w.lower()
        if len(lw) < 2 or lw in _STOP:
            continue
        out.append(lw)
        if "_" in w or (w != lw and w != w.upper()):
            out.extend(p.lower() for chunk in w.split("_") for p in _PART.findall(chunk)
                       if len(p) > 2 and p.lower() not in _STOP and p.lower() != lw)
    return out


def term_counts(path: str, text: str) -> Counter[str]:
    c = Counter(terms(text))
    for t in terms(path.replace("/", " ").replace(".", " ")):
        c[t] += PATH_WEIGHT
    return c


@dataclass
class LexicalIndex:
    counts: dict[str, Counter[str]]
    lengths: dict[str, int]
    df: Counter[str]
    avg_len: float

    @classmethod
    def build(cls, files: dict[str, str], counts: dict[str, Counter[str]] | None = None) -> LexicalIndex:
        """`counts` lets a caller that already tokenised some files (keyed by path) pass them in."""
        counts = {p: (counts[p] if counts and p in counts else term_counts(p, files[p])) for p in files}
        lengths = {p: sum(c.values()) for p, c in counts.items()}
        df: Counter[str] = Counter()
        for c in counts.values():
            df.update(c.keys())
        return cls(counts, lengths, df, (sum(lengths.values()) / len(lengths)) if lengths else 1.0)

    def rank(self, query: str, limit: int = 50) -> list[tuple[str, float]]:
        """BM25. Every distinct query term counts once, however often the task repeats it."""
        n = len(self.counts)
        q = [t for t in set(terms(query)) if t in self.df]
        if not q or not n:
            return []
        idf = {t: math.log(1 + (n - self.df[t] + 0.5) / (self.df[t] + 0.5)) for t in q}
        scores: list[tuple[str, float]] = []
        for p, c in self.counts.items():
            norm = K1 * (1 - B + B * self.lengths[p] / (self.avg_len or 1.0))
            s = sum(idf[t] * c[t] * (K1 + 1) / (c[t] + norm) for t in q if t in c)
            if s > 0:
                scores.append((p, s))
        scores.sort(key=lambda kv: (-kv[1], kv[0]))
        return scores[:limit]


def mentioned_files(task: str, paths: Iterable[str]) -> list[str]:
    """Files the task names outright, in order of first mention: a repository path (also as the tail of an
    absolute path in a traceback), a dotted module path, or a file name that is unique in the repository."""
    paths = list(paths)
    by_name: dict[str, list[str]] = {}
    for p in paths:
        by_name.setdefault(p.rsplit("/", 1)[-1], []).append(p)
    found: dict[str, int] = {}

    def hit(p: str, pos: int) -> None:
        if p not in found or pos < found[p]:
            found[p] = pos

    for m in _PATHISH.finditer(task):
        raw = m.group(0)
        # Two readings of the token: every leading dot and slash dropped (`./a/b.py`, `.../site-packages/a/b.py`),
        # and only `./` and `../` steps dropped, which keeps the dot of a dot-directory (`.github/workflows/ci.yml`).
        for tok in {raw.strip(".").lstrip("./"), re.sub(r"^(?:\.\.?/)+", "", raw.rstrip("."))}:
            for p in by_name.get(tok.rsplit("/", 1)[-1], ()):
                if p == tok or tok.endswith("/" + p) or p.endswith("/" + tok):
                    hit(p, m.start())
    modules: dict[str, str] = {}
    for p in paths:
        if p.endswith(".py"):
            mod = p[:-3].removesuffix("/__init__").replace("/", ".")
            for lead in ("src.", "lib."):
                mod = mod.removeprefix(lead)
            if "." in mod:
                modules[mod] = p
    for m in _DOTTED.finditer(task):
        parts = m.group(0).split(".")
        for end in range(len(parts), 1, -1):  # pkg.mod.Class.method -> try pkg.mod.Class, pkg.mod, ...
            p = modules.get(".".join(parts[:end]))
            if p:
                hit(p, m.start())
                break
    named: list[tuple[int, int, str]] = []  # spans of the text already resolved to a file name
    for m in _FILE_NAME_LONG.finditer(task):  # longer extensions and names with several dots
        parts = m.group(0).split(".")
        for start in range(len(parts) - 1):  # user.service.ts, then service.ts
            name = ".".join(parts[start:])
            owners = by_name.get(name, ())
            if len(owners) == 1:
                hit(owners[0], m.start())
                named.append((m.start(), m.end(), name))
                break
    for m in _FILE_NAME.finditer(task):
        # `service.ts` inside a `user.service.ts` that named another file is not a mention of service.ts
        if any(a <= m.start() and m.end() <= b and m.group(0) != name for a, b, name in named):
            continue
        owners = by_name.get(m.group(0), ())
        if len(owners) == 1:
            hit(owners[0], m.start())
    return sorted(found, key=lambda p: (found[p], p))


def defined_names(path: str, outline: str) -> set[str]:
    """The names an outline defines. Python outlines are read as before (`def` and `class`), and so are the heads
    of prose and config files, which define nothing; for other code every outline line is a definition line and
    the name is taken from it."""
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in (".py", ".pyi") or suffix not in CODE_EXTS:
        return set(_DEFINED.findall(outline))
    names: set[str] = set()
    for line in outline.split("\n"):
        keyed = _CODE_DEFINED.findall(line) + _CODE_BOUND.findall(line)
        if keyed:
            names.update(keyed)
        else:
            m = _CODE_CALLED.search(line)
            if m:
                names.add(m.group(1))
    return names


def defining_files(task: str, outlines: dict[str, str]) -> list[str]:
    """Files that define a function or class the task names (`outlines`: {path: outline text}). A file that
    defines more of the named symbols comes first; names defined all over the repository are ignored."""
    wanted = {w for w in _WORD.findall(task)
              if len(w) >= 4 and w.lower() not in _STOP and ("_" in w.strip("_") or w != w.lower())}
    if not wanted:
        return []
    owners: dict[str, set[str]] = {}
    for p, text in outlines.items():
        for name in defined_names(p, text):
            if name in wanted:
                owners.setdefault(name, set()).add(p)
    votes: Counter[str] = Counter()
    for files in owners.values():
        if len(files) <= MAX_SYMBOL_FILES:
            for p in files:
                votes[p] += 1
    return [p for p, _ in sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))]


__all__ = ["LexicalIndex", "defined_names", "defining_files", "mentioned_files", "term_counts", "terms"]
