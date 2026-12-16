"""Honest iterative tool-using agents: repository tools, executor back-ends and the agent loop.

Used by
  * Pillar 2 Arm 2 - Savant 1.4 with rg / find_files / read_file (8 search turns, 64K context)
  * Pillar 3       - the shared coding-agent loop (Arms A/B/C differ ONLY in extra tools)

Executors
  * AnthropicExecutor   - Claude Sonnet via the official Anthropic SDK (native tool use)
  * JsonActionExecutor  - any OpenAI-compatible chat-completions model (SubQ Savant, OpenAI) using a
                          strict JSON-schema "action" protocol (one tool call per turn)
"""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from zerogrep.config import (
    DEFAULT_ANTHROPIC_EXECUTOR_MODEL,
    DEFAULT_OPENAI_EXECUTOR_MODEL,
    SAVANT_MODEL,
    SONNET_PRICE_CACHED_INPUT,
    SONNET_PRICE_INPUT,
    SONNET_PRICE_OUTPUT,
    Settings,
)
from zerogrep.tokens import TokenCounter

BOOKKEEPING, EXECUTION, RETRIEVAL = "BOOKKEEPING", "EXECUTION", "RETRIEVAL"
MAX_TOOL_OUTPUT_CHARS = 12_000


def tool_category(name: str) -> str:
    # ast_grep is a search over files like rg -> bookkeeping. symbol_map hands the model a ranked outline of the
    # repo (a repo map), so it is counted as retrieval like rag_search - which lowers the structural baseline's
    # read-call count rather than inflating it.
    if name in ("rg", "find_files", "read_file", "git_log", "ast_grep", "find_definition", "find_references"):
        return BOOKKEEPING
    if name in ("edit_file", "run_pytest"):
        return EXECUTION
    if name in ("rag_search", "symbol_map") or name.startswith("zerogrep_"):
        return RETRIEVAL
    return "-"


@dataclass
class ToolDef:
    name: str
    description: str
    properties: dict[str, Any]
    required: list[str]
    fn: Callable[[dict[str, Any]], str]

    def input_schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": self.properties, "required": self.required,
                "additionalProperties": False}


def _clip(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated {len(text) - limit} chars]"


# --------------------------------------------------------------------------------------
# Repository tools
# --------------------------------------------------------------------------------------
class RepoTools:
    def __init__(self, root: Path, extra_roots: dict[str, Path] | None = None, python: str | None = None,
                 pytest_timeout_s: int = 300) -> None:
        self.root = Path(root).resolve()
        self.extra = {k: Path(v).resolve() for k, v in (extra_roots or {}).items()}
        self.python = python or "python"
        self.pytest_timeout_s = pytest_timeout_s
        self.edits: list[dict[str, Any]] = []
        self._symbols: dict[str, tuple[float, list[tuple[int, int, str]]]] = {}
        self._nav: Any = None

    def _resolve(self, path: str) -> Path:
        rel = path.strip()
        while rel.startswith("./"):
            rel = rel[2:]
        rel = rel.lstrip("/")
        head, _, rest = rel.partition("/")
        bases = [(self.extra[head], rest)] if head in self.extra and rest else []
        bases.append((self.root, rel))
        for base, r in bases:
            p = (base / r).resolve()
            try:
                p.relative_to(base)
            except ValueError:
                continue
            if p.exists() or base is self.root:
                return p
        raise ValueError(f"path outside repository: {path}")

    def rg(self, a: dict[str, Any]) -> str:
        pattern = str(a.get("pattern", ""))
        if not pattern:
            return "error: empty pattern"
        sub = str(a.get("path") or "")
        target = self._resolve(sub) if sub else self.root
        rg = shutil.which("rg")
        cmd = ([rg, "-n", "--no-heading", "--max-count", "30", "--max-columns", "240", "-e", pattern, str(target)]
               if rg else ["grep", "-rnE", pattern, str(target)])
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, cwd=self.root).stdout
        except subprocess.TimeoutExpired:
            return "error: search timed out"
        out = out.replace(str(self.root) + "/", "")
        for name, base in self.extra.items():
            out = out.replace(str(base) + "/", f"{name}/")
        lines = out.splitlines()
        if not lines:
            return "no matches"
        return _clip("\n".join(lines[:150]) + (f"\n…{len(lines) - 150} more matches" if len(lines) > 150 else ""))

    def _all_files(self) -> list[str]:
        files = []
        for prefix, base in [("", self.root), *[(f"{k}/", v) for k, v in self.extra.items()]]:
            out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=base, capture_output=True,
                                 text=True).stdout
            files += [prefix + f for f in out.splitlines() if f]
        return files

    def find_files(self, a: dict[str, Any]) -> str:
        glob = str(a.get("glob") or a.get("pattern") or "*")
        hits = [f for f in self._all_files() if fnmatch.fnmatch(f, glob) or fnmatch.fnmatch(f.rsplit("/", 1)[-1], glob)]
        if not hits:
            return "no files"
        return _clip("\n".join(hits[:200]) + (f"\n…{len(hits) - 200} more" if len(hits) > 200 else ""))

    def read_file(self, a: dict[str, Any]) -> str:
        p = self._resolve(str(a.get("path", "")))
        if not p.is_file():
            return f"error: no such file {a.get('path')}"
        lines = p.read_text(errors="replace").split("\n")
        start = max(1, int(a.get("start_line") or 1))
        end = int(a.get("end_line") or 0) or start + 249
        end = min(len(lines), end, start + 399)
        body = "\n".join(f"{i}| {lines[i - 1]}" for i in range(start, end + 1))
        return _clip(f"{a.get('path')} (lines {start}-{end} of {len(lines)})\n{body}")

    def _rel(self, text: str) -> str:
        text = text.replace(str(self.root) + "/", "")
        for name, base in self.extra.items():
            text = text.replace(str(base) + "/", f"{name}/")
        return text

    def ast_grep(self, a: dict[str, Any]) -> str:
        """Structural search (ast-grep): match code by syntax tree, with $VAR / $$$ metavariables."""
        pattern = str(a.get("pattern", "")).strip()
        if not pattern:
            return "error: empty pattern"
        exe = shutil.which("ast-grep")
        if not exe:
            return "error: ast-grep is not installed"
        sub = str(a.get("path") or "")
        target = self._resolve(sub) if sub else self.root
        lang = str(a.get("lang") or "python")
        cmd = [exe, "run", "--pattern", pattern, "--lang", lang, "--json=stream", str(target)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, cwd=self.root)
        except subprocess.TimeoutExpired:
            return "error: ast-grep timed out"
        hits = []
        for raw in proc.stdout.splitlines():
            try:
                m = json.loads(raw)
            except json.JSONDecodeError:
                continue
            first, *more = str(m.get("lines", "")).split("\n")
            line = int(m.get("range", {}).get("start", {}).get("line", 0)) + 1
            hits.append(f"{self._rel(str(m.get('file', '')))}:{line}:{first[:240]}" + (" …" if more else ""))
        if not hits:
            err = proc.stderr.strip()
            return f"error: {self._rel(err)[:500]}" if err and proc.returncode not in (0, 1) else "no matches"
        return _clip("\n".join(hits[:150]) + (f"\n…{len(hits) - 150} more matches" if len(hits) > 150 else ""))

    def _outline(self, rel: str) -> list[tuple[int, int, str]]:
        """(line, depth, signature) for every class/def in a Python file, cached by mtime."""
        p = self._resolve(rel)
        mtime = p.stat().st_mtime
        hit = self._symbols.get(rel)
        if hit and hit[0] == mtime:
            return hit[1]
        out: list[tuple[int, int, str]] = []
        try:
            tree = ast.parse(p.read_text(errors="replace"))
        except (SyntaxError, ValueError):
            tree = None

        def walk(body: list[ast.stmt], depth: int) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    bases = ", ".join(ast.unparse(b) for b in node.bases)
                    out.append((node.lineno, depth, f"class {node.name}({bases})" if bases else f"class {node.name}"))
                    walk(node.body, depth + 1)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    sig = ast.unparse(node.args)
                    sig = sig if len(sig) <= 160 else sig[:157] + "..."
                    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
                    kw = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                    out.append((node.lineno, depth, f"{kw} {node.name}({sig}){ret}"))

        if tree is not None:
            walk(tree.body, 0)
        self._symbols[rel] = (mtime, out)
        return out

    def symbol_map(self, a: dict[str, Any]) -> str:
        """Repo map: classes and functions (signatures + line numbers) of the Python files under a path."""
        prefix = str(a.get("path") or "").strip().strip("/")
        query = str(a.get("query") or "").strip()
        try:
            rx = re.compile(query, re.I) if query else None
        except re.error as e:
            return f"error: bad query regex: {e}"
        files = [f for f in self._all_files() if f.endswith(".py") and (not prefix or f == prefix
                                                                         or f.startswith(prefix + "/"))]
        if not files:
            return f"no Python files under {prefix or '.'}"
        blocks: list[str] = []
        for f in sorted(files):
            syms = self._outline(f)
            if rx is not None:
                keep = set()
                for i, (_, depth, sig) in enumerate(syms):
                    if rx.search(sig.split("(", 1)[0].split()[-1]):  # the bare symbol name
                        keep.add(i)
                        for j in range(i - 1, -1, -1):  # enclosing classes, for context
                            if syms[j][1] < depth and syms[j][2].startswith("class "):
                                keep.add(j)
                                depth = syms[j][1]
                syms = [s for i, s in enumerate(syms) if i in keep]
            if syms:
                blocks.append(f + "\n" + "\n".join(f"{'  ' * (d + 1)}L{ln} {sig}" for ln, d, sig in syms))
        if not blocks:
            return "no matching symbols"
        body = "\n".join(blocks)
        if len(body) > MAX_TOOL_OUTPUT_CHARS:
            note = "\n…[map truncated: narrow it with a deeper path or a query regex]"
            return body[:MAX_TOOL_OUTPUT_CHARS - len(note)].rsplit("\n", 1)[0] + note
        return body

    def _jedi(self) -> Any:
        if self._nav is None:
            from benchmarks.code_intel import JediNav

            self._nav = JediNav(self.root, self.extra)
        return self._nav

    def find_definition(self, a: dict[str, Any]) -> str:
        """LSP-style workspace symbol lookup: where a class/function/method is defined."""
        return self._jedi().find_definition(a)

    def find_references(self, a: dict[str, Any]) -> str:
        """LSP-style find-references (jedi): every use of a symbol across the repository."""
        return self._jedi().find_references(a)

    def git_log(self, a: dict[str, Any]) -> str:
        args = ["git", "log", "--no-merges", f"-n{min(int(a.get('max_count') or 10), 30)}", "--date=short",
                "--format=%h %ad %s"]
        if a.get("grep"):
            args += [f"--grep={a['grep']}", "-i"]
        if a.get("path"):
            args += ["--", str(a["path"])]
        out = subprocess.run(args, cwd=self.root, capture_output=True, text=True).stdout
        return _clip(out or "no commits")

    def edit_file(self, a: dict[str, Any]) -> str:
        p = self._resolve(str(a.get("path", "")))
        try:
            p.relative_to(self.root)
        except ValueError:
            return f"error: {a.get('path')} is in a read-only dependency checkout; edit files of this repository only"
        old, new = str(a.get("old_string", "")), str(a.get("new_string", ""))
        if not p.exists():
            if old:
                return f"error: {a.get('path')} does not exist (use empty old_string to create it)"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(new)
            self.edits.append({"path": str(a.get("path")), "created": True})
            return f"created {a.get('path')}"
        text = p.read_text()
        if not old:
            return "error: old_string must be non-empty for existing files"
        n = text.count(old)
        if n == 0:
            return "error: old_string not found (it must match the file exactly, including indentation)"
        if n > 1:
            return f"error: old_string matches {n} times; include more context to make it unique"
        p.write_text(text.replace(old, new, 1))
        self.edits.append({"path": str(a.get("path"))})
        return f"edited {a.get('path')}"

    def run_pytest(self, a: dict[str, Any]) -> str:
        target = str(a.get("target") or "").strip()
        cmd = [self.python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "--no-header"]
        if target:
            cmd += target.split()
        try:
            proc = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=self.pytest_timeout_s,
                                  env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        except subprocess.TimeoutExpired:
            return "error: pytest timed out"
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return _clip(f"exit={proc.returncode}\n" + "\n".join(out.splitlines()[-80:]), 8000)

    def defs(self, names: list[str]) -> list[ToolDef]:
        s, i = {"type": "string"}, {"type": "integer"}
        table = {
            "rg": ToolDef("rg", "Search file contents with ripgrep (regex). Returns path:line:text matches.",
                          {"pattern": s, "path": s}, ["pattern", "path"], self.rg),
            "find_files": ToolDef("find_files", "List repository files matching a glob (e.g. '*routing*.py').",
                                  {"glob": s}, ["glob"], self.find_files),
            "read_file": ToolDef("read_file", "Read a file (line-numbered). Use start_line/end_line for ranges (max 400 lines).",
                                 {"path": s, "start_line": i, "end_line": i}, ["path", "start_line", "end_line"],
                                 self.read_file),
            "git_log": ToolDef("git_log", "Show recent commits (optionally for a path or matching a message grep).",
                               {"path": s, "grep": s, "max_count": i}, ["path", "grep", "max_count"], self.git_log),
            "edit_file": ToolDef("edit_file", "Replace one exact, unique occurrence of old_string with new_string in a file "
                                 "(empty old_string creates a new file).",
                                 {"path": s, "old_string": s, "new_string": s}, ["path", "old_string", "new_string"],
                                 self.edit_file),
            "run_pytest": ToolDef("run_pytest", "Run pytest (-x -q) on an optional target such as 'tests/test_x.py'.",
                                  {"target": s}, ["target"], self.run_pytest),
            "ast_grep": ToolDef("ast_grep", "Structural code search with ast-grep: match code by syntax, using $VAR for "
                                "one node and $$$ for many (e.g. 'def $F($$$ARGS): $$$BODY', "
                                "'$APP.include_router($$$)'). Returns path:line:text matches.",
                                {"pattern": s, "path": s}, ["pattern", "path"], self.ast_grep),
            "symbol_map": ToolDef("symbol_map", "Repo map: the classes and functions (signatures and line numbers) of "
                                  "every Python file under a path; an optional query regex keeps only matching names. "
                                  "Use it to see a package's structure in one call.",
                                  {"path": s, "query": s}, ["path", "query"], self.symbol_map),
            "find_definition": ToolDef("find_definition", "Go to definition (language-server style): where a class, "
                                       "function or method is defined, by name ('ClientSession' or "
                                       "'ClientSession.send_request'). Returns path:line: signature.",
                                       {"symbol": s}, ["symbol"], self.find_definition),
            "find_references": ToolDef("find_references", "Find references (language-server style, jedi): every place "
                                       "a class/function/method is used across the repository, resolved by name "
                                       "rather than text. Optional path picks the definition's file.",
                                       {"symbol": s, "path": s}, ["symbol", "path"], self.find_references),
        }
        return [table[n] for n in names]


# --------------------------------------------------------------------------------------
# Executors
# --------------------------------------------------------------------------------------
@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class ExecTurn:
    calls: list[ToolCall]
    text: str
    stop: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = 0.0
    error: str | None = None


class AnthropicExecutor:
    """Claude via the official Anthropic SDK, manual tool-use loop, prompt caching on."""

    provider = "anthropic"

    def __init__(self, model: str | None = None, effort: str = "medium", max_tokens: int = 16_000) -> None:
        import anthropic  # optional dependency: `uv sync --extra anthropic`

        self.client = anthropic.Anthropic()
        self.model = model or DEFAULT_ANTHROPIC_EXECUTOR_MODEL
        self.effort = effort
        self.max_tokens = max_tokens
        self.messages: list[dict[str, Any]] = []
        self.system = ""
        self.tools: list[dict[str, Any]] = []

    def start(self, system: str, user: str, tools: list[ToolDef]) -> None:
        self.system = system
        self.tools = [{"name": t.name, "description": t.description, "input_schema": t.input_schema(),
                       "strict": True} for t in tools]
        self.messages = [{"role": "user", "content": user}]

    def step(self) -> ExecTurn:
        resp = self.client.messages.create(
            model=self.model, max_tokens=self.max_tokens, system=self.system, tools=self.tools,
            messages=self.messages,
            extra_body={"cache_control": {"type": "ephemeral"}, "output_config": {"effort": self.effort}},
        )
        self.messages.append({"role": "assistant", "content": resp.content})
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        read = int(getattr(u, "cache_read_input_tokens", 0) or 0)
        write = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
        fresh = int(u.input_tokens or 0)
        total_in = fresh + read + write
        cost = (fresh * SONNET_PRICE_INPUT + write * SONNET_PRICE_INPUT * 1.25 + read * SONNET_PRICE_CACHED_INPUT
                + u.output_tokens * SONNET_PRICE_OUTPUT) / 1e6 if "sonnet" in self.model else None
        return ExecTurn(calls, text, resp.stop_reason or "", total_in, read, int(u.output_tokens or 0), cost,
                        error="refusal" if resp.stop_reason == "refusal" else None)

    def add_results(self, results: list[tuple[ToolCall, str, bool]]) -> None:
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": c.id, "content": out, "is_error": err} for c, out, err in results]})

    def nudge(self, text: str) -> None:
        if self.messages and self.messages[-1]["role"] == "user" and isinstance(self.messages[-1]["content"], list):
            self.messages[-1]["content"].append({"type": "text", "text": text})
        else:
            self.messages.append({"role": "user", "content": text})


class JsonActionExecutor:
    """OpenAI-compatible chat completions with a strict JSON 'action' schema (one tool call per turn).
    The conversation is append-only, so Savant's prefix cache serves earlier turns cheaply."""

    def __init__(self, provider: str = "subq", model: str | None = None, effort: str = "low",
                 max_tokens: int = 20_000, savant: Any = None) -> None:
        self.provider = provider
        self.effort = effort
        self.max_tokens = max_tokens
        self.messages: list[dict[str, Any]] = []
        self.tool_names: list[str] = []
        # Optional first-call rule: on turn 1 the action schema only allows these tools (later turns are free).
        self.first_tools: list[str] | None = None
        self._n = 0
        if provider == "subq":
            from zerogrep.clients.savant import SavantClient

            self.model = model or SAVANT_MODEL
            self.savant = savant or SavantClient(model=self.model)
        elif provider == "openai":
            self.model = model or DEFAULT_OPENAI_EXECUTOR_MODEL
            key = Settings.from_env().openai_api_key
            self.http = httpx.Client(base_url="https://api.openai.com/v1", timeout=600,
                                     headers={"Authorization": f"Bearer {key}"})
        else:
            raise ValueError(provider)

    def _allowed(self) -> list[str]:
        if self._n <= 1 and self.first_tools:
            first = [t for t in self.first_tools if t in self.tool_names]
            if first:
                return first
        return [*self.tool_names, "finish"]

    def _schema(self) -> tuple[str, dict[str, Any]]:
        return ("agent_action", {
            "type": "object",
            "properties": {
                "thought": {"type": "string", "description": "Brief reasoning for this step."},
                "tool": {"type": "string", "enum": self._allowed()},
                "args_json": {"type": "string", "description": "JSON object with the tool's arguments."},
            },
            "required": ["thought", "tool", "args_json"], "additionalProperties": False,
        })

    def start(self, system: str, user: str, tools: list[ToolDef], finish_schema_hint: str = "") -> None:
        self._n = 0
        self.tool_names = [t.name for t in tools if t.name != "finish"]
        lines = [f"- {t.name}({', '.join(t.properties)}): {t.description}" for t in tools if t.name != "finish"]
        finish = next((t for t in tools if t.name == "finish"), None)
        lines.append(f"- finish({', '.join(finish.properties) if finish else 'summary'}): "
                     f"{finish.description if finish else 'Stop when the task is complete.'}")
        sys_full = (f"{system}\n\n# Tools\nCall exactly one tool per turn by replying with JSON "
                    f'{{"thought", "tool", "args_json"}} where args_json is a JSON object string.\n' + "\n".join(lines))
        self.messages = [{"role": "system", "content": sys_full}, {"role": "user", "content": user}]

    def step(self) -> ExecTurn:
        self._n += 1
        if self.provider == "subq":
            res = self.savant.complete(self.messages, schema=self._schema(), reasoning_effort=self.effort,
                                       max_tokens=self.max_tokens, tag="executor")
            content, parsed = res.content or "", res.parsed or {}
            usage = (res.usage.prompt_tokens, res.usage.cached_tokens, res.usage.completion_tokens, res.cost_usd)
        else:
            name, schema = self._schema()
            r = self.http.post("/chat/completions", json={
                "model": self.model, "messages": self.messages,
                "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True,
                                                                           "schema": schema}}})
            r.raise_for_status()
            data = r.json()
            content = data["choices"][0]["message"].get("content") or "{}"
            parsed = json.loads(content)
            u = data.get("usage") or {}
            usage = (u.get("prompt_tokens", 0), (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                     u.get("completion_tokens", 0), None)
        self.messages.append({"role": "assistant", "content": content})
        tool = str(parsed.get("tool", "finish"))
        try:
            args = json.loads(parsed.get("args_json") or "{}")
            if not isinstance(args, dict):
                args = {"value": args}
        except json.JSONDecodeError as e:
            return ExecTurn([], parsed.get("thought", ""), "bad_args", *usage, error=f"args_json is not valid JSON: {e}")
        return ExecTurn([ToolCall(f"call_{self._n}", tool, args)], parsed.get("thought", ""), "tool_use", *usage)

    def add_results(self, results: list[tuple[ToolCall, str, bool]]) -> None:
        parts = []
        for c, out, err in results:
            flag = ' error="true"' if err else ""
            parts.append(f'<tool_result tool="{c.name}"{flag}>\n{out}\n</tool_result>')
        self.messages.append({"role": "user", "content": "\n".join(parts)})

    def nudge(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})


def first_call_rule(tools: list[str]) -> str:
    """The sentence added to the task text when an arm's first action is fixed to its own tools."""
    return (f"Your first action must be a call to {' or '.join(f'`{t}`' for t in tools)}; "
            "after that, use any tool.")


def make_executor(provider: str | None = None, model: str | None = None) -> Any:
    """Pick the Pillar-3 executor: Anthropic (Sonnet) > OpenAI > SubQ Savant, unless overridden."""
    s = Settings.from_env()
    provider = provider or s.executor_provider
    if not provider:
        provider = "anthropic" if s.anthropic_api_key else "openai" if s.openai_api_key else "subq"
    model = model or s.executor_model
    if provider == "anthropic":
        return AnthropicExecutor(model)
    return JsonActionExecutor(provider, model)


# --------------------------------------------------------------------------------------
# Agent loop
# --------------------------------------------------------------------------------------
@dataclass
class AgentResult:
    finished: bool
    finish_args: dict[str, Any] | None
    final_text: str
    turns: int
    events: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: int = 0
    by_category: dict[str, int] = field(default_factory=dict)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = 0.0
    wall_clock_s: float = 0.0
    error: str | None = None
    tool_output_tokens: int = 0


def _summ(name: str, args: dict[str, Any]) -> str:
    keys = ("pattern", "glob", "path", "target", "query", "task", "diff_or_plan", "symbol_or_question")
    parts = [f"{k}={str(args[k])[:80]!r}" for k in keys if args.get(k)]
    return f"{name}({', '.join(parts)})"


def run_agent(executor: Any, system: str, user: str, tools: list[ToolDef], *, max_turns: int = 30,
              context_budget_tokens: int | None = None, on_event: Callable[[dict[str, Any]], None] | None = None,
              extra_cost: Callable[[], float] | None = None, counter: TokenCounter | None = None,
              finish_guard: Callable[[dict[str, Any]], str | None] | None = None) -> AgentResult:
    counter = counter or TokenCounter()
    t0 = time.perf_counter()
    executor.start(system, user, tools)
    by_name = {t.name: t for t in tools}
    res = AgentResult(False, None, "", 0, cost_usd=0.0)

    def emit(**ev: Any) -> None:
        ev["t"] = round(time.perf_counter() - t0, 3)
        cost = (res.cost_usd or 0.0) + (extra_cost() if extra_cost else 0.0)
        ev["cost_usd_cum"] = round(cost, 6)
        res.events.append(ev)
        if on_event:
            on_event(ev)

    forced = False
    while res.turns < max_turns:
        res.turns += 1
        try:
            turn = executor.step()
        except Exception as e:  # executor/API failure ends the run, recorded honestly
            res.error = f"{type(e).__name__}: {e}"[:500]
            emit(turn=res.turns, type="error", tool="-", category="-", summary=res.error)
            break
        res.input_tokens += turn.input_tokens
        res.cached_input_tokens += turn.cached_input_tokens
        res.output_tokens += turn.output_tokens
        if turn.cost_usd is None:
            res.cost_usd = None
        elif res.cost_usd is not None:
            res.cost_usd += turn.cost_usd
        if turn.text:
            emit(turn=res.turns, type="assistant", tool="-", category="-", summary=turn.text[:300])
        if turn.error == "refusal":
            res.error = "executor refusal"
            break
        if turn.error:
            executor.nudge(f"Error: {turn.error}. Reply again with valid JSON.")
            continue
        if not turn.calls:
            res.final_text = turn.text
            res.finished = turn.stop in ("end_turn", "stop")
            break
        results = []
        done = False
        for call in turn.calls:
            if call.name == "finish":
                if finish_guard is not None and res.turns < max_turns - 1:
                    try:
                        guard_out = finish_guard(call.args)
                    except Exception as e:  # guard failure must never crash an otherwise finished run
                        emit(turn=res.turns, type="tool_result", tool="zerogrep_verify_change",
                             category=RETRIEVAL, summary=f"guard skipped ({type(e).__name__}: {e})"[:200])
                        guard_out = None
                    if guard_out is not None:
                        verdict_status, critique = guard_out
                        res.tool_calls += 1
                        res.by_category[RETRIEVAL] = res.by_category.get(RETRIEVAL, 0) + 1
                        emit(turn=res.turns, type="tool_call", tool="zerogrep_verify_change",
                             category=RETRIEVAL, summary=f"zerogrep_verify_change() [pre-finish guard -> {verdict_status}]")
                        if critique:
                            res.tool_output_tokens += counter.count(critique)
                            emit(turn=res.turns, type="tool_result", tool="zerogrep_verify_change",
                                 category=RETRIEVAL, summary=critique[:240])
                            results.append((call, critique, False))
                            continue
                        emit(turn=res.turns, type="tool_result", tool="zerogrep_verify_change",
                             category=RETRIEVAL, summary=f"verdict={verdict_status} (accepted finish)")
                res.finished, res.finish_args, done = True, call.args, True
                emit(turn=res.turns, type="final", tool="finish", category="-", summary=json.dumps(call.args)[:300])
                results.append((call, "ok", False))
                continue
            cat = tool_category(call.name)
            res.tool_calls += 1
            res.by_category[cat] = res.by_category.get(cat, 0) + 1
            emit(turn=res.turns, type="tool_call", tool=call.name, category=cat, summary=_summ(call.name, call.args))
            tool = by_name.get(call.name)
            try:
                out = tool.fn(call.args) if tool else f"error: unknown tool {call.name}"
                err = out.startswith("error")
            except Exception as e:
                out, err = f"error: {type(e).__name__}: {e}", True
            res.tool_output_tokens += counter.count(out)
            extra: dict[str, Any] = {}
            m = re.search(r"cache hit ([\d.]+)%", out)
            if m:
                extra["cache_hit_pct"] = float(m.group(1))
            emit(turn=res.turns, type="tool_result", tool=call.name, category=cat, summary=out[:240], **extra)
            results.append((call, out, err))
        if done:
            break
        executor.add_results(results)
        if context_budget_tokens and res.tool_output_tokens > context_budget_tokens and not forced:
            forced = True
            executor.nudge("Context budget exhausted: call `finish` now with your best answer.")
        elif res.turns == max_turns - 1 and not forced:
            forced = True
            executor.nudge("Last turn: call `finish` now with your best answer.")
    res.wall_clock_s = round(time.perf_counter() - t0, 3)
    return res
