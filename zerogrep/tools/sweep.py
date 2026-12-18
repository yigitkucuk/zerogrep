"""Snap sweeps: one calibrated yes/no question for EVERY file or EVERY function of a repository.

SubQ Snap 1.3 answers up to 256 questions about one large `state` per call, so a whole repository can
be judged exhaustively in a few parallel calls and a few seconds:

  * `rank_files`       state = the repository skeleton (every file's outline); one question per file:
                       "must this file change for the task?"  -> a ranking of the whole repo.
  * `sweep_functions`  state = full numbered source of a shard of files; one question per function:
                       "does the rule flag this function?"    -> every function gets a verdict.
  * `rejudge`          a second, focused look at the flagged functions (state = that function only),
                       averaged with the first verdict to cut false positives.

Nothing is sampled or retrieved: a unit that was never asked about cannot be silently missed.
"""

from __future__ import annotations

import itertools
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from zerogrep.clients.savant import SubQHTTPError
from zerogrep.clients.snap import SnapClient, noul
from zerogrep.config import SNAP_MAX_QUESTIONS
from zerogrep.index.skeleton import FileOutline, FunctionUnit, numbered
from zerogrep.packer.secrets import to_lines

FILE_SHARD_TOKENS = 150_000  # per-call state budget for outlines (Snap's window is 384K)
FUNC_SHARD_TOKENS = 40_000  # per-call state budget for full source
FUNC_BATCH_TOKENS = 4_000  # focused sweep: functions per call are packed up to this size ...
FUNC_BATCH_UNITS = 12  # ... and this count, so Snap reads each one closely
QUESTIONS_PER_CALL = min(240, SNAP_MAX_QUESTIONS)
MAX_WORKERS = 16
_CHARS_PER_TOKEN = 3.3  # conservative planning estimate (no tokenizer pass over the whole repo)
# Set on the Pillar 5 dev rules only (benchmarks/pillar5_sweep.py).
SWEEP_THRESHOLD = 0.5  # Snap-only mode: a function is reported when its score reaches this
SWEEP_NEAR_FLOOR = 0.2  # Snap-only mode: functions scored from here up to the threshold are listed as near misses
NEAR_MAX_LISTED = 40  # near misses written out in full; the rest are counted
SWEEP_REJUDGE_FLOOR = 0.2  # functions the first pass scores this high get the second, focused look
CONFIRM_FLOOR = 0.3  # functions Snap scores this high go to the Savant confirmation read
CONFIRM_BATCH_UNITS = 20  # functions per confirmation call: verdicts were steadier side by side than one by one
CONFIRM_BATCH_TOKENS = 12_000  # size budget of one confirmation call
CONFIRM_WORKERS = 8  # parallel confirmation calls (SubQ allows 10 Savant requests in flight per account)
# On the dev rules a 120 s deadline cut whole batches off twice in a row (ARG001, PLR0913), and their
# candidates fell back to the Snap verdict; with no deadline the same calls finished in 1-3 minutes.
CONFIRM_DEADLINE_S = 300.0  # a confirmation call that has not started answering by then is cut off ...
CONFIRM_ATTEMPTS = 2  # ... and re-rolled once; after that its candidates keep their Snap verdict

CONFIRM_SYSTEM = """You are ZeroGrep Confirm, the second stage of an exhaustive code audit.

A fast first stage asked one yes/no question about EVERY function of a repository and flagged the candidates below. You are given the rule and each candidate function in full (decorators, signature, body; every line is prefixed by its real 1-based line number and "| ", which is not part of the code).

For EACH candidate decide whether the function's own code violates the rule exactly as the rule text documents it:
- apply every exemption and default the rule text states (count parameters, statements or branches exactly when the rule sets a limit);
- judge only that function's own signature and body - code inside a nested function or class belongs to the nested one;
- `kind` tells you whether it is a module-level function, a method or a nested function; use it when the rule applies to only one of these.
Return one verdict per candidate id, in the given order, with a short `evidence` (the decisive fact, e.g. the parameter that is unused or the count) and `violates`. Respond only with JSON that matches the schema."""
CONFIRM_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["verdicts"],
    "properties": {"verdicts": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "evidence", "violates"],
        "properties": {"id": {"type": "string"}, "evidence": {"type": "string"},
                       "violates": {"type": "boolean"}}}}}}
COMPILE_DEADLINE_S = 25.0  # the rule compiler is one small Savant call; cut off and re-rolled if it overthinks
COMPILE_ATTEMPTS = 3
MAX_CONDITIONS = 4
COMPILE_SYSTEM = """You turn a code rule into a checklist that a fast yes/no model will apply to ONE function at a time.

The checker is shown a single function - its decorators, signature and body with line numbers, its file path, and its kind (module-level function, method of class X, or function nested inside another) - and answers each question with a probability. It reads closely but it knows nothing you do not tell it, and it cannot see the rest of the file.

Write 1 to 4 `conditions`. The rule must flag a function exactly when ALL conditions are true. Each condition:
- `ask`: one self-contained yes/no question about that function. Say concretely what to look for: name the constructs, state any limit as a number, say what is and is not counted.
- `yes` / `no`: what each answer means, in a few words. Put the exemptions the rule text states into `no`.
Add a separate scope condition (for example "is it a method of a class?") only when the rule text restricts which definitions it applies to. Never add a requirement the rule text does not state, and never drop one it does."""
COMPILE_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["conditions"],
    "properties": {"conditions": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["ask", "yes", "no"],
        "properties": {"ask": {"type": "string"}, "yes": {"type": "string"}, "no": {"type": "string"}}}}}}


LOCATE_ASK = "Must this file be modified to implement the change request in state.task?"
LOCATE_TRUE = "Yes - this file must be edited as part of the change"
LOCATE_FALSE = "No - unrelated or only tangentially related"
READ_ASK = "Does someone have to read or change this file to carry out the task in state.task?"
READ_TRUE = "Yes - it holds code, tests, docs or config the task directly depends on"
READ_FALSE = "No - unrelated or only tangentially related"


def _est_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN) + 1


@dataclass
class SweepUsage:
    snap_calls: int = 0
    questions: int = 0
    input_tokens: int = 0
    cost_usd: float = 0.0
    latency_s: float = 0.0  # wall-clock of the parallel fan-out
    errors: list[str] = field(default_factory=list)

    def add(self, other: SweepUsage) -> None:
        self.snap_calls += other.snap_calls
        self.questions += other.questions
        self.input_tokens += other.input_tokens
        self.cost_usd += other.cost_usd
        self.latency_s += other.latency_s
        self.errors += other.errors

    def to_dict(self) -> dict[str, Any]:
        return {"snap_calls": self.snap_calls, "questions": self.questions, "input_tokens": self.input_tokens,
                "cost_usd": round(self.cost_usd, 6), "latency_s": round(self.latency_s, 3), "errors": self.errors[:5]}


@dataclass
class FileRank:
    scores: dict[str, float]
    usage: SweepUsage

    def ranked(self) -> list[tuple[str, float]]:
        return sorted(self.scores.items(), key=lambda kv: (-kv[1], kv[0]))


@dataclass
class FunctionVerdict:
    unit: FunctionUnit
    score: float  # final probability the predicate holds
    first_pass: float
    second_pass: float | None = None
    confirmed: bool | None = None  # verdict of the Savant confirmation read (None = not read)
    evidence: str = ""
    conditions: list[float] = field(default_factory=list)  # one score per compiled condition


@dataclass
class FunctionSweep:
    verdicts: list[FunctionVerdict]
    units_scanned: int
    files_scanned: int
    usage: SweepUsage

    def flagged(self, threshold: float) -> list[FunctionVerdict]:
        return sorted((v for v in self.verdicts if v.score >= threshold),
                      key=lambda v: (-v.score, v.unit.file, v.unit.start))


def _chunks(seq: list[Any], n: int) -> list[list[Any]]:
    return [seq[i:i + n] for i in range(0, len(seq), n)]


class SnapSweeper:
    def __init__(self, snap: SnapClient, *, max_workers: int = MAX_WORKERS,
                 file_shard_tokens: int = FILE_SHARD_TOKENS, func_shard_tokens: int = FUNC_SHARD_TOKENS,
                 questions_per_call: int = QUESTIONS_PER_CALL) -> None:
        self.snap = snap
        self.max_workers = max_workers
        self.file_shard_tokens = file_shard_tokens
        self.func_shard_tokens = func_shard_tokens
        self.questions_per_call = questions_per_call

    # ---------------------------------------------------------------- plumbing
    def _fan_out(self, jobs: list[tuple[Any, dict[str, dict[str, Any]]]], tag: str,
                 split: Any = None) -> tuple[dict[str, float], SweepUsage]:
        """Run (state, questions) jobs in parallel. A job Snap rejects as too large is split and retried."""
        usage = SweepUsage()
        scores: dict[str, float] = {}

        def run(job: tuple[Any, dict[str, dict[str, Any]]]) -> tuple[dict[str, float], SweepUsage]:
            state, questions = job
            u = SweepUsage()
            out: dict[str, float] = {}
            try:
                resp = self.snap.decide(state, questions, tag=tag)
            except SubQHTTPError as e:
                halves = split(job) if (split and e.status in (400, 413, 422)) else None
                if not halves:
                    u.errors.append(f"HTTP {e.status}: {e.body[:160]}")
                    return out, u
                for half in halves:
                    o2, u2 = run(half)
                    out.update(o2)
                    u.add(u2)
                return out, u
            except Exception as e:  # a failed shard must not sink the sweep; it is reported
                u.errors.append(f"{type(e).__name__}: {e}"[:200])
                return out, u
            u.snap_calls, u.questions = resp.calls, len(questions)
            u.input_tokens, u.cost_usd = resp.input_tokens, resp.cost_usd
            for key in questions:
                p = resp.noul(key)
                if p is not None:
                    out[key] = p
            return out, u

        t0 = time.perf_counter()
        if jobs:
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(jobs))) as ex:
                for out, u in ex.map(run, jobs):
                    scores.update(out)
                    usage.add(u)
        usage.latency_s = time.perf_counter() - t0
        return scores, usage

    # ---------------------------------------------------------------- file ranking
    def rank_files(self, task: str, outlines: dict[str, FileOutline], *, ask: str = LOCATE_ASK,
                   true: str = LOCATE_TRUE, false: str = LOCATE_FALSE, tag: str = "sweep:files") -> FileRank:
        """Score every file in `outlines` for the task. One Snap question per file, sharded by state size."""
        paths = sorted(outlines)
        shards: list[list[str]] = []
        cur: list[str] = []
        cur_tok = 0
        for p in paths:
            t = _est_tokens(outlines[p].outline) + _est_tokens(p) + 12
            if cur and (cur_tok + t > self.file_shard_tokens or len(cur) >= self.questions_per_call):
                shards.append(cur)
                cur, cur_tok = [], 0
            cur.append(p)
            cur_tok += t
        if cur:
            shards.append(cur)

        keys: dict[str, str] = {}  # Snap limits question keys to 100 plain characters: use short ids
        keys_lock = threading.Lock()
        seq = itertools.count()

        def build(shard: list[str]) -> tuple[Any, dict[str, dict[str, Any]]]:
            state = {"task": task, "files": [{"id": f"f{i}", "path": p, "outline": outlines[p].outline}
                                             for i, p in enumerate(shard)]}
            qs = {}
            with keys_lock:
                for i, p in enumerate(shard):
                    key = f"q{next(seq)}"
                    keys[key] = p
                    qs[key] = noul(f"Consider state.files[{i}] (id f{i}, path {p}). {ask}", true, false)
            return state, qs

        def split(job: tuple[Any, dict[str, dict[str, Any]]]) -> list[Any] | None:
            shard = [f["path"] for f in job[0]["files"]]
            if len(shard) < 2:
                return None
            mid = len(shard) // 2
            return [build(shard[:mid]), build(shard[mid:])]

        raw, usage = self._fan_out([build(s) for s in shards], tag, split)
        return FileRank({keys[k]: v for k, v in raw.items()}, usage)

    # ---------------------------------------------------------------- function sweep
    @staticmethod
    def _function_question(u: FunctionUnit, predicate_ref: str) -> dict[str, Any]:
        return noul(
            f"Consider the function `{u.qualname}` defined at lines {u.start}-{u.end} of {u.file}. "
            f"Does {predicate_ref} apply to this function - does this function's own code contain what it "
            "describes? Judge only this function's own signature and body; functions or classes nested inside "
            "it are judged separately.",
            "Yes - this function's own code is a clear instance",
            "No - it is not an instance, or an exemption stated in the description applies")

    def sweep_functions(self, predicate: str, files: dict[str, str], outlines: dict[str, FileOutline], *,
                        tag: str = "sweep:functions") -> FunctionSweep:
        """Ask the predicate of every function in `outlines`. State = full numbered source of each shard."""
        targets = [p for p in sorted(outlines) if outlines[p].functions and p in files]
        shards: list[list[str]] = []
        cur: list[str] = []
        cur_tok = 0
        for p in targets:
            t = _est_tokens(files[p]) + 4 * len(to_lines(files[p]))  # + line-number prefixes
            if cur and cur_tok + t > self.func_shard_tokens:
                shards.append(cur)
                cur, cur_tok = [], 0
            cur.append(p)
            cur_tok += t
        if cur:
            shards.append(cur)

        index: dict[str, FunctionUnit] = {}
        index_lock = threading.Lock()
        seq = itertools.count()
        total_units = sum(len(outlines[p].functions) for p in targets)

        def build(shard: list[str]) -> list[tuple[Any, dict[str, dict[str, Any]]]]:
            state = {"rule": predicate, "files": [{"path": p, "source": numbered(files[p])} for p in shard]}
            units = [u for p in shard for u in outlines[p].functions]
            jobs = []
            for batch in _chunks(units, self.questions_per_call):
                qs = {}
                with index_lock:
                    for u in batch:
                        key = f"q{next(seq)}"
                        index[key] = u
                        qs[key] = self._function_question(u, "the rule in state.rule")
                jobs.append((state, qs))
            return jobs

        def split(job: tuple[Any, dict[str, dict[str, Any]]]) -> list[Any] | None:
            shard = [f["path"] for f in job[0]["files"]]
            if len(shard) < 2:
                return None
            mid = len(shard) // 2
            with index_lock:
                keep = {id(index[k]) for k in job[1]}
            out = []
            for part in (shard[:mid], shard[mid:]):
                for state, qs in build(part):
                    with index_lock:
                        qs = {k: v for k, v in qs.items() if id(index[k]) in keep}
                    if qs:
                        out.append((state, qs))
            return out

        jobs = [j for s in shards for j in build(s)]
        raw, usage = self._fan_out(jobs, tag, split)
        verdicts = [FunctionVerdict(index[k], p, p) for k, p in raw.items() if k in index]
        return FunctionSweep(verdicts, units_scanned=total_units, files_scanned=len(targets), usage=usage)

    @staticmethod
    def _unit_view(u: FunctionUnit, lines: list[str]) -> dict[str, Any]:
        lo = u.first if 0 < u.first <= u.start else u.start
        where = {"method": f"method of class {u.qualname.rsplit('.', 1)[0]}",
                 "nested": f"function nested inside {u.qualname.rsplit('.', 1)[0]}"}.get(u.kind, "module-level function")
        return {"file": u.file, "name": u.qualname, "kind": where, "lines": f"{u.start}-{u.end}",
                "source": "\n".join(f"{i}| {lines[i - 1]}" for i in range(lo, min(len(lines), u.end) + 1))}

    def sweep_focused(self, predicate: str, files: dict[str, str], outlines: dict[str, FileOutline], *,
                      conditions: list[dict[str, str]] | None = None,
                      batch_tokens: int = FUNC_BATCH_TOKENS, batch_units: int = FUNC_BATCH_UNITS,
                      tag: str = "sweep:functions") -> FunctionSweep:
        """Ask the predicate of every function, each shown on its own (decorators + body, real line numbers).

        Functions are packed a handful per call, so every one is read closely instead of being one of
        hundreds in a 40K-token file dump; the calls run in parallel. With compiled `conditions`
        (see `compile_rule`) every condition is a separate question about every function, and a
        function's score is the lowest of them: the rule flags it only when all hold."""
        conditions = (conditions or [])[:MAX_CONDITIONS]
        targets = [p for p in sorted(outlines) if outlines[p].functions and p in files]
        index: dict[str, FunctionUnit] = {}
        qmap: dict[str, tuple[str, int]] = {}  # question id -> (unit key, -1 = whole rule | condition index)
        qmap_lock = threading.Lock()
        seq = itertools.count()
        jobs: list[tuple[Any, dict[str, dict[str, Any]]]] = []
        cur: list[tuple[str, dict[str, Any]]] = []
        cur_tok = 0

        def make_job(items: list[tuple[str, dict[str, Any]]]) -> tuple[Any, dict[str, dict[str, Any]]]:
            state = {"rule": predicate, "functions": [{"id": f"u{i}", **view} for i, (_, view) in enumerate(items)]}
            qs: dict[str, dict[str, Any]] = {}
            with qmap_lock:
                for i, (key, view) in enumerate(items):
                    who = f"Consider state.functions[{i}] (id u{i}): `{view['name']}`, a {view['kind']} in {view['file']}. "
                    qid = f"q{next(seq)}"
                    qmap[qid] = (key, -1)
                    qs[qid] = noul(
                        who + "Does the rule in state.rule flag this function - does its own signature or body "
                        "contain what the rule describes? Functions nested inside it are judged separately.",
                        "Yes - this function's own code is a clear instance of what the rule flags",
                        "No - it is not an instance, or an exemption stated in the rule applies")
                    for j, c in enumerate(conditions):
                        qid = f"q{next(seq)}"
                        qmap[qid] = (key, j)
                        qs[qid] = noul(who + str(c.get("ask", "")) + " Judge only this function's own signature and "
                                       "body; functions nested inside it are judged separately.",
                                       str(c.get("yes", "Yes")), str(c.get("no", "No")))
            return state, qs

        def flush() -> None:
            nonlocal cur, cur_tok
            if cur:
                jobs.append(make_job(cur))
            cur, cur_tok = [], 0

        def split(job: tuple[Any, dict[str, dict[str, Any]]]) -> list[Any] | None:
            funcs = job[0].get("functions") or []
            if len(funcs) < 2:
                return None
            items = [(f"{f['file']}::{f['name']}@{f['lines'].split('-')[0]}",
                      {k: v for k, v in f.items() if k != "id"}) for f in funcs]
            mid = len(items) // 2
            return [make_job(items[:mid]), make_job(items[mid:])]

        rule_low = (predicate or "").lower()
        wants_types = any(k in rule_low for k in ("class", "struct", "interface", "enum", "type "))
        for p in targets:
            lines = to_lines(files[p])
            for u in outlines[p].functions:
                if u.kind == "type" and not wants_types:
                    continue
                view = self._unit_view(u, lines)
                key = f"{u.file}::{u.qualname}@{u.start}"
                index[key] = u
                t = _est_tokens(view["source"]) + 40
                if cur and (cur_tok + t > batch_tokens or len(cur) >= batch_units):
                    flush()
                cur.append((key, view))
                cur_tok += t
        flush()
        raw, usage = self._fan_out(jobs, tag, split)
        whole: dict[str, float] = {}
        conds: dict[str, dict[int, float]] = {}
        for qid, p in raw.items():
            key, j = qmap[qid]
            if j < 0:
                whole[key] = p
            else:
                conds.setdefault(key, {})[j] = p
        verdicts = []
        for key, u in index.items():
            if key not in whole and key not in conds:
                continue  # its call failed; reported through usage.errors
            cs = [conds.get(key, {}).get(j) for j in range(len(conditions))]
            first = whole.get(key, 0.0)
            if conditions and all(c is not None for c in cs):
                v = FunctionVerdict(u, min(cs), first, conditions=[float(c) for c in cs])  # type: ignore[arg-type]
            else:
                v = FunctionVerdict(u, first, first)
            verdicts.append(v)
        return FunctionSweep(verdicts, units_scanned=len(index), files_scanned=len(targets), usage=usage)

    def rejudge(self, predicate: str, sweep: FunctionSweep, files: dict[str, str], *,
                floor: float = SWEEP_REJUDGE_FLOOR,
                context_lines: int = 3, tag: str = "sweep:rejudge") -> FunctionSweep:
        """Second look at every function scored >= `floor`: the state is that function alone (plus a few
        lines of context), so Snap reads it closely. The final score is the mean of both verdicts."""
        cands = [v for v in sweep.verdicts if v.first_pass >= floor]
        jobs = []
        by_key: dict[str, FunctionVerdict] = {}
        for v in cands:
            u = v.unit
            lines = to_lines(files.get(u.file, ""))
            lo, hi = max(1, u.start - context_lines), min(len(lines), u.end)
            body = "\n".join(f"{i}| {lines[i - 1]}" for i in range(lo, hi + 1))
            key = f"q{len(by_key)}"
            by_key[key] = v
            state = {"rule": predicate, "function": {"file": u.file, "name": u.qualname,
                                                    "lines": f"{u.start}-{u.end}", "source": body}}
            jobs.append((state, {key: self._function_question(u, "the rule in state.rule")}))
        raw, usage = self._fan_out(jobs, tag)
        for key, p in raw.items():
            v = by_key[key]
            v.second_pass = p
            v.score = (v.first_pass + p) / 2
        total = SweepUsage()
        total.add(sweep.usage)
        total.add(usage)
        return FunctionSweep(sweep.verdicts, sweep.units_scanned, sweep.files_scanned, total)


@dataclass
class RuleSweep:
    """Result of `sweep_rule`: every function judged, the flagged ones confirmed."""

    flagged: list[FunctionVerdict]
    sweep: FunctionSweep
    mode: str  # "snap" | "snap+savant"
    candidates: int = 0
    confirm_calls: int = 0
    confirm_cost_usd: float = 0.0
    confirm_tokens: int = 0
    confirm_errors: list[str] = field(default_factory=list)
    confirm_cut_off: int = 0  # confirmation calls cut off at the deadline (their usage is not reported by the API)
    conditions: list[dict[str, str]] = field(default_factory=list)  # the compiled checklist Snap applied
    compile_cost_usd: float = 0.0
    compile_cut_off: int = 0
    compile_error: str | None = None
    timings: dict[str, float] = field(default_factory=dict)
    near: list[FunctionVerdict] = field(default_factory=list)  # Snap-only mode: scored just under the threshold
    near_floor: float = SWEEP_NEAR_FLOOR
    threshold: float = SWEEP_THRESHOLD

    @property
    def cost_usd(self) -> float:
        return self.sweep.usage.cost_usd + self.confirm_cost_usd + self.compile_cost_usd

    @staticmethod
    def key(v: FunctionVerdict) -> str:
        return f"{v.unit.file}::{v.unit.qualname}@{v.unit.start}"

    def keys(self) -> set[str]:
        """Every function this answer names, flagged or near miss: what a later sweep need not spell out again."""
        return {self.key(v) for v in (*self.flagged, *self.near)}

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "conditions": self.conditions,
                "compile": {"cost_usd": round(self.compile_cost_usd, 6), "cut_off": self.compile_cut_off,
                            "error": self.compile_error},
                "flagged": [{"file": v.unit.file, "function": v.unit.qualname, "line": v.unit.start,
                             "end_line": v.unit.end, "score": round(v.score, 4), "confirmed": v.confirmed,
                             "evidence": v.evidence} for v in self.flagged],
                "near": [{"file": v.unit.file, "function": v.unit.qualname, "line": v.unit.start,
                          "end_line": v.unit.end, "score": round(v.score, 4)} for v in self.near],
                "functions_judged": self.sweep.units_scanned, "files_judged": self.sweep.files_scanned,
                "candidates": self.candidates, "snap": self.sweep.usage.to_dict(),
                "confirm": {"calls": self.confirm_calls, "input_tokens": self.confirm_tokens,
                            "cost_usd": round(self.confirm_cost_usd, 6), "cut_off": self.confirm_cut_off,
                            "errors": self.confirm_errors[:5]},
                "timings": {k: round(v, 3) for k, v in self.timings.items()}, "cost_usd": round(self.cost_usd, 6)}

    @staticmethod
    def _line(v: FunctionVerdict) -> str:
        return (f"- `{v.unit.file}:{v.unit.start}` `{v.unit.qualname}` (lines {v.unit.start}-{v.unit.end}, "
                f"score {v.score:.2f})" + (f" - {v.evidence}" if v.evidence else ""))

    def to_markdown(self, rule: str = "", listed: set[str] | None = None) -> str:
        """The answer as text. `listed` holds the keys (see `keys`) earlier sweeps of the same session already
        named: those functions are grouped by file on one line each instead of being spelled out again, so a
        follow-up sweep shows at a glance what it added. Nothing is left out."""
        listed = listed or set()
        secs = sum(self.timings.values())
        out = [f"# ZeroGrep sweep ({self.mode})\n",
               f"Judged every one of {self.sweep.units_scanned} functions in {self.sweep.files_scanned} files "
               f"({len(self.sweep.verdicts)} answered) in {secs:.1f}s for ${self.cost_usd:.4f}; "
               f"{self.candidates} candidates, {len(self.flagged)} reported.\n"]
        if rule:
            out.insert(1, f"**Rule:** {rule.strip()[:400]}\n")
        if self.conditions:
            out.append("Checked per function: " + " AND ".join(f"({c['ask']})" for c in self.conditions) + "\n")
        errs = self.sweep.usage.errors + self.confirm_errors
        if errs:
            out.append(f"**Incomplete:** {len(errs)} call(s) failed, e.g. {errs[0]}\n")
        new = [v for v in self.flagged if self.key(v) not in listed]
        again = [v for v in self.flagged if self.key(v) in listed]
        if listed and self.flagged:
            out.append(f"Follow-up sweep: {len(new)} of the {len(self.flagged)} flagged functions are new; "
                       f"{len(again)} were already listed by an earlier sweep in this session.\n")
        if not self.flagged:
            out.append("No function is flagged.\n")
        elif new:
            out.append("## Flagged functions (new in this sweep)\n" if again else "## Flagged functions\n")
            out += [self._line(v) for v in new]
        if again:
            out.append("\n## Flagged again (already listed earlier in this session)\n")
            by_file: dict[str, list[FunctionVerdict]] = {}
            for v in again:
                by_file.setdefault(v.unit.file, []).append(v)
            for path in sorted(by_file):
                names = ", ".join(f"`{v.unit.qualname}` {v.unit.start}"
                                  for v in sorted(by_file[path], key=lambda v: v.unit.start))
                out.append(f"- `{path}`: {names}")
        near = [v for v in self.near if self.key(v) not in listed]
        if near:
            seen = len(self.near) - len(near)
            out.append(f"\n## Near misses ({len(near)} functions scored {self.near_floor:.2f}-{self.threshold:.2f}, "
                       "below the reporting line)\n")
            out.append("Not flagged, but the closest calls" + (f" ({seen} more were already listed earlier)" if seen
                       else "") + ". Read these before rewording the rule: a reworded sweep re-reads every function.\n")
            out += [self._line(v) for v in near[:NEAR_MAX_LISTED]]
            if len(near) > NEAR_MAX_LISTED:
                out.append(f"- ... and {len(near) - NEAR_MAX_LISTED} more near misses with lower scores")
        return "\n".join(out) + "\n"


def confirm_candidates(savant: Any, predicate: str, candidates: list[FunctionVerdict], files: dict[str, str], *,
                       effort: str = "low", batch_units: int = CONFIRM_BATCH_UNITS,
                       batch_tokens: int = CONFIRM_BATCH_TOKENS, max_workers: int = CONFIRM_WORKERS,
                       deadline_s: float | None = CONFIRM_DEADLINE_S, attempts: int = CONFIRM_ATTEMPTS,
                       tag: str = "sweep:confirm") -> dict[str, Any]:
    """Savant reads every flagged function next to the rule and sets `confirmed`/`evidence` on its verdict.

    Returns {calls, cost_usd, input_tokens, cut_off, errors}. Savant's reasoning volume varies a lot between
    identical calls, so each call has a deadline and is re-rolled once; a batch that still has no answer
    leaves its verdicts unconfirmed (the caller falls back to the Snap score)."""
    from zerogrep.clients.savant import SavantDeadlineError

    lines_of: dict[str, list[str]] = {}
    batches: list[list[tuple[str, FunctionVerdict, dict[str, Any]]]] = []
    cur: list[tuple[str, FunctionVerdict, dict[str, Any]]] = []
    cur_tok = 0
    for v in sorted(candidates, key=lambda v: (v.unit.file, v.unit.start)):
        lines = lines_of.setdefault(v.unit.file, to_lines(files.get(v.unit.file, "")))
        view = SnapSweeper._unit_view(v.unit, lines)
        t = _est_tokens(view["source"]) + 40
        if cur and (cur_tok + t > batch_tokens or len(cur) >= batch_units):
            batches.append(cur)
            cur, cur_tok = [], 0
        cur.append((f"c{len(cur)}", v, view))
        cur_tok += t
    if cur:
        batches.append(cur)

    def run(batch: list[tuple[str, FunctionVerdict, dict[str, Any]]]) -> tuple[float, int, int, str | None]:
        body = "\n".join(f'<candidate id="{cid}" file="{view["file"]}" name="{view["name"]}" kind="{view["kind"]}" '
                          f'lines="{view["lines"]}">\n{view["source"]}\n</candidate>' for cid, _, view in batch)
        user = f"<rule>\n{predicate}\n</rule>\n\n<candidates>\n{body}\n</candidates>"
        cut = 0
        res = None
        for _ in range(max(1, attempts)):
            try:
                res = savant.complete([{"role": "system", "content": CONFIRM_SYSTEM},
                                       {"role": "user", "content": user}], schema=("confirm", CONFIRM_SCHEMA),
                                      reasoning_effort=effort, tag=tag, deadline_s=deadline_s)
                break
            except SavantDeadlineError:
                cut += 1
            except Exception as e:
                return 0.0, 0, cut, f"{type(e).__name__}: {e}"[:200]
        if res is None:
            lim = f"{deadline_s:.0f}s" if deadline_s is not None else "deadline"
            return 0.0, 0, cut, f"no answer within {lim} in {cut} attempt(s)"
        by_id = {str(x.get("id")): x for x in (res.parsed or {}).get("verdicts") or [] if isinstance(x, dict)}
        for cid, v, _ in batch:
            hit = by_id.get(cid)
            if hit is not None:
                v.confirmed = bool(hit.get("violates"))
                v.evidence = str(hit.get("evidence", ""))[:240]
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


def compile_rule(savant: Any, predicate: str, *, effort: str = "low", deadline_s: float | None = COMPILE_DEADLINE_S,
                 attempts: int = COMPILE_ATTEMPTS, tag: str = "sweep:compile") -> dict[str, Any]:
    """One small Savant call turns a rule into 1-4 atomic yes/no conditions that Snap applies to every function.

    Returns {conditions, cost_usd, input_tokens, cut_off, error}. On failure `conditions` is empty and the
    sweep falls back to asking about the rule as a whole."""
    from zerogrep.clients.savant import SavantDeadlineError

    out: dict[str, Any] = {"conditions": [], "cost_usd": 0.0, "input_tokens": 0, "cut_off": 0, "error": None}
    msgs = [{"role": "system", "content": COMPILE_SYSTEM}, {"role": "user", "content": f"<rule>\n{predicate}\n</rule>"}]
    for _ in range(max(1, attempts)):
        try:
            res = savant.complete(msgs, schema=("rule_checklist", COMPILE_SCHEMA), reasoning_effort=effort, tag=tag,
                                  deadline_s=deadline_s)
        except SavantDeadlineError:
            out["cut_off"] += 1
            continue
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"[:200]
            return out
        out["cost_usd"] += res.cost_usd
        out["input_tokens"] += res.usage.prompt_tokens
        conds = [c for c in (res.parsed or {}).get("conditions") or [] if isinstance(c, dict) and c.get("ask")]
        out["conditions"] = [{"ask": str(c["ask"]).strip(), "yes": str(c.get("yes", "Yes")).strip(),
                              "no": str(c.get("no", "No")).strip()} for c in conds[:MAX_CONDITIONS]]
        return out
    lim = f"{deadline_s:.0f}s" if deadline_s is not None else "deadline"
    out["error"] = f"the rule compiler gave no answer within {lim} in {out['cut_off']} attempt(s)"
    return out


def sweep_rule(sweeper: SnapSweeper, predicate: str, files: dict[str, str], outlines: dict[str, FileOutline], *,
               savant: Any = None, confirm: bool = False, compile: bool = False, effort: str = "low",  # noqa: A002
               floor: float = CONFIRM_FLOOR, threshold: float = SWEEP_THRESHOLD,
               near_floor: float = SWEEP_NEAR_FLOOR,
               conditions: list[dict[str, str]] | None = None, tag: str = "sweep") -> RuleSweep:
    """Which functions does this rule flag?

    sweep     Snap is asked about EVERY function, each shown on its own; score >= threshold is reported.
              This is the default and makes no Savant call: seconds and about two cents per 1,000 functions.
              Functions scored from `near_floor` up to the threshold are kept as near misses, so a caller
              who worries about recall can read the closest calls instead of sweeping again.
    confirm   optional: Savant re-reads only the functions Snap scored >= floor and has the last word.
              Higher precision, but a Savant read takes tens of seconds to minutes.
    compile   optional, experimental: Savant first turns the rule into 1-4 atomic yes/no conditions that Snap
              answers separately (or pass your own `conditions`). It did not help on the Pillar 5 dev rules.
    """
    t0 = time.perf_counter()
    out = RuleSweep(flagged=[], sweep=FunctionSweep([], 0, 0, SweepUsage()), mode="snap")
    if compile and conditions is None and savant is not None:
        comp = compile_rule(savant, predicate, effort=effort, tag=f"{tag}:compile")
        conditions = comp["conditions"]
        out.compile_cost_usd, out.compile_cut_off, out.compile_error = comp["cost_usd"], comp["cut_off"], comp["error"]
        out.mode = "savant-compiled+snap" if conditions else "snap"
    out.conditions = conditions or []
    t1 = time.perf_counter()
    out.timings["compile_s"] = t1 - t0
    out.sweep = sweeper.sweep_focused(predicate, files, outlines, conditions=out.conditions, tag=f"{tag}:functions")
    t2 = time.perf_counter()
    out.timings["sweep_s"] = t2 - t1
    if not (confirm and savant is not None):
        out.flagged = out.sweep.flagged(threshold)
        out.candidates = len(out.flagged)
        out.near_floor, out.threshold = min(near_floor, threshold), threshold
        out.near = sorted((v for v in out.sweep.verdicts if out.near_floor <= v.score < threshold),
                          key=lambda v: (-v.score, v.unit.file, v.unit.start))
        return out
    cands = [v for v in out.sweep.verdicts if v.score >= floor]
    out.mode, out.candidates = out.mode + "+savant-confirm", len(cands)
    c = confirm_candidates(savant, predicate, cands, files, effort=effort, tag=f"{tag}:confirm")
    out.confirm_calls, out.confirm_cost_usd, out.confirm_tokens = c["calls"], c["cost_usd"], c["input_tokens"]
    out.confirm_cut_off, out.confirm_errors = c["cut_off"], c["errors"]
    out.timings["confirm_s"] = time.perf_counter() - t2
    # confirmed by Savant; a candidate whose confirmation call failed falls back to the Snap threshold
    out.flagged = sorted((v for v in cands if v.confirmed or (v.confirmed is None and v.score >= threshold)),
                         key=lambda v: (v.unit.file, v.unit.start))
    return out


__all__ = ["CONFIRM_FLOOR", "RuleSweep", "compile_rule", "confirm_candidates", "sweep_rule", "FileRank", "FunctionSweep", "FunctionVerdict", "SnapSweeper", "SweepUsage", "SWEEP_THRESHOLD",
           "SWEEP_REJUDGE_FLOOR", "SWEEP_NEAR_FLOOR",
           "LOCATE_ASK", "LOCATE_TRUE", "LOCATE_FALSE", "READ_ASK", "READ_TRUE", "READ_FALSE"]
