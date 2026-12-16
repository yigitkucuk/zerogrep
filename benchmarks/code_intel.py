"""Extra code-context baselines: LSP-style navigation (jedi), an Aider-style ranked repo map, embedding RAG.

* JediNav     find_definition / find_references over the checkout (and sibling dependency repos), the
              go-to-definition and find-references an editor's language server offers.
* RepoMap     Aider's repo-map idea rebuilt on Python's `ast` (Aider uses tree-sitter tags): files are nodes,
              an edge runs from a file that references an identifier to each file that defines it, weighted
              by sqrt(#references), x10 for identifiers named in the task and x0.1 for private names
              (Aider's weights). Personalised PageRank ranks the files; the top files' signatures fill a
              token budget. Not Aider itself: same model as every other arm, no Aider prompts.
* EmbedRAG    dense retrieval: BAAI/bge-small-en-v1.5 (fastembed, ONNX) over the same 1,200-character
              chunks as the BM25 baseline, cosine top-k filling the same 64K-token budget.
"""

from __future__ import annotations

import ast
import hashlib
import math
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any

from benchmarks.rag_baseline import CONTEXT_BUDGET_TOKENS, Chunk, chunk_file, tokenize

MAX_OUT_CHARS = 12_000


def _clip(text: str, limit: int = MAX_OUT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n…[truncated {len(text) - limit} chars]"


def _py_files(roots: dict[str, Path]) -> dict[str, Path]:
    """Display path -> absolute path for every tracked .py file under each root ('' = primary)."""
    import subprocess

    out: dict[str, Path] = {}
    for prefix, base in roots.items():
        ls = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "*.py"], cwd=base,
                            capture_output=True, text=True).stdout
        for rel in ls.splitlines():
            if rel:
                out[(f"{prefix}/" if prefix else "") + rel] = base / rel
    return out


# --------------------------------------------------------------------------------------
# LSP-style navigation (jedi)
# --------------------------------------------------------------------------------------
class JediNav:
    """Workspace symbols (an AST definition index) + jedi find-references, as an editor's language server offers.

    jedi skips projects under hidden directories (such as `.bench_cache/`), so each root is reached through a
    symlink in the temp dir; results are mapped back to repository paths and anything outside the roots
    (site-packages) is dropped.
    """

    def __init__(self, root: Path, extras: dict[str, Path] | None = None) -> None:
        import tempfile

        import jedi

        roots = {"": Path(root).resolve(), **{k: Path(v).resolve() for k, v in (extras or {}).items()}}
        link_dir = Path(tempfile.gettempdir()) / "zg_jedi"
        link_dir.mkdir(parents=True, exist_ok=True)
        self.links: dict[str, tuple[Path, Path]] = {}
        for prefix, base in roots.items():
            link = link_dir / hashlib.sha256(str(base).encode()).hexdigest()[:12]
            if not link.is_symlink() or link.resolve() != base:
                if link.is_symlink() or link.exists():
                    link.unlink()
                link.symlink_to(base, target_is_directory=True)
            self.links[prefix] = (base, link)
        sys_path = [str(link / sub) for _, link in self.links.values() for sub in ("", "src")
                    if (link / sub).is_dir()]
        self.projects = {prefix: jedi.Project(path=str(link), added_sys_path=sys_path, smart_sys_path=False)
                         for prefix, (_, link) in self.links.items()}
        self.index: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for rel, path in _py_files(roots).items():
            defs, _ = _defs_and_refs(path.read_text(errors="replace"), qualified=True)
            for qual, line, sig in defs:
                self.index[qual].append((rel, line, sig.strip()))
                bare = qual.rsplit(".", 1)[-1]
                if bare != qual:
                    self.index[bare].append((rel, line, sig.strip()))
        self._lock = threading.Lock()  # jedi caches are not thread-safe

    def _abs_link(self, rel: str) -> tuple[str, Path]:
        head, _, rest = rel.partition("/")
        if head in self.links and head and rest:
            return head, self.links[head][1] / rest
        return "", self.links[""][1] / rel

    def _to_rel(self, module_path: Any) -> str | None:
        if module_path is None:
            return None
        p = str(module_path)
        for prefix, (base, link) in self.links.items():
            for anchor in (str(link), str(base)):
                if p.startswith(anchor + "/"):
                    rel = p[len(anchor) + 1:]
                    return f"{prefix}/{rel}" if prefix else rel
        return None

    def find_definition(self, a: dict[str, Any]) -> str:
        symbol = str(a.get("symbol", "")).strip()
        if not symbol:
            return "error: empty symbol"
        hits = self.index.get(symbol, [])
        if not hits:
            return "no definitions"
        lines = [f"{rel}:{line}: {sig[:200]}" for rel, line, sig in hits[:40]]
        return _clip("\n".join(lines) + (f"\n…{len(hits) - 40} more" if len(hits) > 40 else ""))

    def find_references(self, a: dict[str, Any]) -> str:
        import jedi

        symbol = str(a.get("symbol", "")).strip()
        want_path = str(a.get("path") or "").strip()
        if not symbol:
            return "error: empty symbol"
        defs = self.index.get(symbol, [])
        if want_path:
            defs = [d for d in defs if d[0] == want_path] or defs
        if not defs:
            return "no definition found for that symbol"
        seen: set[tuple[str, int]] = set()
        refs: list[str] = []
        bare = symbol.rsplit(".", 1)[-1]
        with self._lock:
            for rel, line, _ in defs[:3]:
                prefix, path = self._abs_link(rel)
                try:
                    code = path.read_text(errors="replace").split("\n")[line - 1]
                    col = code.index(bare)
                    found = jedi.Script(path=str(path), project=self.projects[prefix]).get_references(
                        line, col, scope="project")
                except Exception as e:
                    refs.append(f"error resolving {rel}:{line}: {type(e).__name__}")
                    continue
                for r in found:
                    rrel = self._to_rel(r.module_path)
                    if rrel is None or (rrel, r.line) in seen:
                        continue
                    seen.add((rrel, r.line))
                    refs.append(f"{rrel}:{r.line}: {(r.get_line_code() or '').strip()[:200]}")
        if not refs:
            return "no references"
        return _clip("\n".join(refs[:150]) + (f"\n…{len(refs) - 150} more" if len(refs) > 150 else ""))


# --------------------------------------------------------------------------------------
# Aider-style ranked repo map
# --------------------------------------------------------------------------------------
def _defs_and_refs(text: str, qualified: bool = False) -> tuple[list[tuple[str, int, str]], dict[str, int]]:
    """(name, line, signature) for classes/functions/UPPER_CASE constants, plus identifier reference counts.
    With `qualified`, methods are named `Class.method`."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], {}
    defs: list[tuple[str, int, str]] = []

    def walk(body: list[ast.stmt], depth: int, scope: str = "") -> None:
        for node in body:
            name = f"{scope}{getattr(node, 'name', '')}" if qualified else getattr(node, "name", "")
            if isinstance(node, ast.ClassDef):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                defs.append((name, node.lineno, "  " * depth + (f"class {node.name}({bases}):" if bases
                                                                 else f"class {node.name}:")))
                walk(node.body, depth + 1, f"{name}." if qualified else "")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sig = ast.unparse(node.args)
                sig = sig if len(sig) <= 140 else sig[:137] + "..."
                ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
                kw = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                defs.append((name, node.lineno, "  " * depth + f"{kw} {node.name}({sig}){ret}: ..."))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and depth == 0:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and t.id.isupper():
                        defs.append((t.id, node.lineno, f"{t.id} = ..."))

    walk(tree.body, 0)
    refs: dict[str, int] = defaultdict(int)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            refs[node.id] += 1
        elif isinstance(node, ast.Attribute):
            refs[node.attr] += 1
    return defs, dict(refs)


class RepoMap:
    def __init__(self, root: Path, extras: dict[str, Path] | None = None) -> None:
        roots = {"": Path(root).resolve(), **{k: Path(v).resolve() for k, v in (extras or {}).items()}}
        self.files = _py_files(roots)
        self.defs: dict[str, list[tuple[str, int, str]]] = {}
        self.refs: dict[str, dict[str, int]] = {}
        definers: dict[str, set[str]] = defaultdict(set)
        for rel, path in self.files.items():
            d, r = _defs_and_refs(path.read_text(errors="replace"))
            self.defs[rel], self.refs[rel] = d, r
            for name, _, _ in d:
                definers[name].add(rel)
        self.definers = dict(definers)

    def rank(self, task: str) -> list[tuple[str, float]]:
        mentioned = {t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", task)}
        mentioned_lower = {t.lower() for t in mentioned} | set(tokenize(task))
        nodes = list(self.files)
        idx = {n: i for i, n in enumerate(nodes)}
        out_w: list[dict[int, float]] = [defaultdict(float) for _ in nodes]
        for rel, refs in self.refs.items():
            src = idx[rel]
            for ident, cnt in refs.items():
                for dst_rel in self.definers.get(ident, ()):
                    if dst_rel == rel:
                        continue
                    mul = 10.0 if ident in mentioned else 1.0
                    if ident.startswith("_"):
                        mul *= 0.1
                    out_w[src][idx[dst_rel]] += mul * math.sqrt(cnt)
        # Personalisation: files whose path or defined names match the task's words (Aider: mentioned files/idents).
        pers = [0.0] * len(nodes)
        for rel in nodes:
            ptoks = set(tokenize(rel))
            names = {n for n, _, _ in self.defs[rel]}
            score = len(ptoks & mentioned_lower) + 2 * len(names & mentioned)
            pers[idx[rel]] = float(score)
        total = sum(pers)
        pers = [p / total for p in pers] if total else [1.0 / len(nodes)] * len(nodes)
        rank = list(pers)
        for _ in range(40):
            nxt = [0.15 * p for p in pers]
            dangling = 0.0
            for i, edges in enumerate(out_w):
                s = sum(edges.values())
                if not s:
                    dangling += rank[i]
                    continue
                for j, w in edges.items():
                    nxt[j] += 0.85 * rank[i] * w / s
            for j in range(len(nodes)):
                nxt[j] += 0.85 * dangling * pers[j]
            rank = nxt
        return sorted(((nodes[i], r) for i, r in enumerate(rank)), key=lambda kv: (-kv[1], kv[0]))

    def render(self, task: str, budget_tokens: int = 8_000) -> str:
        """Ranked map within a budget (~4 chars/token), like Aider's map for a chat with no files added."""
        budget_chars = budget_tokens * 4
        blocks, used = [], 0
        for rel, _ in self.rank(task):
            sigs = [s for _, _, s in self.defs[rel]]
            if not sigs:
                continue
            block = rel + ":\n" + "\n".join("│" + s for s in sigs[:60]) + ("\n│..." if len(sigs) > 60 else "")
            if used + len(block) > budget_chars:
                if used > budget_chars * 0.9:
                    break
                continue
            blocks.append(block)
            used += len(block) + 1
        return "\n".join(blocks)


# --------------------------------------------------------------------------------------
# Embedding RAG
# --------------------------------------------------------------------------------------
EMBED_MODEL = "BAAI/bge-small-en-v1.5"


class EmbedRAG:
    def __init__(self, files: dict[str, str], cache_dir: Path, counter: Any = None) -> None:
        import numpy as np
        from fastembed import TextEmbedding

        from zerogrep.tokens import TokenCounter

        self.counter = counter or TokenCounter()
        self.chunks: list[Chunk] = []
        for path in sorted(files):
            self.chunks.extend(chunk_file(path, files[path]))
        self.model = TextEmbedding(EMBED_MODEL)
        texts = [f"{c.path}\n{c.text}" for c in self.chunks]
        key = hashlib.sha256("\x00".join(texts).encode()).hexdigest()[:16]
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache = cache_dir / f"{EMBED_MODEL.replace('/', '_')}_{key}.npy"
        if cache.exists():
            self.matrix = np.load(cache)
        else:
            self.matrix = np.asarray(list(self.model.passage_embed(texts, batch_size=64)), dtype=np.float32)
            np.save(cache, self.matrix)
        self.matrix /= np.linalg.norm(self.matrix, axis=1, keepdims=True) + 1e-9
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, config: Any, cache_dir: Path) -> EmbedRAG:
        from zerogrep.packer.canonical import scan_tree

        files, _ = scan_tree(config)
        return cls(files, cache_dir)

    def retrieve(self, query: str, budget_tokens: int = CONTEXT_BUDGET_TOKENS) -> list[Chunk]:
        import numpy as np

        with self._lock:
            q = np.asarray(list(self.model.query_embed([query]))[0], dtype=np.float32)
        q /= np.linalg.norm(q) + 1e-9
        order = np.argsort(-(self.matrix @ q), kind="stable")
        out, used = [], 0
        for i in order:
            c = self.chunks[int(i)]
            t = self.counter.count(c.render())
            if used + t > budget_tokens:
                continue
            out.append(c)
            used += t
            if used >= budget_tokens - 200:
                break
        return out

    def render_context(self, chunks: list[Chunk]) -> str:
        return "<retrieved_context>\n" + "\n".join(c.render() for c in chunks) + "\n</retrieved_context>"
