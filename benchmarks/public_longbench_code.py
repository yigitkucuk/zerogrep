"""Public benchmark - LongBench v2, "Code Repository Understanding" (multiple choice, objectively graded).

`zai-org/LongBench-v2` (`train` split, 503 questions) filtered strictly to `domain == "Code Repository
Understanding"`: 50 four-way multiple-choice questions, each over one whole repository pasted as a single text
of 30K to ~5M tokens. No Docker, no git clone, no judge model: the answer is A, B, C or D.

Both arms use SubQ Savant 1.4 at `reasoning_effort="low"`, `max_tokens=20000`, the official LongBench v2
zero-shot prompt (its last line replaced by a strict JSON `{choice, rationale}` reply) and the same text budget.

    raw_savant          The repository text and the question, nothing else. A text over the budget is cut in
                        the middle (first half + last half), which is the official LongBench v2 protocol.
    zerogrep_two_model  The same text, then a focus tail: SubQ Snap 1.3 reads an outline of every part of the
                        text, re-judges the best parts on their full text, and the parts it keeps are quoted
                        again right before the question. The text comes with no file boundaries, so the
                        parts are fixed-size, line-aligned segments. A text over the budget keeps the segments
                        Snap ranks highest instead of being cut in the middle.

The repository text is the shared prefix of both prompts, so the second arm reads it from Savant's prefix
cache. Every call is checkpointed; a failed call is not stored and is repeated by the next `--resume` run.

    python -m benchmarks.public_longbench_code --stage snap      # Snap ranking only (separate rate-limit pool)
    python -m benchmarks.public_longbench_code                   # ranking + both Savant arms + result file
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import re
import statistics as st
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    REPO_ROOT,
    Checkpoint,
    bootstrap_ci,
    envelope,
    log,
    require_key,
    write_result,
)

DATASET = "zai-org/LongBench-v2"
REVISION = "2b48e494f2c7a2f0af81aae178e05c7e1dde0fe9"
DATA_SHA256 = "15d61c22d92c96900b3c4948b6aeea218d3214b676a65df48e7b8555604c7fe2"
DATA_PATH = CACHE_DIR / "longbench" / "hf" / "data.json"
DOMAIN = "Code Repository Understanding"
ARMS = ("raw_savant", "zerogrep_two_model")
EFFORT = "low"
MAX_TOKENS = 20_000
DOC_BUDGET_TOKENS = 3_050_000  # text budget of both arms; the 3.2M context cap minus the focus tail and question
SEG_CHARS = 24_000  # a segment closes at the first blank line after this many characters ...
SEG_MAX_CHARS = 32_000  # ... or here at the latest
OUTLINE_CHARS = 2_500
PASS2_OUTLINE = 12  # segments from the outline pass that are re-judged on their full text
PASS2_LEXICAL = 8  # segments BM25 over the question and choices may add
FOCUS_MAX_SEGMENTS = 10
FOCUS_BUDGET_TOKENS = 90_000
KEEP_SCORE, LEAD_SEGMENTS, LEAD_SCORE = 0.20, 4, 0.02  # the cut-off rule of `locate` (zerogrep/tools/locate.py)
_CHARS_PER_TOKEN = 3.3

# The official zero-shot prompt (THUDM/LongBench prompts/0shot.txt), split where the text ends.
PROMPT_HEAD = "Please read the following text and answer the question below.\n\n<text>\n{doc}\n</text>\n\n"
PROMPT_QUESTION = ("What is the correct answer to this question: {q}\nChoices:\n(A) {a}\n(B) {b}\n(C) {c}\n(D) {d}\n\n"
                   'Reply with JSON only: {{"choice": "A" | "B" | "C" | "D", "rationale": "<one or two sentences>"}}.')
FOCUS_NOTE = ("A relevance pass read every part of the text above and ranked the excerpts below as the most likely "
              "to matter for the question. They are verbatim copies of parts of the text, most relevant first, each "
              "with its line range in the text. The ranking can be wrong: the full text above is authoritative.")
SNAP_OUTLINE_ASK = ("Does this part of the repository hold code or text that someone must read to decide which "
                    "answer choice is correct for the question in state.task?")
SNAP_TRUE = "Yes - it holds what the question asks about"
SNAP_FALSE = "No - unrelated or only tangentially related"
ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["choice", "rationale"],
    "properties": {"choice": {"type": "string", "enum": ["A", "B", "C", "D"]}, "rationale": {"type": "string"}}}
_SIGNATURE = re.compile(
    r"^\s*(?:(?:export|public|private|protected|static|async|abstract|final|inline|virtual|extern|pub)\s+)*"
    r"(?:def|class|function|func|fn|struct|enum|interface|trait|impl|type|module|namespace|package|template)\b.{0,140}"
    r"|^#{1,4}\s+\S.{0,120}")


def est_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN) + 1


def load_tasks() -> list[dict[str, Any]]:
    if not DATA_PATH.is_file():
        DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/data.json"
        log(f"downloading {url} (465 MB)")
        tmp = DATA_PATH.with_suffix(".tmp")
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "benchmark-client"}),
                                    timeout=1800) as r, tmp.open("wb") as fh:
            while chunk := r.read(1 << 20):
                fh.write(chunk)
        tmp.replace(DATA_PATH)
    h = hashlib.sha256()
    with DATA_PATH.open("rb") as fh:
        while chunk := fh.read(1 << 22):
            h.update(chunk)
    if h.hexdigest() != DATA_SHA256:
        raise SystemExit(f"{DATA_PATH} does not match the pinned revision (sha256 {h.hexdigest()[:16]}…)")
    rows = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    return sorted((r for r in rows if r["domain"] == DOMAIN), key=lambda r: r["_id"])


@functools.cache
def fingerprint() -> str:
    h = hashlib.sha256(json.dumps([
        PROMPT_HEAD, PROMPT_QUESTION, FOCUS_NOTE, SNAP_OUTLINE_ASK, SNAP_TRUE, SNAP_FALSE, EFFORT, MAX_TOKENS,
        DOC_BUDGET_TOKENS, SEG_CHARS, SEG_MAX_CHARS, OUTLINE_CHARS, PASS2_OUTLINE, PASS2_LEXICAL, FOCUS_MAX_SEGMENTS,
        FOCUS_BUDGET_TOKENS, KEEP_SCORE, LEAD_SEGMENTS, LEAD_SCORE, _SIGNATURE.pattern, REVISION, "longbench-code-v1",
    ]).encode())
    return h.hexdigest()[:10]


# ------------------------------------------------------------------------------------------------ segments
def segment(text: str) -> list[tuple[int, int, str]]:
    """Cut `text` into line-aligned segments: [(first line, last line, text)], 1-based, covering every line."""
    lines = text.split("\n")
    out: list[tuple[int, int, str]] = []
    start, size = 0, 0
    for i, line in enumerate(lines):
        size += len(line) + 1
        if (size >= SEG_CHARS and not line.strip()) or size >= SEG_MAX_CHARS or i == len(lines) - 1:
            out.append((start + 1, i + 1, "\n".join(lines[start:i + 1])))
            start, size = i + 1, 0
    return out


def outline(seg_text: str) -> str:
    lines = seg_text.split("\n")
    sigs = [ln.strip()[:140] for ln in lines if _SIGNATURE.match(ln)]
    head = [ln.strip()[:120] for ln in lines if ln.strip()][:6 if len(sigs) >= 3 else 12]
    return "\n".join([*head, *sigs])[:OUTLINE_CHARS]


def question_text(row: dict[str, Any]) -> str:
    return PROMPT_QUESTION.format(q=row["question"].strip(), a=row["choice_A"].strip(), b=row["choice_B"].strip(),
                                  c=row["choice_C"].strip(), d=row["choice_D"].strip())


def snap_task(row: dict[str, Any]) -> str:
    return ("Multiple-choice question about this repository:\n" + row["question"].strip() + "\n"
            + "\n".join(f"({k}) {row['choice_' + k].strip()}" for k in "ABCD"))


def rank_segments(sweeper: Any, row: dict[str, Any], segs: list[tuple[int, int, str]]) -> dict[str, Any]:
    """Snap pass 1 over every segment's outline, pass 2 over the full text of the leaders. Never raises."""
    from zerogrep.clients.snap import noul
    from zerogrep.index.lexical import LexicalIndex
    from zerogrep.index.skeleton import FileOutline
    from zerogrep.tools.locate import select_files

    t0 = time.perf_counter()
    task = snap_task(row)
    name = {f"segment_{i:04d} (lines {a}-{b})": i for i, (a, b, _) in enumerate(segs)}
    label = {i: n for n, i in name.items()}
    outlines = {n: FileOutline(n, outline(segs[i][2]), segs[i][1] - segs[i][0] + 1, [], "code") for n, i in name.items()}
    rank = sweeper.rank_files(task, outlines, ask=SNAP_OUTLINE_ASK, true=SNAP_TRUE, false=SNAP_FALSE,
                              tag=f"longbench:{row['_id'][-8:]}:outline")
    cand = [name[n] for n, _ in rank.ranked()[:PASS2_OUTLINE]]
    lexical = LexicalIndex.build({label[i]: s[2] for i, s in enumerate(segs)})
    for n, _ in lexical.rank(task, 4 * PASS2_LEXICAL):
        if len(cand) >= PASS2_OUTLINE + PASS2_LEXICAL:
            break
        if name[n] not in cand:
            cand.append(name[n])
    jobs, keys, shard, shard_tok = [], {}, [], 0

    def flush() -> None:
        if not shard:
            return
        state = {"task": task, "files": [{"id": f"f{k}", "path": label[i], "source": segs[i][2][:SEG_MAX_CHARS]}
                                         for k, i in enumerate(shard)]}
        qs = {}
        for k, i in enumerate(shard):
            key = f"q{len(keys)}"
            keys[key] = i
            qs[key] = noul(f"Consider state.files[{k}] (id f{k}, {label[i]}). {SNAP_OUTLINE_ASK}", SNAP_TRUE, SNAP_FALSE)
        jobs.append((state, qs))

    for i in cand:
        t = est_tokens(segs[i][2][:SEG_MAX_CHARS])
        if shard and shard_tok + t > 110_000:
            flush()
            shard, shard_tok = [], 0
        shard.append(i)
        shard_tok += t
    flush()
    raw, usage2 = sweeper._fan_out(jobs, f"longbench:{row['_id'][-8:]}:full")
    full = {label[keys[k]]: v for k, v in raw.items()}
    errors = [*rank.usage.errors, *usage2.errors]
    scores = full or {label[i]: rank.scores.get(label[i], 0.0) for i in cand}  # pass 2 failed: outline scores stand
    order = sorted(scores, key=lambda n: (-scores[n], -rank.scores.get(n, 0.0), n))
    keep = set(select_files(scores, keep=KEEP_SCORE, lead=LEAD_SEGMENTS, lead_score=LEAD_SCORE))
    focus, used = [], 0
    for n in order:
        i = name[n]
        t = est_tokens(segs[i][2])
        if n in keep and len(focus) < FOCUS_MAX_SEGMENTS and (not focus or used + t <= FOCUS_BUDGET_TOKENS):
            focus.append({"segment": i, "first_line": segs[i][0], "last_line": segs[i][1],
                          "score": round(scores[n], 4), "outline_score": round(rank.scores.get(n, 0.0), 4)})
            used += t
    return {
        "segments": len(segs), "focus": focus,
        "outline_ranking": [[name[n], round(s, 4)] for n, s in rank.ranked()],  # every segment, best first
        "snap_input_tokens": rank.usage.input_tokens + usage2.input_tokens,
        "snap_calls": rank.usage.snap_calls + usage2.snap_calls,
        "cost_usd": round(rank.usage.cost_usd + usage2.cost_usd, 6),
        "latency_s": round(time.perf_counter() - t0, 3), "error": "; ".join(errors[:3]) or None}


# ------------------------------------------------------------------------------------------------- prompts
def cut_middle(doc: str, counter: Any, budget: int) -> tuple[str, bool]:
    """The official LongBench v2 rule for a text over the model's limit: keep the first and the last half."""
    import tiktoken

    if counter.count(doc) <= budget:
        return doc, False
    enc = tiktoken.get_encoding("o200k_base")
    ids = enc.encode(doc, disallowed_special=())
    half = int(budget / counter.multiplier) // 2
    return enc.decode(ids[:half]) + enc.decode(ids[-half:]), True


def cut_by_rank(segs: list[tuple[int, int, str]], ranking: list[list[Any]], counter: Any, budget: int) -> tuple[str, bool, int]:
    """A text over the budget keeps its best-ranked segments, in their original order, with a marker where
    lines were left out. Returns (text, cut?, segments kept)."""
    doc = "\n".join(s[2] for s in segs)
    if counter.count(doc) <= budget:
        return doc, False, len(segs)
    keep: set[int] = set()
    used = 0
    for i, _ in ranking:
        t = int(est_tokens(segs[i][2]) * 1.12) + 12  # planning estimate with headroom; the result is re-counted
        if used + t > budget:
            continue
        keep.add(i)
        used += t
    while True:
        parts, gap = [], 0
        for i, (_, _, text) in enumerate(segs):
            if i in keep:
                if gap:
                    parts.append(f"[… {gap} lines not shown …]")
                    gap = 0
                parts.append(text)
            else:
                gap += segs[i][1] - segs[i][0] + 1
        if gap:
            parts.append(f"[… {gap} lines not shown …]")
        out = "\n".join(parts)
        if counter.count(out) <= budget or not keep:
            return out, True, len(keep)
        rank_of = {i: r for r, (i, _) in enumerate(ranking)}
        keep.discard(max(keep, key=lambda i: rank_of.get(i, 1 << 30)))  # still over: drop the worst-ranked kept


def focus_tail(segs: list[tuple[int, int, str]], focus: list[dict[str, Any]]) -> str:
    parts = [f"<focus>\n{FOCUS_NOTE}\n"]
    for rank, f in enumerate(focus, 1):
        a, b, text = segs[f["segment"]]
        parts.append(f'<excerpt rank="{rank}" lines="{a}-{b}" score="{f["score"]:.2f}">\n{text}\n</excerpt>\n')
    parts.append("</focus>\n\n")
    return "".join(parts)


# -------------------------------------------------------------------------------------------------- scoring
def mcnemar_exact(only_a: int, only_b: int) -> float | None:
    """Two-sided exact McNemar p-value on the discordant pairs."""
    n = only_a + only_b
    if n == 0:
        return None
    tail = sum(math.comb(n, k) for k in range(0, min(only_a, only_b) + 1)) / 2 ** n
    return round(min(1.0, 2 * tail), 4)


def summarize(runs: list[dict[str, Any]], n_tasks: int) -> dict[str, Any]:
    def acc(rs: list[dict[str, Any]]) -> dict[str, Any]:
        return {"n": len(rs), "correct": sum(1 for r in rs if r["correct"]),
                "accuracy": round(sum(1 for r in rs if r["correct"]) / len(rs), 4) if rs else None}

    out: dict[str, Any] = {}
    for arm in ARMS:
        rs = [r for r in runs if r["arm"] == arm]
        if not rs:
            continue
        row = acc(rs)
        row["ci95"] = bootstrap_ci([1.0 if r["correct"] else 0.0 for r in rs])
        row["complete"] = len(rs) == n_tasks
        row["by_difficulty"] = {d: acc([r for r in rs if r["difficulty"] == d]) for d in ("easy", "hard")}
        row["by_length"] = {ln: acc([r for r in rs if r["length"] == ln]) for ln in ("short", "medium", "long")}
        row["cut_texts"] = sum(1 for r in rs if r.get("doc_cut"))
        row["mean_prompt_tokens"] = int(st.mean(r["usage"]["prompt_tokens"] for r in rs))
        row["cached_token_share"] = round(sum(r["usage"]["cached_tokens"] for r in rs)
                                          / max(1, sum(r["usage"]["prompt_tokens"] for r in rs)), 4)
        row["median_latency_s"] = round(st.median(r["latency_s"] for r in rs), 2)
        row["mean_cost_usd"] = round(st.mean(r["cost_usd"] for r in rs), 5)
        row["total_cost_usd"] = round(sum(r["cost_usd"] for r in rs), 4)
        if arm == "zerogrep_two_model":
            row["mean_focus_segments"] = round(st.mean(len(r.get("focus") or []) for r in rs), 2)
            row["mean_snap_cost_usd"] = round(st.mean(r.get("snap_cost_usd", 0.0) for r in rs), 5)
            row["mean_snap_latency_s"] = round(st.mean(r.get("snap_latency_s", 0.0) for r in rs), 2)
        out[arm] = row
    by = {arm: {r["_id"]: r["correct"] for r in runs if r["arm"] == arm} for arm in ARMS}
    both = sorted(set(by[ARMS[0]]) & set(by[ARMS[1]]))
    if both:
        only_raw = sum(1 for i in both if by[ARMS[0]][i] and not by[ARMS[1]][i])
        only_two = sum(1 for i in both if by[ARMS[1]][i] and not by[ARMS[0]][i])
        out["paired"] = {"n": len(both), "both_correct": sum(1 for i in both if by[ARMS[0]][i] and by[ARMS[1]][i]),
                         "only_raw_savant": only_raw, "only_zerogrep_two_model": only_two,
                         "neither": sum(1 for i in both if not by[ARMS[0]][i] and not by[ARMS[1]][i]),
                         "mcnemar_exact_p": mcnemar_exact(only_raw, only_two)}
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", choices=("snap", "all", "report"), default="all",
                    help="snap: Snap ranking only; report: rebuild the result file from the checkpoint")
    ap.add_argument("--arms", default=",".join(ARMS))
    ap.add_argument("--workers", type=int, default=2, help="questions in flight")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)
    want_arms = [a for a in args.arms.split(",") if a in ARMS]
    rows = load_tasks()
    if args.limit:  # the smallest texts first: a cheap smoke test
        rows = sorted(rows, key=lambda r: len(r["context"]))[:args.limit]
    ck = Checkpoint("longbench_code", resume=args.resume)
    fp = fingerprint()
    ledger_path = CACHE_DIR / "ledgers" / "public_longbench_code.jsonl"

    def key(kind: str, rid: str) -> str:
        return f"{fp}|{rid}|{kind}"

    from zerogrep.config import SAVANT_MODEL, SNAP_MODEL, Settings
    from zerogrep.telemetry.ledger import Ledger
    from zerogrep.tokens import TokenCounter

    counter = TokenCounter()
    settings = Settings.from_env(REPO_ROOT)
    ledger = Ledger(ledger_path)
    lock = threading.Lock()
    done = [0]

    if args.stage != "report":
        require_key()
        from zerogrep.clients.snap import SnapClient
        from zerogrep.tools.sweep import SnapSweeper

        sweeper = SnapSweeper(SnapClient(settings, ledger=ledger, timeout_s=180), max_workers=16)
        savant = None
        if args.stage == "all":
            from zerogrep.clients.savant import SavantClient

            savant = SavantClient(settings, ledger=ledger)

        def ask(row: dict[str, Any], arm: str, prompt: str, extra: dict[str, Any]) -> None:
            """One Savant call; stored only when it returned a valid choice."""
            t0 = time.perf_counter()
            try:
                res = savant.complete([{"role": "user", "content": prompt}], schema=("longbench_answer", ANSWER_SCHEMA),
                                      reasoning_effort=EFFORT, max_tokens=MAX_TOKENS,
                                      est_input_tokens=counter.count(prompt) + 64, tag=f"longbench:{row['_id'][-8:]}:{arm}")
                choice = str((res.parsed or {}).get("choice", "")).strip().upper()
                if choice not in ("A", "B", "C", "D"):
                    raise ValueError(f"no valid choice in {res.content[:120]!r}")
            except Exception as e:
                log(f"  {row['_id']} {arm}: {type(e).__name__}: {str(e)[:200]} (not stored; rerun with --resume)")
                return
            u = res.usage
            ck.put(key(arm, row["_id"]), {
                "_id": row["_id"], "arm": arm, "difficulty": row["difficulty"], "length": row["length"],
                "answer": row["answer"], "choice": choice, "correct": choice == row["answer"],
                "rationale": str((res.parsed or {}).get("rationale", ""))[:600],
                "usage": {"prompt_tokens": u.prompt_tokens, "cached_tokens": u.cached_tokens,
                          "completion_tokens": u.completion_tokens, "reasoning_tokens": u.reasoning_tokens},
                "latency_s": round(res.latency_s, 3), "wall_s": round(time.perf_counter() - t0, 3),
                "cost_usd": round(res.cost_usd, 6), "attempts": res.attempts, "model": res.model, **extra})

        def run(row: dict[str, Any]) -> None:
            rid = row["_id"]
            need_focus = "zerogrep_two_model" in want_arms or args.stage == "snap"
            todo = [a for a in want_arms if ck.get(key(a, rid)) is None] if args.stage == "all" else []
            segs: list[tuple[int, int, str]] | None = None
            if need_focus and ck.get(key("focus", rid)) is None:
                segs = segment(row["context"])
                rec = rank_segments(sweeper, row, segs)
                if rec["error"] and not rec["focus"]:
                    log(f"  {rid} snap ranking failed: {rec['error'][:200]} (not stored)")
                else:
                    ck.put(key("focus", rid), rec)
            if "raw_savant" in todo:
                doc, cut = cut_middle(row["context"], counter, DOC_BUDGET_TOKENS)
                ask(row, "raw_savant", PROMPT_HEAD.format(doc=doc) + question_text(row), {"doc_cut": cut})
            focus_rec = ck.get(key("focus", rid))
            if "zerogrep_two_model" in todo and focus_rec is not None:
                segs = segs or segment(row["context"])
                doc, cut, kept = cut_by_rank(segs, focus_rec["outline_ranking"], counter, DOC_BUDGET_TOKENS)
                prompt = PROMPT_HEAD.format(doc=doc) + focus_tail(segs, focus_rec["focus"]) + question_text(row)
                ask(row, "zerogrep_two_model", prompt, {
                    "doc_cut": cut, "segments": len(segs), "segments_kept": kept, "focus": focus_rec["focus"],
                    "snap_cost_usd": focus_rec["cost_usd"], "snap_latency_s": focus_rec["latency_s"],
                    "snap_input_tokens": focus_rec["snap_input_tokens"]})
            with lock:
                done[0] += 1
                nd = done[0]
            got = {a: ck.get(key(a, rid)) for a in ARMS}
            f = ck.get(key("focus", rid))
            log(f"[{nd}/{len(rows)}] {rid} {row['difficulty']}/{row['length']} ~{est_tokens(row['context']) / 1e6:.2f}M tok"
                + (f" | focus {len(f['focus'])}/{f['segments']} segs ${f['cost_usd']:.4f}" if f else "")
                + "".join(f" | {a}: {r['choice']}{'✓' if r['correct'] else '✗'} {r['latency_s']:.0f}s "
                          f"cached {r['usage']['cached_tokens'] / max(1, r['usage']['prompt_tokens']):.0%}"
                          for a, r in got.items() if r))

        log(f"LongBench v2 {DOMAIN}: {len(rows)} questions, stage={args.stage}, arms={want_arms}, "
            f"workers={args.workers}, fp={fp}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            list(ex.map(run, rows))

    runs = [r for row in rows for a in ARMS if (r := ck.get(key(a, row["_id"]))) is not None]
    focus_done = sum(1 for row in rows if ck.get(key("focus", row["_id"])) is not None)
    summary = summarize(runs, len(rows)) if runs else {}
    complete = all(summary.get(a, {}).get("complete") for a in ARMS)
    tok = [est_tokens(r["context"]) for r in rows]
    cfg = {
        "dataset": DATASET, "revision": REVISION, "data_sha256": DATA_SHA256, "split": "train", "domain": DOMAIN,
        "questions": len(rows), "difficulty": {d: sum(1 for r in rows if r["difficulty"] == d) for d in ("easy", "hard")},
        "length": {ln: sum(1 for r in rows if r["length"] == ln) for ln in ("short", "medium", "long")},
        "text_tokens_est": {"min": min(tok), "median": int(st.median(tok)), "max": max(tok), "total": sum(tok)},
        "savant_model": SAVANT_MODEL, "snap_model": SNAP_MODEL, "reasoning_effort": EFFORT, "max_tokens": MAX_TOKENS,
        "doc_budget_tokens": DOC_BUDGET_TOKENS, "prompt": "official LongBench v2 0-shot template; the reply line is "
        "replaced by a strict JSON {choice, rationale} schema", "over_budget_rule": {
            "raw_savant": "first half + last half (official LongBench v2 truncation)",
            "zerogrep_two_model": "the segments Snap's outline pass ranks highest, in their original order"},
        "segment_chars": [SEG_CHARS, SEG_MAX_CHARS], "focus_max_segments": FOCUS_MAX_SEGMENTS,
        "focus_budget_tokens": FOCUS_BUDGET_TOKENS, "fingerprint": fp, "snap_rankings_done": focus_done,
    }
    status = "measured" if complete else "partial"
    data = envelope("public_longbench_code", status, "code_repository_understanding",
                    {"dataset": DATASET, "revision": REVISION, "questions": len(rows)}, cfg)
    data.update({"summary": summary, "runs": sorted(runs, key=lambda r: (r["_id"], r["arm"])),
                 "ledger": str(ledger_path.relative_to(REPO_ROOT))})
    if args.limit:
        out_p = CACHE_DIR / "scratch" / f"public_longbench_code_limit{args.limit}.json"
        out_p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        log(f"wrote {out_p} ({status})")
    elif runs:
        log(f"wrote {write_result('public_longbench_code.json', data)} ({status})")
    else:
        log(f"no Savant answers yet ({focus_done}/{len(rows)} Snap rankings checkpointed); result file not written")
    for arm in ARMS:
        if arm in summary:
            s = summary[arm]
            log(f"  {arm:19s}: {s['correct']}/{s['n']} = {s['accuracy']:.4f} CI95 {s['ci95']} | "
                f"hard {s['by_difficulty']['hard']['accuracy']} long {s['by_length']['long']['accuracy']} | "
                f"cached {s['cached_token_share']:.0%} med {s['median_latency_s']}s ${s['mean_cost_usd']:.4f}/q")
    if "paired" in summary:
        log(f"  paired: {summary['paired']}")


def _self_check() -> None:
    """`segment` covers every line exactly once."""
    text = "\n".join(f"line {i}" if i % 7 else "" for i in range(20_000))
    segs = segment(text)
    assert "\n".join(s[2] for s in segs) == text and segs[0][0] == 1 and segs[-1][1] == 20_000
    assert all(a[1] + 1 == b[0] for a, b in zip(segs, segs[1:], strict=False))


if __name__ == "__main__":
    _self_check()
    main()

