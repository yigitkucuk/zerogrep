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
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from zerogrep.index.skeleton import FileOutline
from zerogrep.packer.secrets import to_lines
from zerogrep.tools.sweep import (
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
CONFIRM_V2_WORKERS = 8
CONFIRM_V2_DEADLINE_S = 35.0
CONFIRM_V2_ATTEMPTS = 2
CONFIRM_V2_STAGE_BUDGET_S = 80.0

CONFIRM_V2_SYSTEM = """You are ZeroGrep Confirm, the precision verification stage of an exhaustive code audit.

Stage 1 (Snap 1.3) scanned EVERY function in the repository and flagged the candidate functions below.
Each <candidate> includes:
- `kind`: whether it is a `module-level function`, a `method of class X`, or a `function nested inside Y`;
- its exact numbered source (lines prefixed by "N| ", which is not part of the code);
- a <meta> block computed from the file's real AST: enclosing class & bases (including Protocol/ABC),
  decorators, structural flags (stub/dunder/overrides), exact parameter breakdown (counts with and
  without self/cls), referenced module imports, and `nested_defs` line spans.

For EACH candidate decide whether THIS function's OWN code violates <rule> strictly as documented:
1. Enforce scope strictly using `kind`: when a rule specifically targets functions (`function definitions`)
   rather than class methods (or vice versa, e.g. `instance method definitions` vs `class method` vs
   `static method` vs standalone `function`), a `method of class X` does NOT match a standalone-function-only
   rule unless the rule applies to both functions and methods.
2. Enforce every exemption stated or implied by the rule and Python conventions: e.g., Protocol/ABC
   methods, `@overload` stubs, `@abstractmethod`, `@override` / overriding a base-class method,
   stub bodies (`...`, `pass`, `raise NotImplementedError`), dunder methods, re-raising/raising or logging
   handlers, and parameter-counting exclusions (`self`/`cls`, `*args`/`**kwargs`, defaults).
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
                    )
                    walk(node.body, f"{prefix}{node.name}.", "function", None, cur_path, cur_imports)
                elif isinstance(node, ast.If | ast.Try | ast.With | ast.AsyncWith | ast.For | ast.While):
                    for sub_attr in ("body", "orelse", "finalbody"):
                        walk(getattr(node, sub_attr, []) or [], prefix, parent, cls_info, cur_path, cur_imports)
                    for h in getattr(node, "handlers", []) or []:
                        walk(h.body, prefix, parent, cls_info, cur_path, cur_imports)

        walk(tree.body, "", "module", None, path, mod_imports)
    return out


def _in_nested_span(line: int, meta: UnitMeta | None) -> bool:
    if not meta or line <= 0:
        return False
    return any(lo <= line <= hi for _, lo, hi in meta.nested_defs)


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
    attempts: int = CONFIRM_V2_ATTEMPTS,
    stage_budget_s: float = CONFIRM_V2_STAGE_BUDGET_S,
    tag: str = "sweep:confirm",
) -> dict[str, Any]:
    """AST-enriched parallel Savant 1.4 confirmation over Snap-flagged candidates."""
    from zerogrep.clients.savant import SavantDeadlineError

    t_stage = time.perf_counter()
    meta_map = build_repo_ast_meta(files)
    lines_of: dict[str, list[str]] = {}
    batches: list[list[tuple[str, FunctionVerdict, dict[str, Any], UnitMeta | None]]] = []
    cur: list[tuple[str, FunctionVerdict, dict[str, Any], UnitMeta | None]] = []
    cur_tok = 0

    # Group by (file, enclosing class, start line) so sibling methods of a class sit side by side.
    ordered = sorted(candidates, key=lambda v: (v.unit.file, v.unit.qualname.rsplit(".", 1)[0], v.unit.start))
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
        user = f"<rule>\n{predicate}\n</rule>\n\n<candidates>\n" + "\n".join(parts) + "\n</candidates>"
        cut = 0
        res = None
        for att in range(max(1, attempts)):
            rem = stage_budget_s - (time.perf_counter() - t_stage)
            if rem < 6.0:
                break
            call_deadline = min(deadline_s if att == 0 else deadline_s * 1.5, rem)
            try:
                res = savant.complete(
                    [{"role": "system", "content": CONFIRM_V2_SYSTEM}, {"role": "user", "content": user}],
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

    out: dict[str, Any] = {"calls": len(batches), "cost_usd": 0.0, "input_tokens": 0, "cut_off": 0, "errors": []}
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
    return out


__all__ = [
    "CONFIRM_V2_ATTEMPTS",
    "CONFIRM_V2_BATCH_TOKENS",
    "CONFIRM_V2_BATCH_UNITS",
    "CONFIRM_V2_DEADLINE_S",
    "CONFIRM_V2_FLOOR",
    "CONFIRM_V2_SCHEMA",
    "CONFIRM_V2_STAGE_BUDGET_S",
    "CONFIRM_V2_SYSTEM",
    "CONFIRM_V2_WORKERS",
    "UnitMeta",
    "build_repo_ast_meta",
    "confirm_candidates_v2",
    "sweep_rule_confirmed",
]
