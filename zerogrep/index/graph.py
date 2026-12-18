"""Lightweight, index-free 1-hop directional dependency graph for `locate` & `narrow`.

Grounded in two 2026 localization findings:
  * LARGER (arXiv:2605.16352): turning lexical/skeleton matches into structural entry points
    and expanding their local neighborhood recovers imports, re-exports, and base classes
    that never share issue keywords.
  * GraphScent (arXiv:2611.17527): directional relevance asymmetry — upstream callers/importers,
    enclosing scopes, and base-class definitions carry strong signal toward the repair target,
    while arbitrary downstream utility callees are noisy unless referenced by multiple seeds.

Zero external databases, zero persistent indices: built on demand from `files` in milliseconds
using Python `ast` and lightweight import/inheritance regexes for JS/TS, Go, Rust, Java, C/C++, Ruby, PHP.
"""

from __future__ import annotations

import ast
import heapq
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath

from zerogrep.index.lexical import terms

_JS_IMPORT = re.compile(r"""(?:import|export)\s+[^'"]*?\sfrom\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)""")
_JS_EXTENDS = re.compile(r"\b(?:extends|implements)\s+([A-Za-z_$][\w$]*)")
_GO_IMPORT = re.compile(r'"([A-Za-z0-9_.\-/]+)"')
_RUST_MOD = re.compile(r"^\s*(?:pub\s+)?mod\s+([A-Za-z_]\w*)\s*;", re.M)
_RUST_USE = re.compile(r"\buse\s+(?:crate|super|self)::([A-Za-z0-9_:]+)")
_C_INCLUDE = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.M)
_JAVA_IMPORT = re.compile(r"^\s*import\s+(?:static\s+)?([A-Za-z_][\w.]*)\s*;", re.M)
_JAVA_EXTENDS = re.compile(r"\b(?:extends|implements)\s+([A-Za-z_][\w$]*)")
_RUBY_REQ = re.compile(r"""^\s*require_relative\s+['"]([^'"]+)['"]""", re.M)
_PHP_USE = re.compile(r"^\s*use\s+([A-Za-z_][A-Za-z0-9_\\]*)", re.M)
_DEF_TYPE = re.compile(r"\b(?:class|interface|struct|trait|enum)\s+([A-Za-z_]\w*)")


def _build_lookup(paths: Iterable[str]) -> tuple[set[str], dict[str, str], dict[str, list[str]], dict[str, list[str]]]:
    path_set = set(paths)
    py_mod: dict[str, str] = {}
    by_stem: dict[str, list[str]] = defaultdict(list)
    by_tail: dict[str, list[str]] = defaultdict(list)
    for p in sorted(path_set):
        pp = PurePosixPath(p)
        by_stem[pp.stem].append(p)
        # Last 2 path segments without extension (helps resolve Go/Java/PHP/Rust imports).
        no_ext = p[:-len(pp.suffix)] if pp.suffix else p
        parts = no_ext.split("/")
        for k in (1, 2, 3):
            if len(parts) >= k:
                by_tail["/".join(parts[-k:])].append(p)
        if p.endswith(".py"):
            mod = no_ext.replace("/", ".")
            if mod.endswith(".__init__"):
                mod = mod[:-9]
            for lead in ("src.", "lib."):
                if mod.startswith(lead):
                    py_mod.setdefault(mod[len(lead):], p)
            py_mod[mod] = p
    return path_set, py_mod, by_stem, by_tail


def _resolve_py_import(
    src_path: str,
    module: str | None,
    names: list[str],
    level: int,
    py_mod: dict[str, str],
) -> list[str]:
    out: list[str] = []
    if level > 0:
        parts = PurePosixPath(src_path).parts[:-1]
        if level - 1 > len(parts):
            return out
        base_parts = parts[: len(parts) - (level - 1)]
        for lead in ("src", "lib"):
            if base_parts and base_parts[0] == lead:
                base_parts = base_parts[1:]
                break
        prefix = ".".join(base_parts)
        target_mod = f"{prefix}.{module}" if (prefix and module) else (module or prefix)
    else:
        target_mod = module or ""
    if not target_mod:
        return out
    if target_mod in py_mod:
        out.append(py_mod[target_mod])
    for nm in names:
        if nm == "*":
            continue
        sub = f"{target_mod}.{nm}"
        if sub in py_mod:
            out.append(py_mod[sub])
    return out


def _file_edges(
    path: str,
    text: str,
    path_set: set[str],
    py_mod: dict[str, str],
    by_tail: dict[str, list[str]],
) -> tuple[list[str], list[str]]:
    """Return `(imported_paths, base_class_names)` for one file."""
    imports: list[str] = []
    bases: list[str] = []
    pp = PurePosixPath(path)
    suf = pp.suffix.lower()
    parent = pp.parent

    if suf in (".py", ".pyi"):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            return imports, bases
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imports.extend(_resolve_py_import(path, node.module, [a.name for a in node.names], node.level, py_mod))
            elif isinstance(node, ast.Import):
                for a in node.names:
                    imports.extend(_resolve_py_import(path, a.name, [], 0, py_mod))
            elif isinstance(node, ast.ClassDef):
                for b in node.bases:
                    if isinstance(b, ast.Subscript):
                        b = b.value
                    if isinstance(b, ast.Attribute):
                        bases.append(b.attr)
                    elif isinstance(b, ast.Name):
                        bases.append(b.id)
        return imports, bases

    if suf in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"):
        for m in _JS_IMPORT.finditer(text):
            spec = m.group(1) or m.group(2)
            if not spec or not spec.startswith("."):
                continue
            cand_base = (parent / spec).as_posix()
            # Normalize `..`
            norm_parts: list[str] = []
            for part in cand_base.split("/"):
                if part in ("", "."):
                    continue
                if part == ".." and norm_parts:
                    norm_parts.pop()
                else:
                    norm_parts.append(part)
            norm = "/".join(norm_parts)
            # Strip trailing .js -> try .ts/.tsx
            stem = norm[:-3] if norm.endswith((".js", ".mjs", ".cjs")) else norm
            for ext in ("", ".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.tsx", "/index.js", "/index.jsx"):
                if stem + ext in path_set:
                    imports.append(stem + ext)
                    break
        bases.extend(m.group(1) for m in _JS_EXTENDS.finditer(text))
        return imports, bases

    if suf == ".rs":
        for m in _RUST_MOD.finditer(text):
            nm = m.group(1)
            for cand in ((parent / f"{nm}.rs").as_posix(), (parent / nm / "mod.rs").as_posix()):
                if cand in path_set:
                    imports.append(cand)
        for m in _RUST_USE.finditer(text):
            seg = m.group(1).split("::")
            for k in (2, 1):
                if len(seg) >= k:
                    hits = by_tail.get("/".join(seg[:k]), ())
                    if len(hits) <= 2:
                        imports.extend(hits)
                        break
        return imports, bases

    if suf == ".go":
        # Only inspect the top import block for speed.
        head = text[:4000]
        for m in _GO_IMPORT.finditer(head):
            pkg = m.group(1)
            parts = pkg.split("/")
            tail = "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]
            hits = [p for p in path_set if p.endswith(".go") and not p.endswith("_test.go") and f"/{tail}/" in f"/{p}"]
            if 1 <= len(hits) <= 6:
                imports.extend(hits)
        return imports, bases

    if suf in (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh"):
        for m in _C_INCLUDE.finditer(text[:8000]):
            inc = m.group(1)
            rel = (parent / inc).as_posix()
            if rel in path_set:
                imports.append(rel)
            elif inc in path_set:
                imports.append(inc)
        return imports, bases

    if suf == ".java":
        for m in _JAVA_IMPORT.finditer(text[:6000]):
            imp = m.group(1).replace(".", "/")
            hits = by_tail.get("/".join(imp.split("/")[-2:]), ())
            if len(hits) <= 2:
                imports.extend(hits)
        bases.extend(m.group(1) for m in _JAVA_EXTENDS.finditer(text))
        return imports, bases

    if suf == ".rb":
        for m in _RUBY_REQ.finditer(text[:4000]):
            rel = (parent / (m.group(1) + ".rb")).as_posix()
            if rel in path_set:
                imports.append(rel)
        return imports, bases

    if suf == ".php":
        for m in _PHP_USE.finditer(text[:4000]):
            tail = m.group(1).replace("\\", "/").split("/")[-1]
            hits = by_tail.get(tail, ())
            if len(hits) <= 2:
                imports.extend(hits)
        return imports, bases

    return imports, bases


def expand_graph_neighbors(
    seeds: list[str],
    files: Mapping[str, str],
    outlines: Mapping[str, str],
    task: str,
    *,
    limit: int = 10,
    top_seeds: int = 6,
) -> list[tuple[str, float, str]]:
    """Return up to `limit` 1-hop structural neighbors `(path, score, reason)` not in `seeds`."""
    active_seeds = [s for s in seeds[:top_seeds] if s in files]
    if not active_seeds:
        return []
    seed_set = set(seeds)
    path_set, py_mod, _by_stem, by_tail = _build_lookup(files)
    task_terms = set(terms(task))

    # Build lightweight type-name -> defining files map from outlines (max 3 owners so generic names are skipped).
    type_owners: dict[str, set[str]] = defaultdict(set)
    for p, ol in outlines.items():
        for nm in _DEF_TYPE.findall(ol):
            if len(nm) >= 3 and len(type_owners[nm]) <= 4:
                type_owners[nm].add(p)

    scores: Counter[str] = Counter()
    reasons: dict[str, list[str]] = defaultdict(list)

    # 1. Forward 1-hop from top seeds: base classes + direct imports (boosted by how many seeds share them).
    import_counts: Counter[str] = Counter()
    seed_bases: set[str] = set()
    for rank, s in enumerate(active_seeds):
        w_seed = 1.0 / (1.0 + 0.25 * rank)
        imps, bases = _file_edges(s, files[s], path_set, py_mod, by_tail)
        seed_bases.update(bases)
        for tgt in set(imps):
            if tgt != s and tgt not in seed_set:
                import_counts[tgt] += 1
                # Extra boost for `__init__.py` re-export hubs & same-package imports.
                pkg_bonus = 1.4 if PurePosixPath(tgt).parent == PurePosixPath(s).parent else 1.0
                init_bonus = 1.3 if tgt.endswith("/__init__.py") else 1.0
                scores[tgt] += 2.2 * w_seed * pkg_bonus * init_bonus
                if len(reasons[tgt]) < 2:
                    reasons[tgt].append(f"imported_by:{s.rsplit('/', 1)[-1]}")

    for tgt, cnt in import_counts.items():
        if cnt >= 2:
            scores[tgt] += 2.0 * cnt  # shared dependency across multiple top seeds

    for base in seed_bases:
        owners = type_owners.get(base, ())
        if 1 <= len(owners) <= 3:
            for o in owners:
                if o not in seed_set:
                    scores[o] += 4.0
                    if len(reasons[o]) < 2:
                        reasons[o].append(f"base_class:{base}")

    # 2. Reverse 1-hop (upstream importers/callers — GraphScent asymmetry): fast outline/text scan.
    seed_mods: dict[str, list[re.Pattern[str]]] = {}
    seed_parents = {PurePosixPath(s).parent for s in active_seeds[:6]}
    for s in active_seeds[:6]:
        pp = PurePosixPath(s)
        stem = pp.parent.name if pp.name == "__init__.py" else pp.stem
        if len(stem) >= 4:
            seed_mods[s] = [re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stem)}(?![A-Za-z0-9_])")]
    if seed_mods:
        for p, ol in outlines.items():
            if p in seed_set or not ol:
                continue
            head = ol[:800]
            if "imports:" not in head and "import" not in head and "from" not in head and "require" not in head:
                continue
            hit_seeds = [s for s, pats in seed_mods.items() if any(pat.search(head) for pat in pats)]
            if not hit_seeds:
                continue
            if task_terms:
                # Require at least some task-term overlap in path/outline so ubiquitous importers don't flood.
                overlap = len(task_terms & set(terms(p + " " + ol[:1000])))
                if overlap >= 1:
                    scores[p] += 1.5 * len(hit_seeds) * (1.0 + 0.5 * min(overlap, 4))
                    if len(reasons[p]) < 2:
                        reasons[p].append(f"imports:{hit_seeds[0].rsplit('/', 1)[-1]}")
            else:
                # When callers pass no task (e.g. diff/PR neighborhood expansion), rank by shared seed count,
                # same-package proximity, and non-test priority instead of returning 0 reverse edges.
                pkg_bonus = 1.5 if PurePosixPath(p).parent in seed_parents else 1.0
                low_p = f"/{p.lower()}"
                test_pen = 0.6 if any(t in low_p for t in ("/test/", "/tests/", "/__tests__/", "_test.", ".spec.")) else 1.0
                scores[p] += 1.4 * len(hit_seeds) * pkg_bonus * test_pen
                if len(reasons[p]) < 2:
                    reasons[p].append(f"imports:{hit_seeds[0].rsplit('/', 1)[-1]}")

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [(p, round(sc, 3), ",".join(reasons[p])) for p, sc in ranked]


def topological_sort_files(paths: Iterable[str], files: Mapping[str, str]) -> list[str]:
    """Deterministic topological order (core dependencies first, tie-broken lexicographically).

    Prefix-cache safe: identical files always produce the exact same order.
    """
    ordered = sorted(paths)
    if len(ordered) <= 1:
        return ordered
    path_set, py_mod, _by_stem, by_tail = _build_lookup(ordered)
    in_deg: dict[str, int] = dict.fromkeys(ordered, 0)
    dependents: dict[str, list[str]] = defaultdict(list)
    for p in ordered:
        text = files.get(p, "")
        imps, _ = _file_edges(p, text, path_set, py_mod, by_tail)
        for dep in sorted(set(imps)):
            if dep != p and dep in path_set:
                dependents[dep].append(p)
                in_deg[p] += 1
    heap = [p for p in ordered if in_deg[p] == 0]
    heapq.heapify(heap)
    out: list[str] = []
    seen: set[str] = set()
    while len(out) < len(ordered):
        if not heap:
            # Break cycle deterministically by smallest remaining lexicographic path.
            nxt = next(p for p in ordered if p not in seen)
            heapq.heappush(heap, nxt)
        u = heapq.heappop(heap)
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
        for v in dependents.get(u, ()):
            in_deg[v] -= 1
            if in_deg[v] == 0 and v not in seen:
                heapq.heappush(heap, v)
    return out


__all__ = ["expand_graph_neighbors", "topological_sort_files"]
