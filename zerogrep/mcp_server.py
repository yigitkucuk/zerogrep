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
"""

from __future__ import annotations

import json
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
Every returned file:line citation is verified against disk (Gate 1) and Snap 1.3-adjudicated (Gate 2)."""

_EFFORTS = ("low", "high", "max")


def _effort(effort: str) -> str:
    return effort if effort in _EFFORTS else "high"


def tokens_read(result: Any) -> int:
    """Repository tokens the models read to produce a `locate` or `sweep` answer (0 for anything else)."""
    inner = getattr(result, "result", result)  # a routed answer wraps the tool's own result
    if hasattr(inner, "sweep"):  # RuleSweep
        return int(inner.sweep.usage.input_tokens + inner.confirm_tokens)
    if hasattr(inner, "snap") and hasattr(inner, "savant"):  # LocateResult
        return int(inner.snap.input_tokens + (inner.savant.get("prompt_tokens") or 0))
    return 0


def with_context_note(result: Any, text: str) -> str:
    """Append what the answer kept out of the calling agent's context: tokens read against tokens returned.
    The returned size is an estimate (4 characters per token); the tokens read are the API's own counts."""
    read = tokens_read(result)
    if read <= 0:
        return text
    return (f"{text.rstrip()}\n\n_Context: the models read {read:,} repository tokens for this answer; "
            f"the answer is about {max(1, len(text) // 4):,} tokens._\n")


def create_server(engine: ZeroGrepEngine) -> Any:
    server = _Server("zerogrep", instructions=INSTRUCTIONS)
    listed: set[str] = set()  # functions the sweeps of this session have named so far (one server = one session)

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
        return await _run(engine.smart_query, task, _effort(effort))

    @server.tool()
    async def zerogrep_surgical_brief(task: str, effort: str = "low") -> str:
        """Compile the minimal set of files, line ranges, symbols, implicit callers, related tests and
        historical git constraints needed to solve `task` in 1-2 edits. Use at the start of any task."""
        return await _run(engine.surgical_brief, task, _effort(effort))

    @server.tool()
    async def zerogrep_verify_change(task: str = "", effort: str = "low") -> str:
        """Fast FocusPack pre-finish check of your current `git diff` against `task` (zero arguments
        needed after `zerogrep_surgical_brief`). Catches out-of-scope over-reach, sibling parity gaps,
        and existing tests to run before finishing."""
        return await _run(engine.verify_change, task, "", _effort(effort))

    @server.tool()
    async def zerogrep_blast_radius(diff_or_plan: str, effort: str = "high") -> str:
        """Given a unified diff or refactor plan, trace every affected caller, cross-module/cross-repo
        contract, schema, config, doc and test - including dependencies that share no keywords."""
        return await _run(engine.blast_radius, diff_or_plan, _effort(effort))

    @server.tool()
    async def zerogrep_check_invariants(diff_or_plan: str, effort: str = "high") -> str:
        """Negative-space check: find unwritten conventions enforced across the codebase (auth, error
        wrapping, validation, headers, locking, naming...) that the change omits or violates, with 2+
        verified exemplars each."""
        return await _run(engine.check_invariants, diff_or_plan, _effort(effort))

    @server.tool()
    async def zerogrep_git_archaeology(symbol_or_question: str, effort: str = "high") -> str:
        """Explain why code is written the way it is by joining git history with live source and tests:
        originating commits, bug fixes/workarounds, and regressions a naive refactor would reintroduce."""
        return await _run(engine.git_archaeology, symbol_or_question, _effort(effort))

    @server.tool()
    async def zerogrep_locate(task: str, deep: bool = True, max_files: int = 0, precise: bool = False) -> str:
        """Name the files a task or change request touches. SubQ Snap 1.3 scores EVERY file of the working
        tree (outline first, then the top candidates in full); with deep=true one focused Savant read
        confirms. Seconds, about a cent, works on a cold repository. deep=false skips Savant entirely.
        The default answer favours recall (at least the four leading files); max_files=1 or 2 keeps only
        the best-ranked files, for when you want the one place to start reading. precise=true returns
        fewer, surer files: one Savant read of the ten best-ranked files in full keeps only those the
        change edits or needs as context (slower: tens of seconds; use it when a wrong file costs more
        than a missed one)."""
        return await _run(engine.locate, task, deep, "low", max(0, int(max_files)), bool(precise))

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
        text = res.to_markdown(rule, listed)
        listed.update(res.keys())
        return with_context_note(res, text)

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
    engine = ZeroGrepEngine(root, extra_repos)
    create_server(engine).run("stdio")
