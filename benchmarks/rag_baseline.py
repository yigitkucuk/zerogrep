"""Honest 64K-token Hybrid RAG baseline: BM25 + TF-IDF cosine fused with Reciprocal Rank Fusion.

* Same file set as the ZeroGrep packer (same hygiene rules, same repos, same pins).
* 1,200-character chunks with 200-character overlap, snapped to line boundaries, each carrying
  its path and line range so its citations can be verified by the same Gate-1 verifier.
* Retrieval fills up to 64K tokens of context in fused-rank order.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from rank_bm25 import BM25Okapi
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import linear_kernel

from zerogrep.packer.canonical import PackConfig, scan_tree
from zerogrep.tokens import TokenCounter

CHUNK_CHARS = 1200
CHUNK_OVERLAP = 200
RRF_K = 60
CONTEXT_BUDGET_TOKENS = 64_000

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*|\d+")
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")


def tokenize(text: str) -> list[str]:
    """Identifier-aware tokenizer: splits snake_case, CamelCase, dotted and path names."""
    text = _CAMEL.sub(r"\1 \2", text)
    return [t.lower() for t in _TOKEN.findall(text) if len(t) > 1]


@dataclass
class Chunk:
    path: str
    start_line: int
    end_line: int
    text: str

    def render(self) -> str:
        lines = self.text.split("\n")
        body = "\n".join(f"{self.start_line + i}| {line}" for i, line in enumerate(lines))
        return f'<chunk path="{self.path}" lines="{self.start_line}-{self.end_line}">\n{body}\n</chunk>'


def chunk_file(path: str, text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[Chunk]:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    chunks: list[Chunk] = []
    i = 0
    while i < len(lines):
        j, chars = i, 0
        while j < len(lines) and (chars + len(lines[j]) + 1 <= size or j == i):
            chars += len(lines[j]) + 1
            j += 1
        chunks.append(Chunk(path, i + 1, j, "\n".join(lines[i:j])))
        if j >= len(lines):
            break
        # Step back so consecutive chunks overlap by ~`overlap` characters.
        back, k = 0, j
        while k > i + 1 and back + len(lines[k - 1]) + 1 <= overlap:
            back += len(lines[k - 1]) + 1
            k -= 1
        i = max(k, i + 1)
    return chunks


class HybridRAG:
    def __init__(self, files: dict[str, str], counter: TokenCounter | None = None) -> None:
        self.counter = counter or TokenCounter()
        self.chunks: list[Chunk] = []
        for path in sorted(files):
            self.chunks.extend(chunk_file(path, files[path]))
        docs = [tokenize(c.path) * 2 + tokenize(c.text) for c in self.chunks]
        self.bm25 = BM25Okapi(docs)
        self.tfidf = TfidfVectorizer(tokenizer=tokenize, lowercase=False, token_pattern=None,
                                     sublinear_tf=True, min_df=1)
        self.matrix = self.tfidf.fit_transform([f"{c.path}\n{c.text}" for c in self.chunks])

    @classmethod
    def from_config(cls, config: PackConfig, counter: TokenCounter | None = None) -> HybridRAG:
        files, _ = scan_tree(config)
        return cls(files, counter)

    def rank(self, query: str, top_n: int = 400) -> list[tuple[int, float]]:
        q = tokenize(query)
        bm = self.bm25.get_scores(q)
        bm_order = sorted(range(len(bm)), key=lambda i: (-bm[i], i))[:top_n]
        cos = linear_kernel(self.tfidf.transform([query]), self.matrix).ravel()
        cos_order = sorted(range(len(cos)), key=lambda i: (-cos[i], i))[:top_n]
        fused: dict[int, float] = {}
        for order in (bm_order, cos_order):
            for r, idx in enumerate(order):
                fused[idx] = fused.get(idx, 0.0) + 1.0 / (RRF_K + r + 1)
        return sorted(fused.items(), key=lambda kv: (-kv[1], kv[0]))

    def retrieve(self, query: str, budget_tokens: int = CONTEXT_BUDGET_TOKENS) -> list[Chunk]:
        out, used = [], 0
        for idx, _ in self.rank(query):
            c = self.chunks[idx]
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

    def search_tool(self, query: str, k: int = 8, budget_tokens: int = 6_000) -> str:
        """`rag_search` tool for Pillar 3 Arm B: top-k chunks within a small budget."""
        chunks = self.retrieve(query, budget_tokens)[:k]
        if not chunks:
            return "no results"
        return "\n".join(c.render() for c in chunks)


RAG_SYSTEM = """You are a code-localization assistant. You are given retrieved excerpts of a repository (each <chunk> shows its file path and line-numbered lines; the "N| " prefix is not part of the file).
Identify the files that must be modified to implement the described change. Never fabricate file paths or line numbers; cite only what appears in the excerpts. If the excerpts give no grounded evidence that the repository contains what the task asks about, set abstain=true.
Respond only with JSON matching the schema."""


RAG_ASK = "List every file that must change (source, tests, docs, config)."


def rag_messages(rag: Any, task: str, budget_tokens: int = CONTEXT_BUDGET_TOKENS,
                 ask: str = RAG_ASK) -> tuple[list[dict[str, Any]], int]:
    """Prompt for any retriever with .retrieve()/.render_context() (BM25 hybrid or embeddings)."""
    chunks = rag.retrieve(task, budget_tokens)
    ctx = rag.render_context(chunks)
    user = f"{ctx}\n\n<task>\n{task}\n</task>\n{ask}"
    return [{"role": "system", "content": RAG_SYSTEM}, {"role": "user", "content": user}], len(chunks)
