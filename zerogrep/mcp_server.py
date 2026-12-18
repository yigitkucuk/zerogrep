"""Stdio MCP server exposing ZeroGrep to Claude Code, Cursor, OpenCode, Codex or any MCP client.

Tools:
    zerogrep_smart_query        routed: ast-grep / rg locally, locate or sweep via Snap, Repo-RAM otherwise
    zerogrep_surgical_brief     minimal edit set (files, lines, symbols, callers, tests, history)
    zerogrep_verify_change      fast FocusPack pre-finish diff check (over-reach, parity gaps, related tests)
    zerogrep_blast_radius       everything a diff / refactor plan will affect or break
    zerogrep_check_invariants   negative-space check against codebase-wide conventions
    zerogrep_git_archaeology    why the code is the way it is (git history x live source)
    zerogrep_cache_status       prefix SHA, delta rev, cache hit rate, cost, savings
    zerogrep_locate             v0.2: which files a task touches (Snap sweeps every file; optional --precise Savant rerank)
    zerogrep_sweep              v0.2: every function a rule flags (Snap judges every function; optional --confirm Savant pass)
    zerogrep_review_pr          v0.4: whole-repo multi-roll PR/diff review (shared Repo-RAM cache + Bugbot diff shuffle)
    zerogrep_audit_security     v0.4: whole-repo attacker-reachable source-to-sink security audit
    zerogrep_spans              v0.4: exact grounded line spans for a task across located or explicit files
    zerogrep_triage_commits     v0.4: silent security commit triage (Snap 1.3 -> joint comparative Savant 4M)
    zerogrep_hunt_bugs          v0.4: autonomous zero-hint whole-repo bug hunt (read-only diffs, optional test gate)
    zerogrep_warm               v0.4: pre-warm Savant 1.4 prefix cache with the canonical base snapshot
    zerogrep_compact            v0.4: fold append-only delta tail into a fresh canonical base snapshot
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import anyio

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # pragma: no cover - mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]

from zerogrep.tools.primitives import ZeroGrepEngine

INSTRUCTIONS = """ZeroGrep holds the ENTIRE repository (source, tests, docs, git history and sibling repos) in a warm,
prefix-cached SubQ Savant 1.4 context. Call it BEFORE grepping or reading files one by one:
- zerogrep_surgical_brief: start of any non-trivial task -> exact files/lines/symbols/tests to touch.
- zerogrep_verify_change: before finishing -> fast FocusPack check of your live git diff for over-reach, parity gaps, and related tests.
- zerogrep_blast_radius: before committing a diff or refactor -> callers/contracts/tests that break.
- zerogrep_check_invariants: before finishing new code -> conventions your change omits.
- zerogrep_git_archaeology: when code looks odd -> the commits/bug-fixes that shaped it.
- zerogrep_smart_query: unsure? it picks the cheapest tool that can answer: a backticked ast-grep pattern
  (`isinstance($X, str)`) runs locally, a literal lookup goes to local rg, "which files" goes to locate,
  "every function that ..." goes to sweep, and everything else gets the whole-repository brief.
- zerogrep_locate: "which files do I have to touch?" -> every file scored in seconds, no warm-up needed.
- zerogrep_sweep: "which functions do X / break rule Y?" -> every function judged, none skipped. Use it
  for audits, migrations and conventions, where grep has no keyword to search for.
- zerogrep_review_pr: whole-repo, multi-roll review of a PR or working-tree diff (bugs, security, races, broken contracts).
- zerogrep_audit_security: whole-repo attacker-reachable source-to-sink vulnerability audit (one flow per finding).
- zerogrep_spans: exact Gate-1-verified line spans and symbols for a task (auto-locates files when omitted).
- zerogrep_triage_commits: scan recent git commits (e.g. `HEAD~100`) for silent, unannounced high-severity security fixes (patchless window).
- zerogrep_hunt_bugs: autonomous zero-hint whole-repo bug hunt reading 100% of source and returning verified minimal diffs (read-only by default).
- zerogrep_warm / zerogrep_compact: pre-warm or compact the prefix-cached Repo-RAM snapshot.
Repo-RAM brief citations are verified against disk (Gate 1) and Snap 1.3-adjudicated (Gate 2); `verify_change`,
`review_pr`, `audit_security`, `triage_commits`, `hunt_bugs`, and `spans` run Gate 1 disk verification."""

_EFFORTS = ("low", "high", "max")
SWEEP_REPLY_MAX_CHARS = 120_000


def _effort(effort: str, default: str = "high") -> str:
    return effort if effort in _EFFORTS else default


def tokens_read(result: Any) -> int:
    """Repository tokens the models read to produce an answer (0 for local-only lookups)."""
    inner = getattr(result, "result", result)  # a routed answer wraps the tool's own result
    if hasattr(inner, "sweep"):  # RuleSweep
        return int(inner.sweep.usage.input_tokens + inner.confirm_tokens)
    if hasattr(inner, "snap") and hasattr(inner, "savant"):  # LocateResult
        return int(inner.snap.input_tokens + (inner.savant.get("prompt_tokens") or 0))
    if hasattr(inner, "snap_tokens") and getattr(inner, "usage", None) is not None:  # TriageResult
        return int(getattr(inner, "snap_tokens", 0) + getattr(inner.usage, "prompt_tokens", 0))
    usage = getattr(inner, "usage", None)
    if isinstance(usage, dict) and usage.get("prompt_tokens"):
        return int(usage["prompt_tokens"])
    if usage is not None and getattr(usage, "prompt_tokens", 0):  # OmniscientBrief / AuditResult / HuntResult
        return int(usage.prompt_tokens)
    return 0


def with_context_note(result: Any, text: str) -> str:
    """Append what the answer kept out of the calling agent's context: tokens read, cache hit %,
    compression ratio, and compaction warning when the delta tail grows large."""
    read = tokens_read(result)
    if read <= 0:
        return text
    returned = max(1, len(text) // 4)
    ratio = read / returned
    inner = getattr(result, "result", result)
    usage = getattr(inner, "usage", None)
    cached = 0
    if isinstance(usage, dict):
        cached = int(usage.get("cached_tokens") or 0)
    elif usage is not None:
        cached = int(getattr(usage, "cached_tokens", 0) or 0)
    cache_part = f" ({(100.0 * cached / read):.1f}% cached)" if cached > 0 else ""
    cost = getattr(inner, "cost_usd", None)
    if cost is None and usage is not None:
        cost = usage.get("cost_usd") if isinstance(usage, dict) else getattr(usage, "cost_usd", None)
    cost_part = f" · ${float(cost):.4f}" if isinstance(cost, (int, float)) and cost > 0 else ""
    cache_meta = getattr(inner, "cache", None) or {}
    compact_part = " · ⚠️ delta tail large — call `zerogrep_compact`" if cache_meta.get("needs_compaction") else ""
    return (
        f"{text.rstrip()}\n\n_Context: read {read:,} repository tokens{cache_part} → "
        f"about {returned:,} tokens ({ratio:,.0f}× compression){cost_part}{compact_part}._\n"
    )


def create_server(engine: ZeroGrepEngine) -> Any:
    server = _Server("zerogrep", instructions=INSTRUCTIONS)
    listed: set[str] = set()  # functions the sweeps of this session have named so far (one server = one session)
    listed_lock = threading.Lock()

    async def _run(fn, *args: Any) -> str:
        try:
            brief = await anyio.to_thread.run_sync(fn, *args)
        except Exception as e:  # surface errors to the agent instead of crashing the server
            return f"ZeroGrep error: {type(e).__name__}: {e}"
        return with_context_note(brief, brief.to_markdown())

    @server.tool()
    async def zerogrep_smart_query(task: str, effort: str = "low") -> str:
        """Answer a repository question with the cheapest tool that can. A backticked ast-grep pattern
        (with $METAVARIABLES) runs locally with no model call. Otherwise Snap 1.3 picks: local ripgrep for
        a literal lookup, `locate` for "which files does this change touch", `sweep` for "every function
        that ...", and warm Savant Repo-RAM for architecture, impact and history."""
        from zerogrep.tools.primitives import ROUTED_REPLY_MAX_CHARS
        from zerogrep.tools.sweep import RuleSweep

        try:
            res = await anyio.to_thread.run_sync(engine.smart_query, task, _effort(effort, "low"))
        except Exception as e:
            return f"ZeroGrep error: {type(e).__name__}: {e}"
        inner = getattr(res, "result", None)
        if isinstance(inner, RuleSweep):
            conf = f" (p={res.route.confidence:.2f})" if res.route.confidence is not None else ""
            why = f" - {res.route.reason}" if "->" in (res.route.reason or "") else ""
            with listed_lock:
                body = inner.to_markdown(task, set(listed))
                listed.update(inner.keys())
            if len(body) > ROUTED_REPLY_MAX_CHARS:
                kept = body[:ROUTED_REPLY_MAX_CHARS].rsplit("\n", 1)[0]
                left = body.count("\n") - kept.count("\n")
                body = (f"{kept}\n\n_Reply cut at {ROUTED_REPLY_MAX_CHARS:,} characters: {left} more lines not shown. "
                        "Call `zerogrep_sweep` directly, or narrow the question, for the full answer._")
            return with_context_note(res, f"_route: {res.route.route}{conf}{why}_\n\n{body}")
        return with_context_note(res, res.to_markdown())

    @server.tool()
    async def zerogrep_surgical_brief(task: str, effort: str = "low") -> str:
        """Compile the minimal set of files, line ranges, symbols, implicit callers, related tests and
        historical git constraints needed to solve `task` in 1-2 edits. Use at the start of any task."""
        return await _run(engine.surgical_brief, task, _effort(effort, "low"))

    @server.tool()
    async def zerogrep_verify_change(task: str = "", effort: str = "low") -> str:
        """Fast FocusPack pre-finish check of your current `git diff` against `task` (zero arguments
        needed after `zerogrep_surgical_brief`). Catches out-of-scope over-reach, sibling parity gaps,
        and existing tests to run before finishing."""
        return await _run(engine.verify_change, task, "", _effort(effort, "low"))

    @server.tool()
    async def zerogrep_blast_radius(diff_or_plan: str = "", effort: str = "") -> str:
        """Given a unified diff or refactor plan (defaults to current `git diff HEAD` + untracked files),
        trace every affected caller, cross-module/cross-repo contract, schema, config, doc and test -
        including dependencies that share no keywords. Defaults to `high` reasoning effort."""
        return await _run(engine.blast_radius, diff_or_plan, _effort(effort, "high"))

    @server.tool()
    async def zerogrep_check_invariants(diff_or_plan: str = "", effort: str = "") -> str:
        """Negative-space check: find unwritten conventions enforced across the codebase (auth, error
        wrapping, validation, headers, locking, naming...) that the change omits or violates, with 2+
        verified exemplars each (defaults to current `git diff HEAD` + untracked files). Defaults to `high`."""
        return await _run(engine.check_invariants, diff_or_plan, _effort(effort, "high"))

    @server.tool()
    async def zerogrep_git_archaeology(symbol_or_question: str, effort: str = "") -> str:
        """Explain why code is written the way it is by joining git history with live source and tests:
        originating commits, bug fixes/workarounds, and regressions a naive refactor would reintroduce.
        Defaults to `high` reasoning effort."""
        return await _run(engine.git_archaeology, symbol_or_question, _effort(effort, "high"))

    @server.tool()
    async def zerogrep_locate(task: str, deep: bool = True, max_files: int = 0,
                              precise: bool = False, hydrate: bool = False) -> str:
        """Name the files a task or change request touches. SubQ Snap 1.3 scores EVERY file of the working
        tree (outline sweep, full-text multi-lens `noul`, outline listwise `choice` rerank, plus Stage 1b
        full-text 384K listwise `choice` rerank over the top 16 files); with deep=true one focused Savant
        read confirms. Seconds, about two cents, works on a cold repository. deep=false skips Savant entirely.
        The default answer favours recall (at least the four leading files); max_files=1 or 2 keeps only
        the best-ranked files, for when you want the one place to start reading. precise=true reranks up to
        16 best-ranked files in full with `k=7` parallel-voted Savant 1.4 reads (`savant_first` order,
        `edit_context` set: slower, tens of seconds; use when a wrong file costs more than a missed one).
        hydrate=true adds one fast Snap pass over functions inside the top located files and attaches verbatim
        disk-hydrated function bodies and related tests."""
        return await _run(engine.locate, task, deep, "low", max(0, int(max_files)), bool(precise), bool(hydrate))

    @server.tool()
    async def zerogrep_sweep(rule: str, under: str = "", confirm: bool = False) -> str:
        """Exhaustive audit: list every function the natural-language `rule` flags (e.g. "catches Exception
        and neither re-raises nor logs it"). SubQ Snap 1.3 is asked about EVERY function - optionally only
        below the path prefix `under` - in a few seconds. confirm=true adds a slower Savant re-read of the
        flagged functions for precision. Use for questions grep cannot phrase: "which functions ...",
        "is there any place that ...", "does every handler ...".
        One call already judges every function, so a reworded rule re-reads the whole tree: put everything
        you want flagged into one rule. The answer also lists the near misses, scored just under the
        reporting line; read those before sweeping again. A follow-up sweep says which functions are new."""
        def run() -> Any:
            return engine.sweep(rule, confirm, "low", under)
        try:
            res = await anyio.to_thread.run_sync(run)
        except Exception as e:
            return f"ZeroGrep error: {type(e).__name__}: {e}"
        with listed_lock:
            text = res.to_markdown(rule, set(listed))
            listed.update(res.keys())
        if len(text) > SWEEP_REPLY_MAX_CHARS:
            kept = text[:SWEEP_REPLY_MAX_CHARS].rsplit("\n", 1)[0]
            left = text.count("\n") - kept.count("\n")
            text = f"{kept}\n\n_Reply truncated at {SWEEP_REPLY_MAX_CHARS:,} characters ({left} lines omitted); pass `under=` to narrow._"
        return with_context_note(res, text)

    @server.tool()
    async def zerogrep_review_pr(diff: str = "", base_ref: str = "HEAD", samples: int = 3,
                                 effort: str = "low", verify: bool = True, min_confidence: str = "medium",
                                 shuffle_diff: bool = False, exhaustive: bool = False,
                                 batch_files: int = 4, residual_pass: bool = False,
                                 propagate_siblings: bool = True) -> str:
        """Whole-repo multi-roll code review of a unified diff (or current working-tree diff + untracked files
        against `base_ref`). Shares the warm Repo-RAM prefix (`<repository>` first, `<pr_diff>` tail), runs
        multi-roll review + vote-annotated adversarial verification, and grounds paths/lines to disk.
        Pass `shuffle_diff=true` to randomize file order per roll (positional-bias defense),
        `exhaustive=true` for Dual-Scale Repo-RAM review (warms prefix with Macro whole-PR pass, then fans out
        focused `<=batch_files` micro batches over the exact same ~99.9%-cached repo prefix with zero file
        drops, per-batch diff injection for `>600K`-char diffs, and chunked verify), or `residual_pass=true`
        to append a cached Macro cross-repo & negative-conditioned second-look pass over already-reported findings.
        With `propagate_siblings=true` (default), runs one fast Snap 1.3 pass (0 Savant calls) to propagate
        verified `critical`/`high`/`medium` findings across repeated-basename sibling files (`>=3` in the diff)."""
        from zerogrep.tools.audit import review_pr

        def run() -> Any:
            return review_pr(engine, diff=diff, base_ref=base_ref, samples=samples,
                             effort=_effort(effort, "low"), verify=bool(verify),
                             min_confidence=min_confidence, shuffle_diff=bool(shuffle_diff),
                             exhaustive=bool(exhaustive), batch_files=max(1, int(batch_files)),
                             residual_pass=bool(residual_pass), propagate_siblings=bool(propagate_siblings))

        return await _run(run)

    @server.tool()
    async def zerogrep_audit_security(under: str = "", samples: int = 3, effort: str = "high",
                                      verify: bool = True, min_confidence: str = "medium") -> str:
        """Whole-repo attacker-reachable security vulnerability audit (or scoped under `under`). Packs
        numbered source files into Savant 1.4, runs staggered prefix-cached source-to-sink passes +
        adversarial verification, emitting one distinct (source -> intermediate -> sink) flow per finding."""
        from zerogrep.tools.audit import audit_security

        def run() -> Any:
            return audit_security(engine, under=under, samples=samples, effort=_effort(effort, "high"),
                                  verify=bool(verify), min_confidence=min_confidence)

        return await _run(run)

    @server.tool()
    async def zerogrep_spans(task: str, files: str = "", effort: str = "low", samples: int = 3,
                             skim: bool = True) -> str:
        """Extract exact Gate-1-verified line spans relevant to `task`. Pass comma-separated `files` to
        restrict, or leave empty to auto-locate files via `zerogrep_locate --precise` first. With
        `skim=true` (default), runs one fast Snap 1.3 ordinal necessity pass (`ord>=1.2`, ~$0.001) to
        prune peripheral spans while preserving the top span."""
        from zerogrep.tools.audit import extract_repo_spans

        file_list = [f.strip() for f in files.split(",") if f.strip()] if files else None
        try:
            payload, md = await anyio.to_thread.run_sync(
                lambda: extract_repo_spans(engine, task, files=file_list, effort=_effort(effort, "low"),
                                           samples=samples, skim=bool(skim))
            )
            return with_context_note(type("_SpanRes", (), payload)(), md)
        except Exception as e:
            return f"ZeroGrep error: {type(e).__name__}: {e}"

    @server.tool()
    async def zerogrep_triage_commits(since: str = "HEAD~100", commits: str = "", max_commits: int = 200,
                                      max_candidates: int = 16, samples: int = 3, min_votes: int = 2,
                                      min_score: float = 6.5) -> str:
        """Scan recent git commits (primary + extra repos) for silent, unannounced high-severity security
        fixes (CVSS >= 7.0) during the patchless window. Stage 1 uses Snap 1.3 (2-lens sweep); Stage 2 packs
        the top candidates' diffs + full parent-commit source files + callers SIDE BY SIDE into Savant 1.4
        for comparative consensus verification."""
        from zerogrep.tools.triage import triage_commits

        clist = [c.strip() for c in commits.split(",") if c.strip()] if commits else None
        return await _run(
            lambda: triage_commits(
                engine, commits=clist, since=since, max_commits=max(1, int(max_commits)),
                max_candidates=max(1, min(32, int(max_candidates))), samples=max(1, min(8, int(samples))),
                min_votes=max(1, int(min_votes)), min_score=float(min_score),
            )
        )

    @server.tool()
    async def zerogrep_hunt_bugs(under: str = "", effort: str = "low", max_shards: int = 2,
                                 min_confidence: str = "medium", max_risk: str = "medium",
                                 sibling_pass: bool = False, test_cmd: str = "", apply: bool = False) -> str:
        """Autonomous zero-hint whole-repository bug hunt reading 100% of production source (in <=1.35M-tok
        prefix-cached shards). Finds bugs violating in-repo docs, docstrings, type annotations, named
        standards, symmetric-sibling asymmetries (e.g. encode/decode, add/sub, get/set), or crashes/hangs.
        Read-only by default (returns verified minimal unified diffs); pass `test_cmd` to bisect out any
        patch that introduces a regression in a temp copy."""
        from zerogrep.tools.bug_sweep import hunt_bugs

        return await _run(
            lambda: hunt_bugs(
                engine, under=under, effort=_effort(effort, "low"), max_shards=max(1, int(max_shards)),
                min_confidence=min_confidence, max_risk=max_risk, sibling_pass=bool(sibling_pass),
                test_cmd=test_cmd, apply=bool(apply),
            )
        )

    @server.tool()
    async def zerogrep_warm(effort: str = "low") -> str:
        """Pre-warm Savant 1.4's server-side prefix cache with the canonical base snapshot so subsequent
        tool calls hit ~99% cache ($0.01/1M instead of $0.10/1M)."""
        try:
            res = await anyio.to_thread.run_sync(engine.warm, _effort(effort, "low"))
            st = await anyio.to_thread.run_sync(engine.cache_status)
            return json.dumps({
                "warmed": True,
                "prompt_tokens": res.usage.prompt_tokens,
                "cached_tokens": res.usage.cached_tokens,
                "cost_usd": round(float(res.cost_usd), 6),
                "latency_s": round(float(res.latency_s), 2),
                "base_sha256": st.get("base_sha256"),
                "base_tokens": st.get("base_tokens"),
            }, indent=2)
        except Exception as e:
            return f"ZeroGrep error: {type(e).__name__}: {e}"

    @server.tool()
    async def zerogrep_compact() -> str:
        """Fold the append-only delta tail into a fresh canonical base snapshot when many files have changed."""
        try:
            st = await anyio.to_thread.run_sync(engine.compact)
            return json.dumps(st, indent=2, sort_keys=True, default=str)
        except Exception as e:
            return f"ZeroGrep error: {type(e).__name__}: {e}"

    if hasattr(server, "resource"):
        @server.resource("zerogrep://status")
        async def _res_status() -> str:
            return json.dumps(await anyio.to_thread.run_sync(engine.cache_status), indent=2, default=str)

        @server.resource("zerogrep://manifest")
        async def _res_manifest() -> str:
            def _get() -> dict[str, Any]:
                sess = engine._session
                m = getattr(sess, "manifest", None) if sess is not None else None
                return m.model_dump() if m is not None else {"initialized": False, "repo": str(engine.root)}
            return json.dumps(await anyio.to_thread.run_sync(_get), indent=2, default=str)

    @server.tool()
    async def zerogrep_cache_status() -> str:
        """Live Repo-RAM status: base_sha256, base_tokens, delta_rev, delta_tokens, session cache hit
        rate, session cost and estimated savings versus uncached long-context calls."""
        try:
            status = await anyio.to_thread.run_sync(engine.cache_status)
        except Exception as e:
            return f"ZeroGrep error: {type(e).__name__}: {e}"
        return json.dumps(status, indent=2, sort_keys=True, default=str)

    return server


def serve(root: Path, extra_repos: dict[str, Path] | None = None) -> None:
    engine = ZeroGrepEngine(root, extra_repos, stream=True)
    create_server(engine).run("stdio")
