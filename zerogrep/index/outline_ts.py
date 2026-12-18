"""Tree-sitter multi-language AST outlines and exact function/type line spans.

Python already uses the stdlib `ast` module in `skeleton.py`. For every other language,
this module uses `tree-sitter` + `tree-sitter-language-pack` when installed and cached,
returning exact `(start_line, end_line, qualname, kind, signature_line)` tuples so:
  - `locate` gets accurate class/method/function outlines across TS, JS, Go, Rust, Java, C/C++, Ruby, PHP, C#.
  - `span_extract` snaps spans to exact closing braces instead of dragging in comments up to `next_def - 1`.
  - `sweep` judges true function bodies rather than `struct`/`type` headers glued to adjacent code.

Falls back cleanly (returns `None`) if `tree-sitter` is absent, a grammar cannot load,
or parsing raises, so `skeleton.py` degrades to `outline_code.py` regexes with zero errors.
"""

from __future__ import annotations

import threading
from pathlib import PurePosixPath

_EXT_TO_LANG: dict[str, str] = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "csharp",
}

_FUNC_NODES: frozenset[str] = frozenset({
    "function_declaration",
    "function_definition",
    "function_item",
    "function_signature",
    "generator_function_declaration",
    "method_declaration",
    "method_definition",
    "constructor_declaration",
    "destructor_declaration",
    "method",
    "singleton_method",
    "lambda_expression",
})

_CONTAINER_NODES: frozenset[str] = frozenset({
    "class_declaration",
    "class_definition",
    "class_specifier",
    "class",
    "abstract_class_declaration",
    "struct_item",
    "struct_specifier",
    "struct_declaration",
    "enum_item",
    "enum_declaration",
    "enum_specifier",
    "interface_declaration",
    "trait_item",
    "impl_item",
    "mod_item",
    "module",
    "namespace_definition",
    "record_declaration",
    "type_declaration",
})

_LOCK = threading.Lock()
_LANG_CACHE: dict[str, object | None] = {}
_LOCAL = threading.local()


def _get_language(lang_name: str):
    with _LOCK:
        if lang_name in _LANG_CACHE:
            return _LANG_CACHE[lang_name]
    try:
        import tree_sitter_language_pack as tslp

        lang = tslp.get_language(lang_name)
    except Exception:
        lang = None
    with _LOCK:
        _LANG_CACHE[lang_name] = lang
    return lang


def _get_parser(lang_name: str):
    lang = _get_language(lang_name)
    if lang is None:
        return None
    parsers: dict[str, object] = getattr(_LOCAL, "parsers", None)
    if parsers is None:
        parsers = {}
        _LOCAL.parsers = parsers
    if lang_name not in parsers:
        try:
            from tree_sitter import Parser

            parsers[lang_name] = Parser(lang)
        except Exception:
            parsers[lang_name] = None
    return parsers[lang_name]


def _node_name(node, src: bytes) -> str:
    # Direct field lookup handles most languages cleanly.
    for field in ("name", "declarator", "type"):
        child = node.child_by_field_name(field)
        if child is not None:
            if child.type in ("identifier", "type_identifier", "field_identifier", "property_identifier",
                              "constant", "scoped_identifier", "qualified_identifier", "operator_name",
                              "destructor_name", "name"):
                return src[child.start_byte:child.end_byte].decode("utf-8", errors="replace").strip()
            if field == "declarator":
                nested = _node_name(child, src)
                if nested:
                    return nested
            if field == "type" and child.type in ("generic_type", "scoped_type_identifier"):
                return src[child.start_byte:child.end_byte].decode("utf-8", errors="replace").split("<", 1)[0].strip()
    for child in node.children:
        if child.type in ("identifier", "type_identifier", "field_identifier", "property_identifier", "constant"):
            return src[child.start_byte:child.end_byte].decode("utf-8", errors="replace").strip()
    return ""


def _go_receiver(node, src: bytes) -> str:
    recv = node.child_by_field_name("receiver")
    if recv is None:
        return ""
    text = src[recv.start_byte:recv.end_byte].decode("utf-8", errors="replace")
    # `(s *Server)` -> `Server`
    toks = text.strip("() ").replace("*", "").split()
    return toks[-1] if toks else ""


def _ts_arrow_name(node, src: bytes) -> tuple[str, object] | None:
    """Match `const foo = (...) => { ... }` or `const foo = function(...) { ... }`."""
    if node.type not in ("variable_declarator", "lexical_declaration"):
        return None
    if node.type == "variable_declarator":
        name_node = node.child_by_field_name("name")
        val_node = node.child_by_field_name("value")
        if name_node is not None and val_node is not None and val_node.type in (
            "arrow_function", "function_expression", "function",
        ):
            return src[name_node.start_byte:name_node.end_byte].decode("utf-8", errors="replace").strip(), node
    return None


def _leading_decorator_line(node) -> int:
    """Include immediately preceding annotations/attributes/decorators on adjacent lines."""
    start = node.start_point[0] + 1
    parent = node.parent
    if parent is not None and parent.type in ("decorated_definition", "export_statement"):
        start = min(start, parent.start_point[0] + 1)
    prev = node.prev_sibling
    while prev is not None and prev.type in ("attribute_item", "decorator", "marker_annotation", "annotation", "attribute"):
        if start - (prev.end_point[0] + 1) <= 1:
            start = prev.start_point[0] + 1
            prev = prev.prev_sibling
        else:
            break
    return start


def extract_ts_definitions(
    path: str,
    text: str,
    lines: list[str],
    *,
    max_sig_chars: int = 140,
) -> tuple[list[str], list[tuple[str, int, int, str, int]]] | None:
    """Return `(outline_lines, function_tuples)` or `None` if unavailable.

    Each tuple in `function_tuples` is `(qualname, start_line, end_line, kind, first_line)` (1-based inclusive).
    """
    lang_name = _EXT_TO_LANG.get(PurePosixPath(path).suffix.lower())
    if not lang_name:
        return None
    parser = _get_parser(lang_name)
    if parser is None:
        return None
    src = text.encode("utf-8", errors="replace")
    try:
        tree = parser.parse(src)
    except Exception:
        return None

    n_lines = len(lines)
    outline: list[str] = []
    funcs: list[tuple[str, int, int, str, int]] = []
    seen_spans: set[tuple[str, int, int]] = set()
    # Keep import lines compact at the top of the outline (like Python's outline).
    imports: list[str] = []

    def sig_at(lineno: int) -> str:
        if 1 <= lineno <= n_lines:
            return lines[lineno - 1].strip()[:max_sig_chars]
        return ""

    # Explicit iterative stack prevents RecursionError on deeply nested JS/TS/JSX ASTs.
    stack: list[tuple[object, int, str, bool, str]] = [(tree.root_node, 0, "", False, "module")]
    while stack:
        node, depth, prefix, in_func, parent_kind = stack.pop()
        ntype = node.type  # type: ignore[attr-defined]
        if depth <= 1 and ntype in (
            "import_statement", "import_declaration", "use_declaration",
            "preproc_include", "namespace_use_declaration", "using_directive",
        ):
            if len(imports) < 25:
                s = sig_at(node.start_point[0] + 1)  # type: ignore[attr-defined]
                if s and len(s) <= 100:
                    imports.append(s)
            continue

        if ntype == "type_declaration" and lang_name == "go":
            for ch in node.children:  # type: ignore[attr-defined]
                if ch.type == "type_spec":
                    nm = _node_name(ch, src)
                    st = ch.start_point[0] + 1
                    en = min(n_lines, ch.end_point[0] + 1)
                    if nm and not in_func:
                        outline.append(f"{'  ' * depth}{sig_at(st)}")
                    if nm and st <= en:
                        key = (f"{prefix}{nm}", st, en)
                        if key not in seen_spans:
                            seen_spans.add(key)
                            funcs.append((f"{prefix}{nm}", st, en, "type", _leading_decorator_line(node)))
            continue

        arrow = _ts_arrow_name(node, src) if lang_name in ("typescript", "tsx", "javascript") else None
        if arrow is not None:
            nm, target = arrow
            st = target.start_point[0] + 1
            en = min(n_lines, target.end_point[0] + 1)
            if nm and en - st >= 1:
                kind = "nested" if in_func else "function"
                first = _leading_decorator_line(target)
                qn = f"{prefix}{nm}"
                key = (qn, st, en)
                if key not in seen_spans:
                    seen_spans.add(key)
                    funcs.append((qn, st, en, kind, first))
                    if not in_func:
                        outline.append(f"{'  ' * depth}{sig_at(st)}")
            continue

        if ntype in _FUNC_NODES:
            nm = _node_name(node, src)
            st = node.start_point[0] + 1  # type: ignore[attr-defined]
            en = min(n_lines, node.end_point[0] + 1)  # type: ignore[attr-defined]
            if nm and st <= en:
                if lang_name == "go" and ntype == "method_declaration":
                    recv = _go_receiver(node, src)
                    qn = f"{recv}.{nm}" if recv else nm
                    kind = "method"
                else:
                    qn = f"{prefix}{nm}"
                    kind = "nested" if in_func else ("method" if parent_kind == "class" else "function")
                first = _leading_decorator_line(node)
                key = (qn, st, en)
                if key not in seen_spans:
                    seen_spans.add(key)
                    funcs.append((qn, st, en, kind, first))
                    if not in_func:
                        outline.append(f"{'  ' * depth}{sig_at(st)}")
                for ch in reversed(node.children):  # type: ignore[attr-defined]
                    stack.append((ch, depth + 1, f"{qn}.", True, "function"))
                continue

        if ntype in _CONTAINER_NODES:
            nm = _node_name(node, src)
            st = node.start_point[0] + 1  # type: ignore[attr-defined]
            en = min(n_lines, node.end_point[0] + 1)  # type: ignore[attr-defined]
            if nm and not in_func:
                outline.append(f"{'  ' * depth}{sig_at(st)}")
            next_prefix = f"{prefix}{nm}." if nm else prefix
            if nm and ntype in (
                "class_declaration", "class_definition", "class_specifier", "class",
                "abstract_class_declaration", "struct_item", "struct_specifier", "struct_declaration",
                "interface_declaration", "trait_item", "enum_item", "enum_declaration", "enum_specifier",
                "record_declaration", "type_declaration",
            ) and (en - st + 1) <= 250:
                key = (f"{prefix}{nm}", st, en)
                if key not in seen_spans:
                    seen_spans.add(key)
                    funcs.append((f"{prefix}{nm}", st, en, "type", _leading_decorator_line(node)))
            for ch in reversed(node.children):  # type: ignore[attr-defined]
                stack.append((ch, depth + 1, next_prefix, in_func, "class" if nm else parent_kind))
            continue

        for ch in reversed(node.children):  # type: ignore[attr-defined]
            stack.append((ch, depth, prefix, in_func, parent_kind))
    funcs.sort(key=lambda x: (x[1], x[2]))
    header = []
    if imports:
        header.append("imports: " + " ; ".join(imports[:15])[:400])
    return header + outline, funcs


__all__ = ["extract_ts_definitions"]
