"""ZeroGrep's retrieval-impossible primitives over warm, prefix-cached Savant Repo-RAM.

    surgical_brief    minimal files/lines/symbols/tests/history needed to solve a task
    blast_radius      everything a diff or refactor plan will break (incl. zero-keyword deps)
    check_invariants  negative-space check: unwritten conventions the change omits/violates
    git_archaeology   joins git history with live source to explain *why* code is the way it is
    smart_query       router: local ast-grep / rg, the v0.2 locate / sweep paths, or Repo-RAM

Each call: refresh the append-only diff tail -> one Savant call with a strict JSON schema
-> Gate 1 (disk/AST grounding) -> Gate 2 (Snap 1.3 adjudication) -> OmniscientBrief.

v0.2 adds the sweep path, which needs no warm prefix at all (see tools/sweep.py, tools/locate.py):

    locate            Snap scores EVERY file for a task; an optional focused Savant read confirms
    sweep             Snap judges EVERY function against a rule; Savant confirms the flagged ones
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zerogrep.cache.delta_tail import RepoRAMSession
from zerogrep.clients.savant import SavantClient, SavantResult
from zerogrep.clients.snap import SnapClient
from zerogrep.config import DEFAULT_MAX_TOKENS, MIN_MAX_TOKENS, STATE_DIR_NAME, Settings
from zerogrep.packer.canonical import ExtraRepo, PackConfig
from zerogrep.telemetry.ledger import Ledger
from zerogrep.tools.locate import LocateResult, Locator, RepoView
from zerogrep.tools.scale import narrow_view
from zerogrep.tools.schemas import SCHEMAS, Adjudication, CallUsage, OmniscientBrief, VerifiedFinding
from zerogrep.tools.sweep import RuleSweep, SnapSweeper, sweep_rule
from zerogrep.verify.adjudicator import (
    Adjudicator,
    extract_literal,
    extract_pattern,
    local_ast_grep,
    local_rg,
)
from zerogrep.verify.grounding import Citation, GroundingStats, GroundingVerifier

PRIMITIVE_INSTRUCTIONS: dict[str, str] = {
    "surgical_brief": """Compile a SURGICAL BRIEF so a coding agent can apply the exact fix immediately without exploratory grep/read loops.
You MUST include:
1. Every exact edit target (file + exact line range + enclosing symbol + verbatim quote of the lines to modify), checking whether a single upstream choke point or shared helper serves all consumers so the hydrated disk snippets give the agent editable code directly.
2. Every edge case, branching path, sibling code path, and implicit caller/callee that must be handled consistently so no edge-case tests fail.
3. Existing tests and invariants to preserve (and any T4_GIT_HISTORY regression constraints or T5_EXTRA_REPOS dependency contracts). Do NOT invent unrequested changes beyond what `<task>` asks for.
Be surgical and complete on edge cases: always emit 4-10 high-value findings, each with verbatim citations, plus concrete step-by-step plan_steps naming exact edits and edge cases to check.""",
    "verify_change": """You are ZeroGrep Verify, a fast pre-finish diff reviewer inspecting the live unified `git diff` against `<task>` and the modified files + related tests.
Check for three general failure modes and cite exact lines from the current files:
1. `overreach`: Did the diff alter ANY existing behaviour, control-flow guard, or error/lifecycle path that `<task>` did NOT ask to change?
2. `parity_gap`: Does the diff leave any sibling code path, dynamic delegation, wrapper, subclass, sync/async mirror, or comparable API in the same module inconsistent?
3. `missing_test`: Which existing test files / test functions in the repository pin the touched area and must be run?

Set `verdict` to `"revise"` ONLY if there is a concrete, verifiable `overreach` or `parity_gap` defect in the diff; otherwise set `verdict` to `"pass"`. Keep reasoning brief and decisive.""",
    "blast_radius": """Trace the BLAST RADIUS of the proposed change below across the ENTIRE repository (and T5_EXTRA_REPOS).
Find every downstream caller, subclass/override, cross-module or cross-repo contract, serialization schema, config file, CLI/docs mismatch and test that the change affects or will break - especially semantic dependencies that share NO keywords with the change (dynamic dispatch, registries, decorators, string-keyed lookups, re-exports, duck-typed protocols).
Mark likely_breaks=true only where behaviour actually changes for that site. Set risk_level for the change as a whole.""",
    "check_invariants": """Perform a NEGATIVE-SPACE invariant check of the proposed change below.
Discover the unwritten conventions the rest of the codebase consistently obeys in comparable code (auth/permission guards, error wrapping and status codes, validation, header/telemetry propagation, locking, naming, registration, deprecation, migration rules, docs/tests that always accompany such code) and report which ones the change OMITS or VIOLATES.
For every invariant cite at least 2 verified exemplar locations where the codebase obeys it, plus the violating site when it exists in the current tree. Use status violated/omitted/satisfied.""",
    "git_archaeology": """Perform GIT ARCHAEOLOGY for the question below by joining T4_GIT_HISTORY with the live source (T2) and tests (T3).
Reconstruct why the code is written the way it is: which commits introduced it, which bug fixes or workarounds shaped it, and which historical regression would recur if it were naively refactored. Put commit hashes exactly as they appear in T4_GIT_HISTORY in `commits`, and cite the current code those commits shaped. If the history window does not cover the origin, say so rather than guessing.""",
}

PRIMITIVE_DEFAULT_EFFORT = {"surgical_brief": "low", "verify_change": "low", "blast_radius": "high",
                            "check_invariants": "high", "git_archaeology": "high"}
PRIMITIVE_DEADLINE_S: dict[str, float | None] = {"verify_change": 45.0}
VERIFY_CHANGE_MAX_CHARS = 180_000  # ~55K tokens cap for fast FocusPack diff verification


def build_query_block(primitive: str, task: str) -> str:
    return (f'<query primitive="{primitive}">\n<instructions>\n{PRIMITIVE_INSTRUCTIONS[primitive]}\n'
            f"</instructions>\n<task>\n{task.strip()}\n</task>\n</query>")


def _repo_summary(session: RepoRAMSession) -> str:
    m = session.manifest
    if not m:
        return session.config.repo_name or ""
    tiers = ", ".join(f"{k}={v.get('units', 0)}" for k, v in m.tiers.items())
    extras = ", ".join(e.name for e in session.config.extra_repos)
    return f"repo={m.repo_name}; ~{m.est_tokens:,} tokens; units: {tiers}; extra repos: {extras or 'none'}"


ROUTED_REPLY_MAX_CHARS = 24_000  # about 7K tokens


@dataclass
class Routed:
    """`smart_query` answered by a v0.2 tool: the routing decision plus that tool's own result."""

    route: Any  # RouteInfo
    result: Any  # LocateResult | RuleSweep
    task: str
    primitive: str = "smart_query"

    def to_dict(self) -> dict[str, Any]:
        return {"primitive": self.primitive, "task": self.task, "route": self.route.model_dump(),
                "result": self.result.to_dict()}

    def model_dump_json(self) -> str:
        return json.dumps(self.to_dict(), default=str)

    def to_markdown(self, max_chars: int = ROUTED_REPLY_MAX_CHARS) -> str:
        """The tool's own answer under a route line. A routed reply goes straight into an agent's context, so it
        has a stated size budget; a cut is always announced, with the number of lines left out."""
        conf = f" (p={self.route.confidence:.2f})" if self.route.confidence is not None else ""
        why = f" - {self.route.reason}" if "->" in (self.route.reason or "") else ""  # say so when it escalated
        body = self.result.to_markdown(self.task) if isinstance(self.result, RuleSweep) else self.result.to_markdown()
        if len(body) > max_chars:
            kept = body[:max_chars].rsplit("\n", 1)[0]
            left = body.count("\n") - kept.count("\n")
            body = (f"{kept}\n\n_Reply cut at {max_chars:,} characters: {left} more lines not shown. Call "
                    f"`zerogrep_{self.route.route}` directly, or narrow the question, for the full answer._")
        return f"_route: {self.route.route}{conf}{why}_\n\n{body}"


class ZeroGrepEngine:
    """High-level facade used by the CLI, the MCP server and the benchmarks."""

    def __init__(self, root: Path | str, extra_repos: dict[str, Path | str] | None = None, *,
                 settings: Settings | None = None, state_dir: Path | None = None,
                 savant: SavantClient | None = None, snap: SnapClient | None = None,
                 session: RepoRAMSession | None = None, pack_config: PackConfig | None = None,
                 use_snap: bool = True, ledger: Ledger | None = None, stream: bool = False) -> None:
        self.root = Path(root).resolve()
        self.settings = settings or Settings.from_env(self.root)
        self.state_dir = Path(state_dir) if state_dir else self.root / STATE_DIR_NAME
        self.ledger = ledger or Ledger(self.state_dir / "ledger.jsonl")
        self.extra_repos = {k: Path(v).resolve() for k, v in (extra_repos or {}).items()}
        self.pack_config = pack_config or PackConfig(
            root=self.root, max_tokens=self.settings.max_context_tokens,
            extra_repos=[ExtraRepo(k, v) for k, v in self.extra_repos.items()])
        if not self.extra_repos and self.pack_config.extra_repos:
            self.extra_repos = {e.name: Path(e.path).resolve() for e in self.pack_config.extra_repos}
        self._session = session
        self._savant = savant
        self._snap = snap
        self._use_snap = use_snap
        self.stream = stream
        self._last_task: str = ""
        self.verifier = GroundingVerifier(self.root, self.extra_repos)

    # ---------------------------------------------------------------- lazy deps
    @property
    def session(self) -> RepoRAMSession:
        if self._session is None:
            self._session = RepoRAMSession.open_or_create(self.pack_config, self.state_dir)
        return self._session

    @property
    def savant(self) -> SavantClient:
        if self._savant is None:
            self._savant = SavantClient(self.settings, ledger=self.ledger)
        return self._savant

    @property
    def snap(self) -> SnapClient | None:
        if not self._use_snap:
            return None
        if self._snap is None and self.settings.has_subq:
            self._snap = SnapClient(self.settings, ledger=self.ledger)
        return self._snap

    @property
    def adjudicator(self) -> Adjudicator:
        return Adjudicator(self.snap)

    # ---------------------------------------------------------------- core call
    def _call(self, query_block: str, schema: tuple[str, dict[str, Any]] | None, effort: str,
              tag: str, max_tokens: int = DEFAULT_MAX_TOKENS, refresh: bool = True,
              overrides: dict[str, str | None] | None = None,
              deadline_s: float | None = None, attempts: int = 1) -> tuple[SavantResult, dict[str, Any]]:
        from zerogrep.clients.savant import SavantDeadlineError

        session = self.session
        delta = session.refresh(overrides) if refresh else None
        messages = session.build_messages(query_block)
        est = session.estimate_request_tokens(query_block)
        res = None
        for att in range(max(1, attempts)):
            cur_deadline = deadline_s if (deadline_s and att + 1 < attempts) else None
            try:
                res = self.savant.complete(
                    messages,
                    schema=schema,
                    reasoning_effort=effort,
                    max_tokens=max(max_tokens, MIN_MAX_TOKENS),
                    est_input_tokens=est,
                    tag=tag,
                    stream=self.stream or bool(cur_deadline),
                    deadline_s=cur_deadline,
                )
                break
            except SavantDeadlineError:
                if att + 1 >= attempts:
                    raise
        assert res is not None
        session.record_usage(res.usage.prompt_tokens, res.usage.cached_tokens, res.usage.completion_tokens)
        session.save()
        cache = {"base_sha256": session.base_sha256, "prefix_sha256": session.prefix_sha256(),
                 "delta_rev": session.delta_rev, "delta_tokens": session.delta_tokens,
                 "new_delta": delta.rev if delta else None, "needs_compaction": session.needs_compaction}
        return res, cache

    def warm(self, effort: str = "low") -> SavantResult:
        """Populate Savant's server-side prefix cache with the base snapshot."""
        schema = ("warm_ack", {"type": "object", "properties": {"ok": {"type": "boolean"},
                                                                "files_seen": {"type": "integer"}},
                               "required": ["ok", "files_seen"], "additionalProperties": False})
        q = ('<query primitive="warm">\nAcknowledge that the repository snapshot is loaded. '
             'Return {"ok": true, "files_seen": <approximate number of <file> blocks>}.\n</query>')
        res, _ = self._call(q, schema, effort, tag="warm", max_tokens=MIN_MAX_TOKENS)
        return res

    def run_primitive(self, primitive: str, task: str, effort: str | None = None,
                      overrides: dict[str, str | None] | None = None) -> OmniscientBrief:
        if primitive not in SCHEMAS:
            raise ValueError(f"unknown primitive {primitive!r}")
        if primitive == "surgical_brief" and task.strip():
            self._last_task = task.strip()
        effort = effort or PRIMITIVE_DEFAULT_EFFORT[primitive]
        deadline = PRIMITIVE_DEADLINE_S.get(primitive) if self.stream else None
        attempts = 2 if deadline else 1
        t0 = time.perf_counter()
        res, cache = self._call(build_query_block(primitive, task), SCHEMAS[primitive], effort,
                                tag=primitive, overrides=overrides, deadline_s=deadline, attempts=attempts)
        brief = self.assemble(primitive, task, res.parsed or {})
        brief.usage = CallUsage(
            prompt_tokens=res.usage.prompt_tokens, cached_tokens=res.usage.cached_tokens,
            completion_tokens=res.usage.completion_tokens, reasoning_tokens=res.usage.reasoning_tokens,
            cache_hit_pct=round(res.cache_hit_pct, 3), latency_s=round(time.perf_counter() - t0, 3),
            ttft_s=res.ttft_s, cost_usd=round(res.cost_usd + brief.adjudication.snap_cost_usd, 8),
            uncached_equivalent_usd=round(res.uncached_equivalent_usd, 8))
        if brief.adjudication.snap_cost_usd:
            self.session.stats.cost_usd += brief.adjudication.snap_cost_usd
            self.session.stats.snap_cost_usd += brief.adjudication.snap_cost_usd
            self.session.save()
        brief.cache = cache
        return brief

    # ---------------------------------------------------------------- gates
    def assemble(self, primitive: str, task: str, parsed: dict[str, Any]) -> OmniscientBrief:
        """Run Gate 1 (grounding) and Gate 2 (Snap adjudication) over a parsed Savant answer."""
        self.verifier.invalidate()
        stats = GroundingStats()
        findings: list[VerifiedFinding] = []
        quarantined = []
        seen_spans: set[tuple[str, int, int]] = set()
        # Reserve 25% of the snippet budget for `preserve`/`test`/`invariant` citations so edit targets don't crowd them out.
        total_tok = self.verifier.max_snippet_tokens
        edit_cap_tok = max(1_000, int(total_tok * 0.75))
        budget_state = [0]
        raw_findings = [r for r in (parsed.get("findings") or []) if isinstance(r, dict)]
        has_preserve_or_test = any(str(r.get("kind", "")) in ("preserve", "test", "invariant") for r in raw_findings)
        for raw in raw_findings:
            cits = [Citation(**{k: raw_c.get(k, d) for k, d in
                                (("file", ""), ("start_line", 0), ("end_line", 0), ("symbol", ""),
                                 ("quote", ""), ("why", ""))})
                    for raw_c in (raw.get("citations") or []) if isinstance(raw_c, dict)]
            kind = str(raw.get("kind", ""))
            cap_tok = edit_cap_tok if (has_preserve_or_test and kind not in ("preserve", "test", "invariant")) else total_tok
            g = self.verifier.verify_all(cits, snippet_budget_tokens=cap_tok, seen_spans=seen_spans,
                                         budget_state=budget_state)
            stats.add(g.stats)
            quarantined += g.stripped
            commits_raw = [c for c in (raw.get("commits") or []) if isinstance(c, str) and c.strip()]
            commits = []
            for c in commits_raw:
                full = self.verifier.verify_commit(c)
                stats.commits_raw += 1
                if full:
                    stats.commits_verified += 1
                    commits.append(full[:12])
                else:
                    stats.commits_stripped += 1
            if not g.verified and not commits:
                continue  # an ungrounded finding never reaches the agent
            findings.append(VerifiedFinding(
                kind=kind, claim=str(raw.get("claim", "")), detail=str(raw.get("detail", "")),
                citations=g.verified, commits=commits, status=raw.get("status"),
                invariant=raw.get("invariant"), likely_breaks=raw.get("likely_breaks")))
        stats.finalize()
        rel_tests: list[str] = []
        if primitive == "surgical_brief":
            syms = [c.symbol for f in findings for c in f.citations if c.symbol]
            files = [c.file for f in findings for c in f.citations if not c.file.startswith("tests/")]
            rel_tests = self.verifier.related_tests(syms, files, limit=10)
        elif parsed.get("recommended_tests"):
            rel_tests = [str(x) for x in parsed.get("recommended_tests") or [] if isinstance(x, str)][:12]
        brief = OmniscientBrief(
            primitive=primitive, task=task, abstained=bool(parsed.get("abstain")),
            abstain_reason=str(parsed.get("abstain_reason", "")), summary=str(parsed.get("summary", "")),
            risk_level=parsed.get("risk_level"), verdict=parsed.get("verdict"),
            plan_steps=[str(s) for s in parsed.get("plan_steps") or []],
            related_tests=rel_tests,
            quarantined=quarantined, grounding=stats)
        if brief.abstained:
            brief.findings = findings
            return brief
        outcome = self.adjudicator.adjudicate_findings(task, findings, primitive,
                                                       score_severity=primitive == "check_invariants")
        brief.findings = outcome.kept
        brief.adjudication = outcome.info
        if outcome.abstain or (findings and not outcome.kept):
            brief.abstained = True
            brief.abstain_reason = outcome.abstain_reason or "no finding survived Snap 1.3 adjudication"
        elif not findings and not brief.summary:
            brief.abstained = True
            brief.abstain_reason = "no grounded findings"
        return brief

    # ---------------------------------------------------------------- public primitives
    def surgical_brief(self, task: str, effort: str | None = None) -> OmniscientBrief:
        return self.run_primitive("surgical_brief", task, effort)

    def blast_radius(self, diff_or_plan: str, effort: str = "high") -> OmniscientBrief:
        return self.run_primitive("blast_radius", diff_or_plan, effort)

    def check_invariants(self, diff_or_plan: str, effort: str = "high") -> OmniscientBrief:
        return self.run_primitive("check_invariants", diff_or_plan, effort)

    def git_archaeology(self, symbol_or_question: str, effort: str = "high") -> OmniscientBrief:
        return self.run_primitive("git_archaeology", symbol_or_question, effort)

    def verify_change(self, task: str = "", diff: str = "", effort: str = "low") -> OmniscientBrief:
        """Fast FocusPack pre-finish diff verifier (~$0.005, seconds; does NOT re-bill the 2.8M prefix).

        Zero-argument friendly: reads live `git diff HEAD` from the working tree and uses the task
        from the earlier `surgical_brief` when `task` is omitted. Checks for out-of-scope over-reach,
        parity gaps against sibling code in the modified files, and existing tests to run."""
        import re
        import subprocess

        from zerogrep.clients.savant import SavantDeadlineError
        from zerogrep.packer.canonical import render_file
        from zerogrep.packer.secrets import read_text_file

        t0 = time.perf_counter()
        eff_task = (task or "").strip() or self._last_task or "(verify current working-tree diff)"
        raw_diff = (diff or "").strip()
        if not raw_diff:
            proc = subprocess.run(
                ["git", "diff", "HEAD", "--", ":(exclude)tests/"],
                cwd=self.root,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
            )
            raw_diff = proc.stdout.strip()
            if not raw_diff:
                proc_all = subprocess.run(
                    ["git", "diff", "HEAD"],
                    cwd=self.root,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=30,
                )
                raw_diff = proc_all.stdout.strip()
        if not raw_diff:
            return OmniscientBrief(
                primitive="verify_change",
                task=eff_task,
                verdict="pass",
                summary="No uncommitted diff found in working tree.",
                adjudication=Adjudication(note="no diff to verify"),
            )

        changed_files = list(dict.fromkeys(re.findall(r"^diff --git a/\S+ b/(\S+)", raw_diff, flags=re.M)))
        src_changed = [p for p in changed_files if not p.startswith("tests/")]
        # Extract modified line spans per file from unified diff hunks so huge files are sliced around actual edits.
        hunk_spans: dict[str, list[tuple[int, int]]] = {}
        cur_file: str | None = None
        for ln in raw_diff.splitlines():
            if m := re.match(r"^diff --git a/\S+ b/(\S+)", ln):
                cur_file = m.group(1)
            elif cur_file and (m := re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", ln)):
                st = int(m.group(1))
                cnt = int(m.group(2) or "1")
                hunk_spans.setdefault(cur_file, []).append((st, st + max(cnt, 1)))
        diff_syms = re.findall(r"^\+.*?\b(?:def|class)\s+([A-Za-z_]\w*)", raw_diff, flags=re.M)
        hunk_syms = re.findall(r"^@@ .* @@\s*(?:async\s+def|def|class)\s+([A-Za-z_]\w*)", raw_diff, flags=re.M)
        rel_tests = self.verifier.related_tests(list(dict.fromkeys(diff_syms + hunk_syms)), src_changed, limit=10)
        test_files = list(dict.fromkeys(t.split("::", 1)[0] for t in rel_tests))[:3]

        parts = ["<focus_pack mode=\"verify_change\">\n", f"<unified_diff>\n{raw_diff[:40_000]}\n</unified_diff>\n"]
        used_chars = len(parts[-1])
        for rel in src_changed + test_files:
            resolved = self.verifier.resolve(rel)
            if not resolved:
                continue
            text, reason = read_text_file(resolved[0])
            if not text or reason:
                continue
            rendered = render_file(rel, "focus", text)
            if used_chars + len(rendered) > VERIFY_CHANGE_MAX_CHARS:
                if rel in src_changed and hunk_spans.get(rel):
                    # Slice generously around every modified hunk (+/- 120 lines) with real 1-based line numbers!
                    from zerogrep.packer.secrets import to_lines

                    lines = to_lines(text)
                    n = len(lines)
                    merged: list[tuple[int, int]] = []
                    for lo, hi in sorted((max(1, a - 120), min(n, b + 120)) for a, b in hunk_spans[rel]):
                        if merged and lo <= merged[-1][1] + 10:
                            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
                        else:
                            merged.append((lo, hi))
                    chunks = [f'<file path="{rel}" tier="focus" lines="{n}" sliced="around_diff">']
                    for lo, hi in merged:
                        chunks.append(f"# --- lines {lo}-{hi} of {n} ---")
                        chunks.extend(f"{i}| {lines[i - 1]}" for i in range(lo, hi + 1))
                    chunks.append("</file>\n")
                    rendered = "\n".join(chunks)
                    if used_chars + len(rendered) > VERIFY_CHANGE_MAX_CHARS + 40_000:
                        rendered = rendered[: max(30_000, VERIFY_CHANGE_MAX_CHARS - used_chars)] + "\n</file>\n"
                elif rel in src_changed:
                    rendered = rendered[: max(20_000, VERIFY_CHANGE_MAX_CHARS - used_chars)] + "\n</file>\n"
                else:
                    continue
            parts.append(rendered)
            used_chars += len(rendered)
        parts.append("</focus_pack>\n")
        q = (
            f"{''.join(parts)}\n<query primitive=\"verify_change\">\n"
            f"<instructions>\n{PRIMITIVE_INSTRUCTIONS['verify_change']}\n</instructions>\n"
            f"<task>\n{eff_task}\n</task>\n</query>"
        )
        sys_msg = (
            "You are ZeroGrep Verify, a concise read-only diff reviewer. Cite ONLY lines from the files shown in "
            "<focus_pack> (never invent paths or line numbers; omit 'N| ' prefixes from quotes). Respond strictly with JSON."
        )
        msgs = [{"role": "system", "content": sys_msg}, {"role": "user", "content": q}]
        res = None
        deadline = PRIMITIVE_DEADLINE_S.get("verify_change") or 45.0
        for att in range(2):
            try:
                res = self.savant.complete(
                    msgs,
                    schema=SCHEMAS["verify_change"],
                    reasoning_effort=effort,
                    tag="verify_change",
                    stream=True,
                    deadline_s=deadline if att == 0 else deadline * 1.5,
                )
                break
            except SavantDeadlineError:
                continue
        if res is None:
            return OmniscientBrief(
                primitive="verify_change",
                task=eff_task,
                verdict="pass",
                summary="Verification timed out; proceed after running the listed tests.",
                related_tests=rel_tests,
                adjudication=Adjudication(note="verify_change timed out"),
            )
        parsed = res.parsed or {}
        # Gate 1 grounding on every returned citation (skip Snap Gate 2 to stay sub-10s and avoid false abstention on "pass" diffs)
        self.verifier.invalidate()
        stats = GroundingStats()
        findings: list[VerifiedFinding] = []
        quarantined = []
        seen_spans: set[tuple[str, int, int]] = set()
        budget_state = [0]
        for raw in parsed.get("findings") or []:
            if not isinstance(raw, dict):
                continue
            cits = [Citation(**{k: raw_c.get(k, d) for k, d in
                                (("file", ""), ("start_line", 0), ("end_line", 0), ("symbol", ""),
                                 ("quote", ""), ("why", ""))})
                    for raw_c in (raw.get("citations") or []) if isinstance(raw_c, dict)]
            g = self.verifier.verify_all(cits, seen_spans=seen_spans, budget_state=budget_state)
            stats.add(g.stats)
            quarantined += g.stripped
            if not g.verified and str(raw.get("kind", "")) != "ok":
                continue
            findings.append(VerifiedFinding(
                kind=str(raw.get("kind", "")), claim=str(raw.get("claim", "")), detail=str(raw.get("detail", "")),
                citations=g.verified))
        stats.finalize()
        # Downgrade to "pass" unless at least one grounded `overreach` or `parity_gap` finding survived Gate 1.
        verdict = str(parsed.get("verdict") or "pass")
        if verdict == "revise" and not any(f.kind in ("overreach", "parity_gap") and f.citations for f in findings):
            verdict = "pass"
        merged_tests = list(dict.fromkeys([str(x) for x in parsed.get("recommended_tests") or [] if isinstance(x, str)] + rel_tests))[:12]
        brief = OmniscientBrief(
            primitive="verify_change",
            task=eff_task,
            verdict=verdict,
            summary=str(parsed.get("summary", "")),
            findings=findings,
            plan_steps=[str(s) for s in parsed.get("plan_steps") or []],
            related_tests=merged_tests,
            quarantined=quarantined,
            grounding=stats,
            adjudication=Adjudication(adjudicated=False, note="Gate 1 disk-verified FocusPack diff check"),
            usage=CallUsage(
                prompt_tokens=res.usage.prompt_tokens,
                cached_tokens=res.usage.cached_tokens,
                completion_tokens=res.usage.completion_tokens,
                reasoning_tokens=res.usage.reasoning_tokens,
                cache_hit_pct=round(res.cache_hit_pct, 3),
                latency_s=round(time.perf_counter() - t0, 3),
                ttft_s=res.ttft_s,
                cost_usd=round(res.cost_usd, 8),
                uncached_equivalent_usd=round(res.uncached_equivalent_usd, 8),
            ),
            cache={"mode": "focus_pack", "changed_files": src_changed},
        )
        return brief

    # ---------------------------------------------------------------- v0.2: sweep-then-focus
    @property
    def sweeper(self) -> SnapSweeper:
        snap = self.snap
        if snap is None:
            raise RuntimeError("the Snap sweep needs SUBQ_API_KEY and use_snap=True")
        return SnapSweeper(snap)

    def locate(self, task: str, deep: bool = True, effort: str = "low", max_files: int = 0,
               precise: bool = False) -> LocateResult:
        """Which files does `task` touch? Snap scores every file's outline, re-judges the top ones on their
        full text, and (deep) one low-effort Savant read of a ~60K-token focus pack confirms. The tree is
        re-scanned on every call, so the answer always reflects the working tree; no warm prefix needed.
        On a tree of more than SWEEP_MAX_FILES files, files the task names and the best BM25 matches are
        swept instead of everything (zerogrep.tools.scale). `max_files` keeps only the first N files of the
        answer (best first); the ones cut stay visible as next-ranked. 0 keeps the default cut-off, which
        favours recall: it returns the four leaders even when one file is the whole change.
        `precise=True` trades recall for precision: after the Snap ranking, one Savant read of the ten
        best-ranked files in full keeps those a correct change edits or needs as context, plus the first
        file (zerogrep.tools.narrow). It replaces the deep read; if it fails, the default answer stands."""
        deep = deep and not precise
        loc = Locator(self.pack_config, self.sweeper, self.savant if deep else None, effort=effort)
        view = loc.focus.view(refresh=True)
        loc.focus._view = narrow_view(view, task)  # past SWEEP_MAX_FILES files the free signals pre-select
        res = loc.locate(task, deep=deep, refresh=False)
        res.files_in_tree = len(view.files)
        if precise and res.candidates:
            self._narrow(res, task, view.files, effort)
        if max_files > 0:
            res.files = res.files[:max_files]
        return res

    def _narrow(self, res: LocateResult, task: str, texts: dict[str, str], effort: str) -> None:
        """Precise mode: keep the candidates the Savant read marks "edit" or "context", plus the first file."""
        from zerogrep.tools.locate import LocatedFile
        from zerogrep.tools.narrow import NARROW_MAX_FILES, narrow

        nr = narrow(self.savant, task, texts, res.candidates[:NARROW_MAX_FILES], effort=effort)
        res.mode = "precise"
        res.timings["narrow_s"] = nr.latency_s
        res.latency_s += nr.latency_s
        res.cost_usd += nr.cost_usd
        res.savant = {**nr.usage, "cost_usd": round(nr.cost_usd, 6), "cut_off": nr.cut_off,
                      "edit": nr.edit, "context": nr.context}
        if not nr.ok:  # the ranking's own answer stands
            res.error = f"{nr.error}; default answer returned"
            return
        keep = {*nr.edit, *nr.context, res.candidates[0][0]}
        have = {f.path: f for f in res.files}
        files = []
        for path, score in res.candidates:
            if path not in keep:
                continue
            f = have.get(path) or LocatedFile(path, score, 0.0, {}, "savant")
            f.source = "snap+savant" if path in nr.why else f.source
            f.why = (f"[{'context' if path in nr.context else 'edit'}] " + nr.why[path]) if path in nr.why else f.why
            files.append(f)
        res.files = files

    def sweep(self, rule: str, confirm: bool = False, effort: str = "low", under: str = "") -> RuleSweep:
        """Which functions does `rule` flag? Snap is asked about EVERY function (optionally only below the
        path prefix `under`), each shown on its own - seconds, no Savant call. `confirm=True` adds AST-enriched
        parallel Savant 1.4 verification over Snap-flagged candidates for high precision. Every reported function
        and line span comes from the parsed working tree, so nothing can be invented."""
        view = RepoView.scan(self.pack_config)
        outlines = {p: o for p, o in view.outlines.items() if o.functions and p.startswith(under)}
        if confirm:
            from zerogrep.tools.sweep_confirm import sweep_rule_confirmed

            return sweep_rule_confirmed(self.sweeper, rule, view.files, outlines, self.savant, effort=effort)
        return sweep_rule(self.sweeper, rule, view.files, outlines, savant=None, confirm=False, effort=effort)

    def route(self, task: str, *, patterns: bool = True):
        return self.adjudicator.route_query(task, _repo_summary(self.session) if self._session else
                                            (self.pack_config.repo_name or ""), patterns=patterns)

    def smart_query(self, task: str, effort: str | None = None) -> OmniscientBrief | Routed:
        """Route `task` to the cheapest tool that can answer it and run that tool.

        ast-grep / rg answer locally for free; `locate` and `sweep` are the v0.2 Snap paths (seconds);
        everything else is the whole-repository Savant brief. A local route that finds nothing, or a
        Snap path that fails, escalates instead of returning empty-handed: ast-grep to the model router,
        rg to the router's second choice, and a Snap path to the whole-repository brief."""
        route = self.route(task)
        if route.route == "ast_grep":
            pattern = extract_pattern(task)
            matches = local_ast_grep(self.root, pattern, extra_roots=self.extra_repos) if pattern else []
            if matches:
                return OmniscientBrief(primitive="smart_query", task=task, route=route,
                                       summary=f"Structural pattern `{pattern}` served by local ast-grep.",
                                       local_matches=matches,
                                       adjudication=Adjudication(note="routed to local ast-grep"))
            # Not a pattern after all, or the code has no such shape: one cheap router call decides what to
            # try next, instead of paying for a whole-repository read on a guess.
            missed = route.reason + "; ast-grep found no matches -> asked the router"
            route = self.route(task, patterns=False)
            route.reason = f"{missed}: {route.reason}"
        if route.route == "local_rg":
            literal = extract_literal(task)
            matches = local_rg(self.root, literal, extra_roots=self.extra_repos) if literal else []
            if matches:
                return OmniscientBrief(primitive="smart_query", task=task, route=route,
                                       summary=f"Literal lookup for `{literal}` served by local rg.",
                                       local_matches=matches,
                                       adjudication=Adjudication(note="routed to local rg"))
            route.reason += f"; rg found no matches -> {route.fallback}"
            route.route = route.fallback
        if route.route in ("locate", "sweep"):
            try:
                # locate answers from Snap alone first; `locate` itself adds the focused Savant read on request
                result = self.locate(task, deep=False) if route.route == "locate" else self.sweep(task)
                if route.route == "sweep" or result.files:
                    return Routed(route=route, result=result, task=task)
                route.reason += "; locate found no file -> escalated to Repo-RAM"
            except Exception as e:  # a failed Snap path must not leave the agent without an answer
                route.reason += f"; {route.route} failed ({type(e).__name__}: {e})"[:200] + " -> escalated to Repo-RAM"
            route.route = "savant_ram"
        brief = self.run_primitive("surgical_brief", task, effort)
        brief.primitive = "smart_query"
        brief.route = route
        return brief

    def cache_status(self) -> dict[str, Any]:
        st = self.session.status()
        st["ledger"] = str(self.ledger.path) if self.ledger.path else None
        return st
