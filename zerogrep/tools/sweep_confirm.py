"""Two-model exhaustive code sweep: Snap 1.3 recall + AST-enriched Savant 1.4 confirmation.

Stage 1 (`SnapSweeper.sweep_focused`) asks SubQ Snap 1.3 one calibrated yes/no question about
EVERY function in the repository (~5 s, high recall).
Stage 2 (`confirm_candidates_v2`) enriches each Snap-flagged candidate with deterministic local
Python AST structural metadata (enclosing class & bases, Protocol/ABC flags, resolved decorators,
stub/dunder/override flags, exact parameter counts, referenced module imports, and nested def
spans) and runs compact parallel SubQ Savant 1.4 confirmation calls to apply rule scope,
exemptions, and numeric thresholds accurately.
"""

from __future__ import annotations

import ast
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from zerogrep.index.skeleton import FileOutline
from zerogrep.packer.secrets import to_lines
from zerogrep.tools.sweep import (
    SWEEP_NEAR_FLOOR,
    SWEEP_THRESHOLD,
    FunctionSweep,
    FunctionVerdict,
    RuleSweep,
    SnapSweeper,
    SweepUsage,
    _est_tokens,
)

# Tuned strictly on the Pillar 5 dev split (ARG001, ARG002, B904, BLE001, PLR0913).
CONFIRM_V2_FLOOR = 0.50
CONFIRM_V2_BATCH_UNITS = 6
CONFIRM_V2_BATCH_TOKENS = 4_000
CONFIRM_V2_WORKERS = 6
CONFIRM_V2_DEADLINE_S = 120.0
CONFIRM_V2_HEDGE_AFTER_S = 35.0
CONFIRM_V2_ATTEMPTS = 2
CONFIRM_V2_STAGE_BUDGET_S = 300.0

CONFIRM_V2_SYSTEM = """You are ZeroGrep Confirm, the precision verification stage of an exhaustive code audit.

Stage 1 (Snap 1.3) scanned EVERY function in the repository and flagged the candidate functions below.
Each <candidate> includes:
- `kind`: whether it is a `module-level function`, a `method of class X`, or a `function nested inside Y`;
- its exact numbered source (lines prefixed by "N| ", which is not part of the code);
- a <meta> block computed from the file's real AST: enclosing class & bases (including Protocol/ABC),
  decorators, structural flags (stub/dunder/overrides), exact parameter breakdown (counts with and
  without self/cls), referenced module imports, and `nested_defs` line spans (plus `body_shape`,
  `statements`, `mccabe_complexity`, `self_or_cls_private_attrs` vs `external_private_attrs`,
  `except_handlers` (`reraise`/`raise_with_from`/`raise_no_from`/`logs_exception`/`logs_exc_info`/`pass_only`/`no_raise`),
  and control-flow flags when present; treat `self._x`/`cls._x`/`super()._x` as internal, only
  `external_private_attrs` as external).

For EACH candidate decide whether THIS function's OWN code violates <rule> strictly as documented:
1. Enforce scope strictly using `kind`: when a rule specifically targets functions (`function definitions`)
   rather than class methods (or vice versa, e.g. `instance method definitions` vs `class method` vs
   `static method` vs standalone `function`), a `method of class X` does NOT match a standalone-function-only
   rule unless the rule applies to both functions and methods.
2. Enforce every exemption stated or implied by the rule and Python conventions: e.g., Protocol/ABC
   methods, `@overload` stubs, `@abstractmethod`, `@override` / overriding a base-class method,
   stub bodies (`...`, `pass`, `raise NotImplementedError`) — except when the rule specifically targets
   unnecessary `pass`/`...` statements — dunder methods, exception handlers that propagate/re-raise
   (bare `raise`, `raise <caught_var>`, or `raise NewError(...) from e` — note: still flag `raise NewError(...)`
   without `from` when the rule specifically checks exception chaining!) or log with
   `exc_info` / `logger.exception`, and parameter-counting exclusions (`self`/`cls`, `*args`/`**kwargs`,
   defaults). If a `<compiled_rule_spec>` block is provided, obey its scope, `exemptions`, and
   `do_not_exempt` strictly.
3. Use the exact AST parameter counts in <meta> when the rule specifies a numeric limit.
4. Judge ONLY this function's own signature and body — code inside any `nested_defs` line span
   belongs to the nested definition and MUST NOT cause this outer function to be flagged.
5. Keep reasoning brief and decisive.

Return one verdict per candidate id in the given order:
- `evidence`: <= 15 words stating the decisive fact (e.g. exact offending parameter/line/count or exemption).
- `line`: 1-based line number in THIS function's own code (outside `nested_defs`) of the violation, or 0 if not violated.
- `violates`: boolean.
Respond only with JSON matching the schema."""

CONFIRM_V2_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdicts"],
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "evidence", "line", "violates"],
                "properties": {
                    "id": {"type": "string"},
                    "evidence": {"type": "string"},
                    "line": {"type": "integer"},
                    "violates": {"type": "boolean"},
                },
            },
        }
    },
}


RULE_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["scope", "allowed_kinds", "must_hold", "exemptions", "do_not_exempt"],
    "properties": {
        "scope": {"type": "string"},
        "allowed_kinds": {
            "type": "array",
            "items": {"type": "string", "enum": ["function", "method", "nested"]},
            "description": (
                "Which Python definition kinds this rule applies to: ['function','nested'] for "
                "standalone-function-only rules (excluding class methods), ['method'] for method-only "
                "rules, or ['function','method','nested'] for all definitions."
            ),
        },
        "must_hold": {"type": "array", "items": {"type": "string"}},
        "exemptions": {"type": "array", "items": {"type": "string"}},
        "do_not_exempt": {"type": "array", "items": {"type": "string"}},
    },
}


@dataclass
class UnitMeta:
    """Purely structural, rule-agnostic AST facts for one Python function/method."""

    enclosing_class: str = ""
    class_decorators: list[str] = field(default_factory=list)
    is_protocol: bool = False
    is_abc: bool = False
    decorators: list[str] = field(default_factory=list)
    is_dunder: bool = False
    is_stub: bool = False
    overrides: list[str] = field(default_factory=list)
    params: list[str] = field(default_factory=list)
    total_params: int = 0
    non_self_params: int = 0
    positional_non_self: int = 0
    kwonly_params: int = 0
    imports_used: list[str] = field(default_factory=list)
    nested_defs: list[tuple[str, int, int]] = field(default_factory=list)
    body_shape: str = ""
    statements: int = 0
    mccabe_complexity: int = 0
    self_or_cls_private_attrs: list[str] = field(default_factory=list)
    external_private_attrs: list[str] = field(default_factory=list)
    try_inside_loop: bool = False
    try_ends_with_return_no_else: bool = False
    try_return_has_prior_stmt: bool = False
    except_handlers: list[str] = field(default_factory=list)

    def render(self) -> str:
        parts: list[str] = []
        if self.enclosing_class:
            cls_flags = []
            if self.is_protocol:
                cls_flags.append("Protocol")
            if self.is_abc:
                cls_flags.append("ABC")
            flag_s = f" [{', '.join(cls_flags)}]" if cls_flags else ""
            cdec = f" class_decorators={self.class_decorators}" if self.class_decorators else ""
            parts.append(f"enclosing_class: {self.enclosing_class}{flag_s}{cdec}")
        if self.decorators:
            parts.append("decorators: " + ", ".join(self.decorators))
        flags: list[str] = []
        if self.is_dunder:
            flags.append("dunder")
        if self.is_stub:
            flags.append("stub_body")
        if self.overrides:
            flags.append("overrides=" + ",".join(self.overrides[:3]))
        if flags:
            parts.append("flags: " + ", ".join(flags))
        parts.append(
            f"params: total={self.total_params}, excluding_self_cls={self.non_self_params}, "
            f"positional_excluding_self_cls={self.positional_non_self}, kwonly={self.kwonly_params}"
            + (f" ({', '.join(self.params[:12])})" if self.params else " (none)")
        )
        if self.imports_used:
            parts.append("imports_used: " + ", ".join(self.imports_used[:12]))
        if self.nested_defs:
            spans = ", ".join(f"{n}@L{s}-L{e}" for n, s, e in self.nested_defs[:10])
            parts.append(f"nested_defs_excluded: {spans}")
        if self.body_shape:
            parts.append(f"body_shape: {self.body_shape}")
        if self.statements or self.mccabe_complexity:
            parts.append(f"metrics: statements={self.statements}, mccabe_complexity={self.mccabe_complexity}")
        if self.self_or_cls_private_attrs:
            parts.append("self_or_cls_private_attrs: " + ", ".join(self.self_or_cls_private_attrs[:10]))
        if self.external_private_attrs:
            parts.append("external_private_attrs: " + ", ".join(self.external_private_attrs[:10]))
        if self.try_inside_loop:
            parts.append("control_flow: try_inside_loop=true")
        if self.try_ends_with_return_no_else:
            kind_s = "after_prior_stmt" if self.try_return_has_prior_stmt else "lone_statement_in_try"
            parts.append(f"control_flow: try_ends_with_return_no_else=true ({kind_s})")
        if self.except_handlers:
            parts.append("except_handlers: " + "; ".join(self.except_handlers[:8]))
        return "\n".join(parts)


def _dec_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    try:
        return ast.unparse(node)
    except Exception:
        return ""


def _base_leaf(node: ast.expr) -> str:
    if isinstance(node, ast.Subscript):
        node = node.value
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def _is_stub_body(body: list[ast.stmt]) -> bool:
    """True when the body contains only optional docstring + pass / ... / raise NotImplementedError."""
    stmts = list(body)
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        stmts = stmts[1:]
    if not stmts:
        return True
    for s in stmts:
        if isinstance(s, ast.Pass):
            continue
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis:
            continue
        if isinstance(s, ast.Raise):
            exc = s.exc
            name = ""
            if isinstance(exc, ast.Call):
                name = _base_leaf(exc.func)
            elif exc is not None:
                name = _base_leaf(exc)
            if name == "NotImplementedError":
                continue
        return False
    return True


def _extract_params(node: ast.FunctionDef | ast.AsyncFunctionDef, kind: str) -> tuple[list[str], int, int, int, int]:
    args = node.args
    pos_all = list(args.posonlyargs) + list(args.args)
    n_pos_defaults = len(args.defaults)
    pos_default_start = len(pos_all) - n_pos_defaults

    items: list[str] = []
    pos_non_self = 0
    non_self = 0
    for idx, a in enumerate(pos_all):
        tag = "posonly" if idx < len(args.posonlyargs) else "pos"
        has_def = idx >= pos_default_start
        items.append(f"{a.arg}:{tag}{'=...' if has_def else ''}")
        if idx == 0 and kind == "method" and a.arg in ("self", "cls"):
            continue
        non_self += 1
        pos_non_self += 1
    if args.vararg:
        items.append(f"*{args.vararg.arg}:vararg")
        non_self += 1
    kwonly_count = 0
    for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        items.append(f"{a.arg}:kwonly{'=...' if d is not None else ''}")
        non_self += 1
        kwonly_count += 1
    if args.kwarg:
        items.append(f"**{args.kwarg.arg}:kwarg")
        non_self += 1
    total = len(pos_all) + (1 if args.vararg else 0) + len(args.kwonlyargs) + (1 if args.kwarg else 0)
    return items, total, non_self, pos_non_self, kwonly_count


def _referenced_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
    return names


def _walk_own(node: ast.AST):
    """Yield AST nodes strictly inside `node`, not descending into nested defs or classes."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        cur = stack.pop()
        if isinstance(cur, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        yield cur
        stack.extend(ast.iter_child_nodes(cur))


def _mccabe_complexity(node: ast.AST) -> int:
    c = 1
    for sub in _walk_own(node):
        if isinstance(sub, ast.If | ast.For | ast.AsyncFor | ast.While | ast.ExceptHandler | ast.With | ast.AsyncWith | ast.IfExp | ast.Assert):
            c += 1
        elif isinstance(sub, ast.BoolOp):
            c += len(sub.values) - 1
        elif isinstance(sub, ast.comprehension):
            c += 1 + len(sub.ifs)
        elif isinstance(sub, ast.match_case):
            c += 1
    return c


def _count_statements(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Count statements in `node.body` excluding a leading docstring (matches Pylint PLR0915)."""
    body = list(node.body)
    skip_first = bool(
        body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    )
    n = 0
    for idx, st in enumerate(body):
        if idx == 0 and skip_first:
            continue
        stack: list[ast.AST] = [st]
        while stack:
            cur = stack.pop()
            if isinstance(cur, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                n += 1
                continue
            if isinstance(cur, ast.stmt):
                n += 1
            for ch in ast.iter_child_nodes(cur):
                if isinstance(ch, ast.stmt):
                    stack.append(ch)
                elif isinstance(ch, ast.ExceptHandler | ast.match_case):
                    stack.extend(ast.iter_child_nodes(ch))
    return n


def _own_body_facts(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[str, int, int, list[str], list[str], bool, bool, list[str]]:
    """Purely structural, rule-agnostic facts about `node`'s own body (excluding nested defs)."""
    stmts = list(node.body)
    has_doc = bool(
        stmts and isinstance(stmts[0], ast.Expr) and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    )
    rest = stmts[1:] if has_doc else stmts
    shape = ["docstring"] if has_doc else []
    for s in rest[:4]:
        if isinstance(s, ast.Pass):
            shape.append("pass")
        elif isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and s.value.value is Ellipsis:
            shape.append("ellipsis")
        else:
            shape.append(type(s).__name__.lower())
    if len(rest) > 4:
        shape.append(f"+{len(rest) - 4}more")

    self_priv: set[str] = set()
    ext_priv: set[str] = set()
    loop_lines: list[tuple[int, int]] = []
    for sub in _walk_own(node):
        if isinstance(sub, ast.For | ast.AsyncFor | ast.While):
            loop_lines.append((sub.lineno, getattr(sub, "end_lineno", None) or sub.lineno))
    try_in_loop = False
    try_no_else_ret = False
    try_ret_multi = False
    exc_handlers: list[str] = []
    for sub in _walk_own(node):
        if (
            isinstance(sub, ast.Attribute)
            and sub.attr.startswith("_")
            and not (sub.attr.startswith("__") and sub.attr.endswith("__"))
            and sub.attr != "_"
        ):
            owner = sub.value
            if isinstance(owner, ast.Name) and owner.id in ("self", "cls"):
                self_priv.add(f"{owner.id}.{sub.attr}")
            elif isinstance(owner, ast.Call) and isinstance(owner.func, ast.Name) and owner.func.id == "super":
                self_priv.add(f"super().{sub.attr}")
            else:
                try:
                    ot = ast.unparse(owner)[:24]
                except Exception:
                    ot = "?"
                ext_priv.add(f"{ot}.{sub.attr}")
        elif isinstance(sub, ast.Try):
            if any(lo <= sub.lineno <= hi for lo, hi in loop_lines):
                try_in_loop = True
            if sub.handlers and not sub.orelse and sub.body and isinstance(sub.body[-1], ast.Return):
                try_no_else_ret = True
                if len(sub.body) > 1:
                    try_ret_multi = True
            for h in sub.handlers:
                htype = ast.unparse(h.type) if h.type is not None else "bare"
                acts: list[str] = []
                if len(h.body) == 1 and (
                    isinstance(h.body[0], ast.Pass)
                    or (isinstance(h.body[0], ast.Expr) and isinstance(h.body[0].value, ast.Constant) and h.body[0].value.value is Ellipsis)
                ):
                    acts.append("pass_only")
                for hs in _walk_own(h):
                    if isinstance(hs, ast.Raise):
                        if hs.exc is None:
                            acts.append("reraise")
                        elif h.name and isinstance(hs.exc, ast.Name) and hs.exc.id == h.name:
                            acts.append("reraise_caught_var")
                        elif hs.cause is not None:
                            acts.append("raise_with_from")
                        else:
                            acts.append("raise_no_from")
                    elif isinstance(hs, ast.Call):
                        fn_name = _base_leaf(hs.func)
                        if fn_name == "exception":
                            acts.append("logs_exception")
                        elif any(kw.arg == "exc_info" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False) for kw in hs.keywords):
                            acts.append("logs_exc_info")
                if not acts:
                    acts.append("no_raise")
                exc_handlers.append(f"L{h.lineno}:except {htype}->{','.join(dict.fromkeys(acts))}")
    return (
        " + ".join(shape) if shape else "empty",
        _count_statements(node),
        _mccabe_complexity(node),
        sorted(self_priv),
        sorted(ext_priv),
        try_in_loop,
        try_no_else_ret,
        try_ret_multi,
        exc_handlers,
    )


def build_repo_ast_meta(files: dict[str, str]) -> dict[str, UnitMeta]:
    """Parse every Python file once and return `site_key -> UnitMeta` for every function/method."""
    trees: dict[str, ast.Module] = {}
    class_methods: dict[str, set[str]] = {}
    class_bases: dict[str, list[str]] = {}

    for path, text in files.items():
        if not path.endswith((".py", ".pyi")):
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        trees[path] = tree
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                methods = class_methods.setdefault(node.name, set())
                for stmt in node.body:
                    if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
                        methods.add(stmt.name)
                bases = [_base_leaf(b) for b in node.bases]
                class_bases.setdefault(node.name, []).extend(b for b in bases if b)

    def find_overrides(cls_name: str, method_name: str) -> list[str]:
        found: list[str] = []
        seen: set[str] = {cls_name}
        stack = list(class_bases.get(cls_name, []))
        while stack:
            base = stack.pop(0)
            if not base or base in seen:
                continue
            seen.add(base)
            if method_name in class_methods.get(base, ()):
                found.append(f"{base}.{method_name}")
            stack.extend(class_bases.get(base, []))
        return found

    out: dict[str, UnitMeta] = {}
    for path, tree in trees.items():
        mod_imports: dict[str, str] = {}
        for node in tree.body:
            if isinstance(node, ast.Import):
                for a in node.names:
                    local = (a.asname or a.name).split(".")[0]
                    mod_imports[local] = a.name
            elif isinstance(node, ast.ImportFrom):
                mod = "." * node.level + (node.module or "")
                for a in node.names:
                    if a.name == "*":
                        continue
                    local = a.asname or a.name
                    mod_imports[local] = f"{mod}.{a.name}" if mod else a.name

        def walk(
            body: list[ast.stmt],
            prefix: str,
            parent: str,
            cls_info: tuple[str, list[str], bool, bool, str] | None,
            cur_path: str = path,
            cur_imports: dict[str, str] = mod_imports,
        ) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    bases_txt = ", ".join(ast.unparse(b) for b in node.bases)
                    header = f"class {node.name}({bases_txt})" if bases_txt else f"class {node.name}"
                    c_decs = [_dec_name(d) for d in node.decorator_list if _dec_name(d)]
                    base_leaves = {_base_leaf(b) for b in node.bases}
                    kw_meta = {
                        _base_leaf(kw.value) for kw in node.keywords if kw.arg == "metaclass"
                    }
                    is_proto = "Protocol" in base_leaves
                    is_abc = "ABC" in base_leaves or "ABCMeta" in kw_meta
                    info = (header, c_decs, is_proto, is_abc, node.name)
                    walk(node.body, f"{prefix}{node.name}.", "class", info, cur_path, cur_imports)
                elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    kind = {"class": "method", "function": "nested"}.get(parent, "function")
                    qualname = f"{prefix}{node.name}"
                    key = f"{cur_path}::{qualname}@{node.lineno}"
                    decs = [_dec_name(d) for d in node.decorator_list if _dec_name(d)]
                    params, tot, non_self, pos_non_self, kwonly = _extract_params(node, kind)
                    refs = _referenced_names(node)
                    used_imps = sorted({cur_imports[r] for r in refs if r in cur_imports})
                    nested: list[tuple[str, int, int]] = []
                    for sub in ast.walk(node):
                        if sub is node:
                            continue
                        if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                            s_first = min([d.lineno for d in sub.decorator_list] + [sub.lineno])
                            s_end = getattr(sub, "end_lineno", None) or sub.lineno
                            nested.append((sub.name, s_first, s_end))
                    nested.sort(key=lambda x: x[1])
                    overrides = (
                        find_overrides(cls_info[4], node.name)
                        if (kind == "method" and cls_info is not None)
                        else []
                    )
                    body_shape, n_stmts, mccabe, self_priv, ext_priv, try_loop, try_ret, try_ret_multi, exc_h = _own_body_facts(node)
                    out[key] = UnitMeta(
                        enclosing_class=cls_info[0] if (kind == "method" and cls_info) else "",
                        class_decorators=list(cls_info[1]) if (kind == "method" and cls_info) else [],
                        is_protocol=cls_info[2] if (kind == "method" and cls_info) else False,
                        is_abc=cls_info[3] if (kind == "method" and cls_info) else False,
                        decorators=decs,
                        is_dunder=node.name.startswith("__") and node.name.endswith("__") and len(node.name) > 4,
                        is_stub=_is_stub_body(node.body),
                        overrides=overrides,
                        params=params,
                        total_params=tot,
                        non_self_params=non_self,
                        positional_non_self=pos_non_self,
                        kwonly_params=kwonly,
                        imports_used=used_imps,
                        nested_defs=nested,
                        body_shape=body_shape,
                        statements=n_stmts,
                        mccabe_complexity=mccabe,
                        self_or_cls_private_attrs=self_priv,
                        external_private_attrs=ext_priv,
                        try_inside_loop=try_loop,
                        try_ends_with_return_no_else=try_ret,
                        try_return_has_prior_stmt=try_ret_multi,
                        except_handlers=exc_h,
                    )
                    walk(node.body, f"{prefix}{node.name}.", "function", None, cur_path, cur_imports)
                elif isinstance(node, ast.If | ast.Try | ast.With | ast.AsyncWith | ast.For | ast.While):
                    for sub_attr in ("body", "orelse", "finalbody"):
                        walk(getattr(node, sub_attr, []) or [], prefix, parent, cls_info, cur_path, cur_imports)
                    for h in getattr(node, "handlers", []) or []:
                        walk(h.body, prefix, parent, cls_info, cur_path, cur_imports)
                elif isinstance(node, ast.Match):
                    for case in node.cases:
                        walk(case.body, prefix, parent, cls_info, cur_path, cur_imports)

        walk(tree.body, "", "module", None, path, mod_imports)
    return out


def _in_nested_span(line: int, meta: UnitMeta | None) -> bool:
    if not meta or line <= 0:
        return False
    return any(lo <= line <= hi for _, lo, hi in meta.nested_defs)


def compile_rule_spec(
    savant: Any,
    predicate: str,
    *,
    tag: str = "sweep:spec",
) -> tuple[str, set[str], float, int]:
    """Compile a rule's docs into a terse scope/exemption spec + `allowed_kinds` filter. Never raises."""
    default_kinds = {"function", "method", "nested"}
    msgs = [
        {
            "role": "system",
            "content": (
                "Distill the code-audit rule below into a terse checklist of scope, allowed_kinds "
                "(function/method/nested), required condition, true exemptions, and things NOT to exempt. "
                "Return JSON only."
            ),
        },
        {"role": "user", "content": predicate},
    ]
    try:
        if hasattr(savant, "hedged_complete"):
            res = savant.hedged_complete(
                msgs, hedge_after_s=25.0, deadline_s=90.0,
                schema=("rule_spec", RULE_SPEC_SCHEMA), reasoning_effort="low", tag=tag,
            )
        else:
            res = savant.complete(
                msgs, schema=("rule_spec", RULE_SPEC_SCHEMA),
                reasoning_effort="low", tag=tag, stream=True, deadline_s=60.0,
            )
    except Exception:
        return "", default_kinds, 0.0, 0
    parsed = res.parsed or {}
    raw_kinds = parsed.get("allowed_kinds")
    if not isinstance(raw_kinds, list) or not raw_kinds:
        return "", default_kinds, float(getattr(res, "cost_usd", 0.0)), int(getattr(res.usage, "prompt_tokens", 0))
    kinds = {str(k) for k in raw_kinds if str(k) in default_kinds} or default_kinds
    xml = (
        "<compiled_rule_spec>\n"
        f"scope: {parsed.get('scope', '')}\n"
        f"allowed_kinds: {sorted(kinds)}\n"
        f"must_hold: {json.dumps(parsed.get('must_hold', []))}\n"
        f"exemptions: {json.dumps(parsed.get('exemptions', []))}\n"
        f"do_not_exempt: {json.dumps(parsed.get('do_not_exempt', []))}\n"
        "</compiled_rule_spec>\n"
    )
    return xml, kinds, float(getattr(res, "cost_usd", 0.0)), int(getattr(res.usage, "prompt_tokens", 0))


def confirm_candidates_v2(
    savant: Any,
    predicate: str,
    candidates: list[FunctionVerdict],
    files: dict[str, str],
    *,
    effort: str = "low",
    batch_units: int = CONFIRM_V2_BATCH_UNITS,
    batch_tokens: int = CONFIRM_V2_BATCH_TOKENS,
    max_workers: int = CONFIRM_V2_WORKERS,
    deadline_s: float = CONFIRM_V2_DEADLINE_S,
    hedge_after_s: float = CONFIRM_V2_HEDGE_AFTER_S,
    attempts: int = CONFIRM_V2_ATTEMPTS,
    stage_budget_s: float = CONFIRM_V2_STAGE_BUDGET_S,
    compile_spec: bool = True,
    tag: str = "sweep:confirm",
) -> dict[str, Any]:
    """AST-enriched parallel Savant 1.4 confirmation over Snap-flagged candidates."""
    from zerogrep.clients.savant import SavantDeadlineError

    t_stage = time.perf_counter()
    spec_xml = ""
    allowed_kinds = {"function", "method", "nested"}
    spec_cost = 0.0
    spec_tok = 0
    spec_calls = 0
    if compile_spec and len(candidates) >= 2:
        with ThreadPoolExecutor(max_workers=2) as ex_prep:
            f_spec = ex_prep.submit(compile_rule_spec, savant, predicate, tag=f"{tag}:spec")
            meta_map = build_repo_ast_meta(files)
            spec_xml, allowed_kinds, spec_cost, spec_tok = f_spec.result()
        spec_calls = 1
    else:
        meta_map = build_repo_ast_meta(files)

    active_candidates: list[FunctionVerdict] = []
    pred_low = (predicate or "").lower()
    wants_types = any(k in pred_low for k in ("class", "struct", "interface", "enum", "type "))
    for v in candidates:
        if v.unit.kind == "type" and not wants_types and "type" not in allowed_kinds:
            v.confirmed = False
            v.evidence = "[scope: kind=type excluded for function-level rule]"
        elif v.unit.kind in ("function", "method", "nested") and v.unit.kind not in allowed_kinds:
            v.confirmed = False
            v.evidence = f"[scope: kind={v.unit.kind} outside {sorted(allowed_kinds)}]"
        else:
            active_candidates.append(v)

    lines_of: dict[str, list[str]] = {}
    batches: list[list[tuple[str, FunctionVerdict, dict[str, Any], UnitMeta | None]]] = []
    cur: list[tuple[str, FunctionVerdict, dict[str, Any], UnitMeta | None]] = []
    cur_tok = 0

    # Group by (file, enclosing class, start line) so sibling methods of a class sit side by side.
    ordered = sorted(active_candidates, key=lambda v: (v.unit.file, v.unit.qualname.rsplit(".", 1)[0], v.unit.start))
    for v in ordered:
        lines = lines_of.setdefault(v.unit.file, to_lines(files.get(v.unit.file, "")))
        view = SnapSweeper._unit_view(v.unit, lines)
        key = f"{v.unit.file}::{v.unit.qualname}@{v.unit.start}"
        meta = meta_map.get(key)
        meta_txt = meta.render() if meta else ""
        t = _est_tokens(view["source"]) + _est_tokens(meta_txt) + 60
        if cur and (cur_tok + t > batch_tokens or len(cur) >= batch_units):
            batches.append(cur)
            cur, cur_tok = [], 0
        cur.append((f"c{len(cur)}", v, view, meta))
        cur_tok += t
    if cur:
        batches.append(cur)

    def run(batch: list[tuple[str, FunctionVerdict, dict[str, Any], UnitMeta | None]]) -> tuple[float, int, int, str | None]:
        parts: list[str] = []
        for cid, v, view, meta in batch:
            meta_block = f"<meta>\n{meta.render()}\n</meta>\n" if meta else ""
            parts.append(
                f'<candidate id="{cid}" file="{view["file"]}" name="{view["name"]}" '
                f'kind="{view["kind"]}" lines="{view["lines"]}" snap_score="{v.score:.2f}">\n'
                f"{meta_block}{view['source']}\n</candidate>"
            )
        user = f"<rule>\n{predicate}\n</rule>\n{spec_xml}\n<candidates>\n" + "\n".join(parts) + "\n</candidates>"
        msgs = [{"role": "system", "content": CONFIRM_V2_SYSTEM}, {"role": "user", "content": user}]
        cut = 0
        res = None
        if hasattr(savant, "hedged_complete"):
            rem = stage_budget_s - (time.perf_counter() - t_stage)
            if rem >= 10.0:
                try:
                    res = savant.hedged_complete(
                        msgs,
                        hedge_after_s=min(hedge_after_s, max(5.0, rem * 0.4)),
                        deadline_s=min(deadline_s, rem),
                        schema=("confirm_v2", CONFIRM_V2_SCHEMA),
                        reasoning_effort=effort,
                        tag=tag,
                    )
                except SavantDeadlineError:
                    cut += 1
                except Exception as e:
                    return 0.0, 0, cut, f"{type(e).__name__}: {e}"[:200]
        else:
            for att in range(max(1, attempts)):
                rem = stage_budget_s - (time.perf_counter() - t_stage)
                if rem < 6.0:
                    break
                call_deadline = min(deadline_s if att == 0 else deadline_s * 1.5, rem)
                try:
                    res = savant.complete(
                        msgs,
                        schema=("confirm_v2", CONFIRM_V2_SCHEMA),
                        reasoning_effort=effort,
                        tag=tag,
                        stream=True,
                        deadline_s=call_deadline,
                    )
                    break
                except SavantDeadlineError:
                    cut += 1
                except Exception as e:
                    return 0.0, 0, cut, f"{type(e).__name__}: {e}"[:200]
        if res is None and len(batch) >= 2 and (stage_budget_s - (time.perf_counter() - t_stage)) >= 15.0:
            # Split timed-out multi-item batch in half to recover from long reasoning stalls.
            mid = len(batch) // 2
            left = [(f"c{i}", v, vw, m) for i, (_, v, vw, m) in enumerate(batch[:mid])]
            right = [(f"c{i}", v, vw, m) for i, (_, v, vw, m) in enumerate(batch[mid:])]
            c1, t1, k1, e1 = run(left)
            c2, t2, k2, e2 = run(right)
            errs = "; ".join(e for e in (e1, e2) if e) or None
            return c1 + c2, t1 + t2, cut + k1 + k2, errs
        if res is None:
            return 0.0, 0, cut, f"no answer within {deadline_s:.0f}s in {cut} attempt(s)"
        by_id = {str(x.get("id")): x for x in (res.parsed or {}).get("verdicts") or [] if isinstance(x, dict)}
        for cid, v, _, meta in batch:
            hit = by_id.get(cid)
            if hit is None:
                continue
            viol = bool(hit.get("violates"))
            line = int(hit.get("line") or 0)
            ev = str(hit.get("evidence", ""))[:240]
            # Deterministic post-check: reject verdicts pointing into a nested def or outside this function.
            lo = v.unit.first if 0 < v.unit.first <= v.unit.start else v.unit.start
            if viol and line > 0 and (_in_nested_span(line, meta) or line < lo or line > v.unit.end):
                viol = False
                ev = f"[post-check dropped L{line} outside own body] {ev}"[:240]
            v.confirmed = viol
            v.evidence = ev
        return res.cost_usd, res.usage.prompt_tokens, cut, None

    out: dict[str, Any] = {
        "calls": len(batches) + spec_calls,
        "cost_usd": spec_cost,
        "input_tokens": spec_tok,
        "cut_off": 0,
        "errors": [],
        "allowed_kinds": sorted(allowed_kinds),
    }
    if batches:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(batches))) as ex:
            for c, t, cut, err in ex.map(run, batches):
                out["cost_usd"] += c
                out["input_tokens"] += t
                out["cut_off"] += cut
                if err:
                    out["errors"].append(err)
    return out


def sweep_rule_confirmed(
    sweeper: SnapSweeper,
    predicate: str,
    files: dict[str, str],
    outlines: dict[str, FileOutline],
    savant: Any,
    *,
    effort: str = "low",
    floor: float = CONFIRM_V2_FLOOR,
    threshold: float = SWEEP_THRESHOLD,
    tag: str = "sweep",
) -> RuleSweep:
    """Two-model exhaustive sweep: Snap 1.3 over every function, then AST-enriched Savant 1.4 confirmation."""
    t0 = time.perf_counter()
    out = RuleSweep(flagged=[], sweep=FunctionSweep([], 0, 0, SweepUsage()), mode="snap+savant-confirm")
    out.sweep = sweeper.sweep_focused(predicate, files, outlines, tag=f"{tag}:functions")
    t1 = time.perf_counter()
    out.timings["sweep_s"] = t1 - t0
    cands = [v for v in out.sweep.verdicts if v.score >= floor]
    out.candidates = len(cands)
    if cands and savant is not None:
        c = confirm_candidates_v2(savant, predicate, cands, files, effort=effort, tag=f"{tag}:confirm")
        out.confirm_calls, out.confirm_cost_usd, out.confirm_tokens = c["calls"], c["cost_usd"], c["input_tokens"]
        out.confirm_cut_off, out.confirm_errors = c["cut_off"], c["errors"]
    out.timings["confirm_s"] = time.perf_counter() - t1
    out.flagged = sorted(
        (v for v in cands if v.confirmed or (v.confirmed is None and v.score >= threshold)),
        key=lambda v: (v.unit.file, v.unit.start),
    )
    out.near = sorted(
        (v for v in out.sweep.verdicts if SWEEP_NEAR_FLOOR <= v.score < floor),
        key=lambda v: (-v.score, v.unit.file, v.unit.start),
    )[:15]
    return out


__all__ = [
    "CONFIRM_V2_ATTEMPTS",
    "CONFIRM_V2_BATCH_TOKENS",
    "CONFIRM_V2_BATCH_UNITS",
    "CONFIRM_V2_DEADLINE_S",
    "CONFIRM_V2_FLOOR",
    "CONFIRM_V2_HEDGE_AFTER_S",
    "CONFIRM_V2_SCHEMA",
    "CONFIRM_V2_STAGE_BUDGET_S",
    "CONFIRM_V2_SYSTEM",
    "CONFIRM_V2_WORKERS",
    "RULE_SPEC_SCHEMA",
    "UnitMeta",
    "build_repo_ast_meta",
    "compile_rule_spec",
    "confirm_candidates_v2",
    "sweep_rule_confirmed",
]
