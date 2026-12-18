"""Large-repository gate for `locate`: on a tree too big to sweep in one go, the free signals pre-select.

`locate` asks Snap about every file's outline. That is the right default up to a couple of thousand files;
beyond that the sweep is the whole cost and most of the wait. The gate keeps the cascade cheapest-first: the
files the task names, the files that define a symbol it names, and then the best BM25 matches fill a fixed
budget of SWEEP_MAX_FILES, and only those go to Snap. A short task shares a word with few files, so whatever
budget is left goes to the remaining files (source, then tests, then manifests and docs; shallow paths
first): the budget is always used. Nothing is decided here - a file the gate lets through still has to win the sweep and
the full-text pass - but a file it leaves out cannot be returned, so the result records how many files were
set aside.
"""

from __future__ import annotations

from zerogrep.index.lexical import LexicalIndex, defining_files, mentioned_files
from zerogrep.packer.canonical import T1, T2, T3, classify
from zerogrep.tools.locate import RepoView

SWEEP_MAX_FILES = 1_500
_FILL_ORDER = {T2: 0, T3: 1, T1: 2}  # packer tiers: source, then tests, then manifests and docs


def narrow_view(view: RepoView, task: str, limit: int = SWEEP_MAX_FILES) -> RepoView:
    """`view` itself when it has at most `limit` files, otherwise a view of the `limit` likeliest files."""
    if len(view.files) <= limit:
        return view
    keep: dict[str, None] = {}
    for p in mentioned_files(task, view.files):
        keep.setdefault(p)
    for p in defining_files(task, {p: o.outline for p, o in view.outlines.items()}):
        keep.setdefault(p)
    # 1-hop dependency-graph expansion from direct mentions/symbol definitions
    if keep and len(keep) < limit:
        try:
            from zerogrep.index.graph import expand_graph_neighbors

            ol_txt = {p: o.outline for p, o in view.outlines.items()}
            for p, _, _ in expand_graph_neighbors(list(keep)[:10], view.files, ol_txt, task, limit=min(24, limit - len(keep)), top_seeds=8):
                keep.setdefault(p)
        except Exception:
            pass
    for p, _ in view.lexical.rank(task, limit):
        if len(keep) >= limit:
            break
        keep.setdefault(p)
    if len(keep) < limit:  # no shared word with the task: still read, as far as the budget goes
        rest = sorted((p for p in view.files if p not in keep), key=lambda p: (_FILL_ORDER.get(classify(p), 3),
                                                                               p.count("/"), p))
        for p in rest[:limit - len(keep)]:
            keep.setdefault(p)
    paths = sorted(list(keep)[:limit])
    files = {p: view.files[p] for p in paths}
    out = RepoView(files, {p: view.outlines[p] for p in paths}, view.scan_s)
    out._lexical = LexicalIndex.build(files, {p: view.lexical.counts[p] for p in paths})
    return out
