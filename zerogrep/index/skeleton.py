"""Deterministic repository skeleton: one compact outline per file, plus every function as a unit.

The skeleton is what SubQ Snap 1.3 reads when it sweeps a whole repository in one call:

  * `FileOutline.outline`  the file's shape - module docstring, imports, classes, signatures and
                           first docstring lines (Python via `ast`; a signature regex for other
                           languages; headings for prose). About a fifth of the full text.
  * `FileOutline.functions` every function, method and nested function with its line span, so a
                           sweep can ask one calibrated question per function.

Built locally from the working tree on every call (milliseconds, no API), so it is never stale.
"""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from zerogrep.index.outline_code import definitions
from zerogrep.packer.canonical import CODE_EXTS, DOC_EXTS
from zerogrep.packer.secrets import to_lines

MAX_OUTLINE_CHARS = 6_000
_MAX_SIG_CHARS = 140
_HEADING = re.compile(r"^#{1,4}\s+\S")


@dataclass(frozen=True)
class FunctionUnit:
    """One function/method (or, for non-Python code, one definition block)."""

    file: str
    qualname: str
    start: int  # 1-based first line (the `def` line, decorators excluded)
    end: int  # 1-based last line
    kind: str = "function"  # "function" (module level) | "method" | "nested" (defined inside a function)
    first: int = 0  # 1-based line of the first decorator (== start when undecorated; 0 = unknown)

    @property
    def name(self) -> str:
        return self.qualname.rsplit(".", 1)[-1]


@dataclass
class FileOutline:
    path: str
    outline: str
    lines: int
    functions: list[FunctionUnit] = field(default_factory=list)
    language: str = "other"


def _first_line(doc: str | None, limit: int = 160) -> str:
    if not doc:
        return ""
    return doc.strip().split("\n", 1)[0].strip()[:limit]


def _clip(text: str, limit: int = MAX_OUTLINE_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit("\n", 1)[0] + "\n…"


def _python_outline(path: str, text: str) -> FileOutline | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    out: list[str] = []
    units: list[FunctionUnit] = []
    doc = _first_line(ast.get_docstring(tree))
    if doc:
        out.append(f'"""{doc}"""')
    imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            imports.add("." * node.level + (node.module or ""))
        elif isinstance(node, ast.Import):
            imports.update(a.name for a in node.names)
    if imports:
        out.append("imports: " + ", ".join(sorted(i for i in imports if i)))

    def walk(body: list[ast.stmt], depth: int, prefix: str, in_func: bool, parent: str = "module") -> None:
        pad = "  " * depth
        for node in body:
            if isinstance(node, ast.ClassDef):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                d = _first_line(ast.get_docstring(node))
                if not in_func:
                    out.append(f"{pad}class {node.name}({bases})" + (f"  # {d}" if d else ""))
                walk(node.body, depth + 1, f"{prefix}{node.name}.", in_func, "class")
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                kind = {"class": "method", "function": "nested"}.get(parent, "function")
                first = min([d.lineno for d in node.decorator_list] + [node.lineno])
                units.append(FunctionUnit(path, f"{prefix}{node.name}", node.lineno,
                                          getattr(node, "end_lineno", None) or node.lineno, kind, first))
                if not in_func:
                    sig = ast.unparse(node.args)
                    sig = sig if len(sig) <= _MAX_SIG_CHARS else sig[: _MAX_SIG_CHARS - 3] + "..."
                    d = _first_line(ast.get_docstring(node))
                    kw = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    out.append(f"{pad}{kw} {node.name}({sig})" + (f"  # {d}" if d else ""))
                walk(node.body, depth + 1, f"{prefix}{node.name}.", True, "function")  # units, not outline
            elif isinstance(node, ast.Assign | ast.AnnAssign) and not in_func and depth <= 1:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                names = [t.id for t in targets if isinstance(t, ast.Name)]
                if names:
                    ann = f": {ast.unparse(node.annotation)[:60]}" if isinstance(node, ast.AnnAssign) else ""
                    out.append(f"{pad}{', '.join(names)}{ann}")
            elif isinstance(node, ast.If | ast.Try | ast.With | ast.AsyncWith | ast.For | ast.While):
                for sub in ("body", "orelse", "finalbody"):
                    walk(getattr(node, sub, []) or [], depth, prefix, in_func, parent)
                for h in getattr(node, "handlers", []) or []:
                    walk(h.body, depth, prefix, in_func, parent)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    walk(case.body, depth, prefix, in_func, parent)

    walk(tree.body, 0, "", False)
    units.sort(key=lambda u: (u.start, u.end))
    return FileOutline(path, _clip("\n".join(out)), len(to_lines(text)), units, "python")


def _generic_outline(path: str, lines: list[str], text: str = "") -> FileOutline:
    if not os.environ.get("ZEROGREP_DISABLE_TREESITTER"):
        from zerogrep.index.outline_ts import extract_ts_definitions

        ts = extract_ts_definitions(path, text or "\n".join(lines), lines, max_sig_chars=_MAX_SIG_CHARS)
        if ts is not None:
            out_lines, fn_tuples = ts
            units = [FunctionUnit(path, qn, s, e, kind, first) for qn, s, e, kind, first in fn_tuples]
            if out_lines or units:
                return FileOutline(path, _clip("\n".join(out_lines)), len(lines), units, "code")
    out: list[str] = []
    starts: list[tuple[int, str]] = []
    for i, name, line in definitions(path, lines):  # language-aware; see zerogrep/index/outline_code.py
        out.append(line[:_MAX_SIG_CHARS])
        starts.append((i, name))
    units = [FunctionUnit(path, name, s, (starts[k + 1][0] - 1) if k + 1 < len(starts) else len(lines))
             for k, (s, name) in enumerate(starts)]
    return FileOutline(path, _clip("\n".join(out)), len(lines), units, "code")


def _prose_outline(path: str, lines: list[str]) -> FileOutline:
    heads = [ln.strip()[:120] for ln in lines if _HEADING.match(ln)]
    body = heads[:60] if heads else [ln.strip()[:120] for ln in lines if ln.strip()][:6]
    return FileOutline(path, _clip("\n".join(body), 2_500), len(lines), [], "prose")


def outline_file(path: str, text: str) -> FileOutline:
    """Outline one file. Never raises: unparsable Python falls back to the signature regex."""
    suffix = PurePosixPath(path).suffix.lower()
    lines = to_lines(text)
    if suffix in (".py", ".pyi"):
        hit = _python_outline(path, text)
        if hit is not None:
            return hit
        return _generic_outline(path, lines)
    if suffix in CODE_EXTS:
        return _generic_outline(path, lines, text)
    if suffix in DOC_EXTS:
        return _prose_outline(path, lines)
    head = [ln.rstrip()[:120] for ln in lines if ln.strip()][:8]
    return FileOutline(path, _clip("\n".join(head), 1_200), len(lines), [], "other")


def build_skeleton(files: dict[str, str]) -> dict[str, FileOutline]:
    """{path: FileOutline} for every scanned file, in sorted path order (deterministic)."""
    return {path: outline_file(path, files[path]) for path in sorted(files)}


def enclosing_function(units: list[FunctionUnit], line: int) -> FunctionUnit | None:
    """Innermost function whose span contains `line` (units of one file)."""
    inside = [u for u in units if u.start <= line <= u.end]
    return max(inside, key=lambda u: (u.start, -u.end)) if inside else None


def numbered(text: str) -> str:
    """Render a file with the same `N| ` line prefixes the packer uses, so citations line up."""
    return "\n".join(f"{i}| {line}" for i, line in enumerate(to_lines(text), 1))


__all__ = ["FileOutline", "FunctionUnit", "build_skeleton", "enclosing_function", "numbered", "outline_file"]
