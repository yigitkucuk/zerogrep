"""`zerogrep` command-line interface."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table

from zerogrep import __version__
from zerogrep.config import DEFAULT_MAX_COMMITS, STATE_DIR_NAME, Settings

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="ZeroGrep - KV-stable, prefix-cached Repo RAM for coding agents (SubQ Savant 1.4 + Snap 1.3).")
console = Console(stderr=True)
out = Console()

RootOpt = typer.Option(Path("."), "--root", "-r", help="Repository root.", exists=True, file_okay=False)
ExtraOpt = typer.Option(None, "--extra-repo", "-x",
                        help="Sibling repo to pack in T5 (PATH or NAME=PATH). Repeatable.")
EffortOpt = typer.Option("high", "--effort", "-e", help="Savant reasoning_effort: low | high | max.")
JsonOpt = typer.Option(False, "--json", help="Print machine-readable JSON.")


def _extras(values: list[str] | None) -> dict[str, Path]:
    out_: dict[str, Path] = {}
    for v in values or []:
        name, sep, path = v.partition("=")
        p = Path(path if sep else name).expanduser().resolve()
        out_[name if sep else p.name] = p
    return out_


def _engine(root: Path, extra: list[str] | None, stream: bool = True):
    from zerogrep.tools.primitives import ZeroGrepEngine

    return ZeroGrepEngine(root, _extras(extra), stream=stream)


def _require_key(root: Path | None = None) -> None:
    if not Settings.from_env(root).has_subq:
        console.print("[red]SUBQ_API_KEY is not set.[/red] Export it or add it to .env (see .env.example).")
        raise typer.Exit(2)


def _print_brief(brief, as_json: bool) -> None:
    if as_json:
        out.print_json(brief.model_dump_json())
    else:
        out.print(Markdown(brief.to_markdown()))


def _read_change(arg: str | None, diff_file: Path | None, root: Path) -> str:
    if diff_file:
        return diff_file.read_text(encoding="utf-8")
    if arg:
        return arg
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data
    try:
        proc = subprocess.run(["git", "diff", "HEAD"], cwd=root, capture_output=True, text=True, errors="replace")
    except OSError:
        console.print("[red]`git` is not available and no change was given.[/red]")
        raise typer.Exit(2) from None
    diff = proc.stdout if proc.returncode == 0 else ""
    if proc.returncode != 0:
        in_repo = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root, capture_output=True, text=True)
        if in_repo.returncode != 0:
            console.print("[red]Not a git repository and no change was given.[/red]")
            raise typer.Exit(2)
        parts = []
        for args in (["git", "diff", "--cached"], ["git", "diff"]):
            p = subprocess.run(args, cwd=root, capture_output=True, text=True, errors="replace")
            if p.returncode == 0 and p.stdout.strip():
                parts.append(p.stdout)
        diff = "\n".join(parts)
    if not diff.strip():
        console.print("[red]No change given and `git diff HEAD` is empty.[/red]")
        raise typer.Exit(2)
    return diff


@app.command()
def version() -> None:
    """Print the ZeroGrep version."""
    out.print(__version__)


@app.command()
def init(root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
         max_commits: int = typer.Option(DEFAULT_MAX_COMMITS, help="Git history depth (T4)."),
         exclude: list[str] = typer.Option(None, "--exclude", help="Extra gitignore-style exclude glob."),
         force: bool = typer.Option(False, "--force", help="Re-pack even if a session exists.")) -> None:
    """Pack the repository into a canonical base snapshot and create .zerogrep/ (no API calls)."""
    from zerogrep.cache.delta_tail import RepoRAMSession
    from zerogrep.packer.canonical import ExtraRepo, PackConfig

    settings = Settings.from_env(root)
    cfg = PackConfig(root=root, max_tokens=settings.max_context_tokens, max_commits=max_commits,
                     exclude_globs=tuple(exclude or ()),
                     extra_repos=[ExtraRepo(n, p) for n, p in _extras(extra_repo).items()])
    sd = cfg.root / STATE_DIR_NAME
    if force or not (sd / "session.json").exists():
        s = RepoRAMSession.create(cfg, sd)
    else:
        s = RepoRAMSession.load(sd)
    st = s.status()
    t = Table(title=f"ZeroGrep base snapshot · {st['repo']}")
    t.add_column("tier")
    t.add_column("units", justify="right")
    t.add_column("est. Savant tokens", justify="right")
    for tier, v in st["tiers"].items():
        t.add_row(tier, f"{v['units']:,}", f"{v['est_tokens']:,}")
    out.print(t)
    out.print(f"base_sha256 = [cyan]{st['base_sha256']}[/cyan]")
    out.print(f"total ≈ [bold]{st['base_tokens']:,}[/bold] tokens · dropped: {st['dropped']}")


@app.command()
def pack(root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
         max_commits: int = typer.Option(DEFAULT_MAX_COMMITS),
         exclude: list[str] = typer.Option(None, "--exclude"),
         output: Path | None = typer.Option(None, "--output", "-o", help="Write the snapshot body here."),
         as_json: bool = JsonOpt) -> None:
    """Dry-run the packer and print the manifest (no session, no API)."""
    from zerogrep.packer.canonical import ExtraRepo, PackConfig
    from zerogrep.packer.canonical import pack as do_pack

    settings = Settings.from_env(root)
    cfg = PackConfig(root=root, max_tokens=settings.max_context_tokens, max_commits=max_commits,
                     exclude_globs=tuple(exclude or ()),
                     extra_repos=[ExtraRepo(n, p) for n, p in _extras(extra_repo).items()])
    res = do_pack(cfg)
    if output:
        output.write_text(res.body, encoding="utf-8")
    m = res.manifest.model_dump(exclude={"excluded_paths"})
    if as_json:
        out.print_json(json.dumps(m, default=str))
    else:
        out.print(f"sha256={res.sha256}  est_tokens={res.manifest.est_tokens:,}  tiers={res.manifest.tiers}")


@app.command()
def warm(root: Path = RootOpt, extra_repo: list[str] = ExtraOpt) -> None:
    """Pre-warm Savant's server-side prefix cache with the base snapshot."""
    _require_key(root)
    eng = _engine(root, extra_repo, stream=True)
    res = eng.warm()
    out.print(f"warmed: prompt_tokens={res.usage.prompt_tokens:,} cached={res.usage.cached_tokens:,} "
              f"({res.cache_hit_pct:.1f}%) ttft={res.ttft_s} latency={res.latency_s:.1f}s cost=${res.cost_usd:.4f}")


@app.command()
def brief(task: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
          effort: str = typer.Option("low", "--effort", "-e", help="Savant reasoning_effort: low | high | max."),
          as_json: bool = JsonOpt) -> None:
    """Surgical brief: the minimal files/lines/symbols/tests/history needed to solve TASK."""
    _require_key(root)
    _print_brief(_engine(root, extra_repo).surgical_brief(task, effort), as_json)


@app.command()
def verify(task: str = typer.Argument("", help="Task description the diff should satisfy."),
           diff_file: Path | None = typer.Option(None, "--diff-file", help="Unified diff file (default: live git diff)."),
           root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
           effort: str = typer.Option("low", "--effort", "-e", help="Savant reasoning_effort: low | high | max."),
           as_json: bool = JsonOpt) -> None:
    """Fast FocusPack pre-finish check of the current git diff against TASK."""
    _require_key(root)
    diff = diff_file.read_text(encoding="utf-8") if diff_file else ""
    _print_brief(_engine(root, extra_repo).verify_change(task, diff, effort), as_json)


@app.command()
def blast(change: str | None = typer.Argument(None, help="Diff or refactor plan (default: git diff HEAD)."),
          diff_file: Path | None = typer.Option(None, "--diff-file"), root: Path = RootOpt,
          extra_repo: list[str] = ExtraOpt, effort: str = EffortOpt, as_json: bool = JsonOpt) -> None:
    """Blast radius of a diff or refactor plan."""
    _require_key(root)
    _print_brief(_engine(root, extra_repo).blast_radius(_read_change(change, diff_file, root), effort), as_json)


@app.command()
def invariants(change: str | None = typer.Argument(None), diff_file: Path | None = typer.Option(None, "--diff-file"),
               root: Path = RootOpt, extra_repo: list[str] = ExtraOpt, effort: str = EffortOpt,
               as_json: bool = JsonOpt) -> None:
    """Negative-space invariant check of a diff or plan."""
    _require_key(root)
    _print_brief(_engine(root, extra_repo).check_invariants(_read_change(change, diff_file, root), effort), as_json)


@app.command()
def archaeology(question: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
                effort: str = EffortOpt, as_json: bool = JsonOpt) -> None:
    """Git archaeology: why is this code the way it is?"""
    _require_key(root)
    _print_brief(_engine(root, extra_repo).git_archaeology(question, effort), as_json)


@app.command()
def route(task: str, root: Path = RootOpt, as_json: bool = JsonOpt) -> None:
    """Show where TASK would be routed: local ast-grep or rg, locate, sweep, or Savant Repo-RAM."""
    _require_key(root)
    r = _engine(root, None).route(task)
    if as_json:
        out.print_json(r.model_dump_json())
    else:
        out.print(f"route={r.route} confidence={r.confidence} probs={r.probabilities} ({r.reason})")


@app.command()
def ask(task: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
        effort: str = typer.Option("low", "--effort", "-e", help="Savant reasoning_effort: low | high | max."),
        as_json: bool = JsonOpt) -> None:
    """Smart query: routed to local ast-grep / rg, locate, sweep, or a Repo-RAM surgical brief."""
    _require_key(root)
    _print_brief(_engine(root, extra_repo).smart_query(task, effort), as_json)


@app.command()
def locate(task: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
           fast: bool = typer.Option(False, "--fast", help="Snap only: skip the focused Savant read."),
           top: int = typer.Option(0, "--top", min=0, help="Keep only the first N files (0: the default cut-off, "
                                                           "which returns at least the four leaders)."),
           precise: bool = typer.Option(False, "--precise", help="Fewer, surer files: one Savant read of the ten "
                                                                 "best-ranked files in full reranks and keeps only "
                                                                 "those a correct change edits or needs."),
           hydrate: bool = typer.Option(False, "--hydrate", help="Also rank and attach verbatim disk-hydrated "
                                                                 "function bodies and related tests."),
           as_json: bool = JsonOpt) -> None:
    """Which files does TASK touch? Snap sweeps every file; a focused Savant read confirms."""
    _require_key(root)
    res = _engine(root, extra_repo).locate(task, deep=not fast, max_files=top, precise=precise, hydrate=hydrate)
    if as_json:
        out.print_json(json.dumps(res.to_dict(), default=str))
    else:
        out.print(Markdown(res.to_markdown()))


@app.command()
def sweep(rule: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
          under: str = typer.Option("", "--under", help="Only judge functions below this path prefix."),
          confirm: bool = typer.Option(False, "--confirm", help="Also have Savant re-read the flagged functions."),
          as_json: bool = JsonOpt) -> None:
    """Exhaustive audit: every function that RULE flags. Snap is asked about every single function."""
    _require_key(root)
    res = _engine(root, extra_repo).sweep(rule, confirm=confirm, under=under)
    if as_json:
        out.print_json(json.dumps(res.to_dict(), default=str))
    else:
        out.print(Markdown(res.to_markdown(rule)))


@app.command()
def doctor(root: Path = RootOpt, as_json: bool = JsonOpt) -> None:
    """Check this machine and repository: which routes can run here, and what a `locate` or `sweep` reads.

    Local only: no API call is made and the key itself is never printed."""
    import shutil

    from zerogrep.packer.canonical import PackConfig
    from zerogrep.tools.locate import RepoView
    from zerogrep.tools.scale import SWEEP_MAX_FILES

    root = root.resolve()
    key = Settings.from_env(root).has_subq
    try:
        import importlib.util

        has_ts = importlib.util.find_spec("tree_sitter_language_pack") is not None
    except Exception:
        has_ts = False
    tools = {name: shutil.which(name) is not None for name in ("rg", "ast-grep", "git")}
    tools["tree-sitter"] = has_ts
    view = RepoView.scan(PackConfig(root=root, repo_name=root.name))
    by_lang: dict[str, int] = {}
    for o in view.outlines.values():
        by_lang[o.language] = by_lang.get(o.language, 0) + 1
    outline_tokens = int(sum(len(o.outline) for o in view.outlines.values()) / 3.3)
    full_tokens = int(sum(len(t) for t in view.files.values()) / 3.3)
    functions = sum(len(o.functions) for o in view.outlines.values())
    sess_path = root / STATE_DIR_NAME / "session.json"
    packed = sess_path.exists()
    session_calls = 0
    if packed:
        try:
            session_calls = int((json.loads(sess_path.read_text(encoding="utf-8")).get("stats") or {}).get("calls") or 0)
        except Exception:
            session_calls = 0
    if not key:
        ram_note = "set SUBQ_API_KEY"
    elif packed and session_calls > 0:
        ram_note = f"snapshot packed, {session_calls} session call(s) recorded"
    elif packed:
        ram_note = "snapshot packed; run `zerogrep warm` to pre-warm cache"
    else:
        ram_note = "run `zerogrep init && zerogrep warm` to pack and warm"
    routes = {
        "ast_grep": (tools["ast-grep"], "local, no model call" if tools["ast-grep"] else "install ast-grep"),
        "local_rg": (tools["rg"], "local, no model call" if tools["rg"] else "install ripgrep"),
        "locate": (key, "Snap, no warm-up" if key else "set SUBQ_API_KEY"),
        "sweep": (key, "Snap, no warm-up" if key else "set SUBQ_API_KEY"),
        "savant_ram": (key and packed, ram_note),
    }
    report = {
        "root": str(root), "subq_api_key": "set" if key else "missing", "tools": tools,
        "git_repository": (root / ".git").exists(), "files_indexed": len(view.files), "files_by_kind": by_lang,
        "functions": functions, "scan_s": round(view.scan_s, 2), "repo_tokens_estimate": full_tokens,
        "outline_tokens_estimate": outline_tokens,
        "locate_sweeps": "every file" if len(view.files) <= SWEEP_MAX_FILES else
                         f"the {SWEEP_MAX_FILES} likeliest of {len(view.files)} files (large-repository gate)",
        "routes": {k: {"ready": bool(ok), "note": note} for k, (ok, note) in routes.items()},
    }
    if as_json:
        out.print_json(json.dumps(report))
        return
    table = Table(title=f"zerogrep doctor · {root.name}")
    table.add_column("Route")
    table.add_column("Ready")
    table.add_column("Note")
    for name, (ok, note) in routes.items():
        table.add_row(name, "[green]yes[/green]" if ok else "[red]no[/red]", note)
    out.print(table)
    out.print(f"SUBQ_API_KEY: {report['subq_api_key']} · git repository: {'yes' if report['git_repository'] else 'no'} · "
              f"tree-sitter AST: {'yes' if has_ts else 'no (pip install zerogrep[treesitter])'}")
    out.print(f"{len(view.files)} files indexed in {view.scan_s:.1f}s ({by_lang}), {functions} functions, "
              f"about {full_tokens:,} tokens of text and {outline_tokens:,} tokens of outlines.")
    out.print(f"`locate` sweeps {report['locate_sweeps']}; `sweep` asks about all {functions} functions.")


@app.command()
def status(root: Path = RootOpt) -> None:
    """Live cache status (base SHA, delta rev, cache hit rate, cost, savings)."""
    from zerogrep.cache.delta_tail import RepoRAMSession

    sd = root.resolve() / STATE_DIR_NAME
    if not (sd / "session.json").exists():
        console.print("No session yet - run `zerogrep init` first.")
        raise typer.Exit(1)
    out.print_json(json.dumps(RepoRAMSession.load(sd).status(), default=str))


@app.command()
def compact(root: Path = RootOpt) -> None:
    """Bake accumulated deltas into a fresh base snapshot (one deliberate cache bust)."""
    from zerogrep.cache.delta_tail import RepoRAMSession

    sd = root.resolve() / STATE_DIR_NAME
    if not (sd / "session.json").exists():
        console.print("No session yet - run `zerogrep init` first.")
        raise typer.Exit(1)
    s = RepoRAMSession.load(sd)
    old = s.base_sha256
    s.compact_snapshot()
    out.print(f"compacted: {old[:12]} -> {s.base_sha256[:12]} ({s.base_tokens:,} tokens)")


@app.command()
def calibrate(root: Path = RootOpt) -> None:
    """Two-point tokenizer calibration against Savant's usage.prompt_tokens."""
    _require_key(root)
    from zerogrep.clients.savant import SavantClient
    from zerogrep.packer.canonical import is_code, scan_repo

    files, _ = scan_repo(root.resolve())
    code_chunks = [files[p] for p in sorted(files) if is_code(p)] or [files[p] for p in sorted(files)]
    sample = "\n".join(code_chunks)[:400_000]
    cal = SavantClient(Settings.from_env(root)).calibrate(sample)
    out.print_json(json.dumps(cal.to_dict()))


@app.command()
def review(root: Path = RootOpt, base_ref: str = typer.Option("HEAD", "--base"),
           samples: int = typer.Option(3, "--samples", "-k"),
           effort: str = typer.Option("low", "--effort", "-e"),
           verify: bool = typer.Option(True, "--verify/--no-verify"),
           min_confidence: str = typer.Option("medium", "--min-confidence"),
           shuffle_diff: bool = typer.Option(False, "--shuffle-diff", help="Randomize diff file order per roll (Bugbot defense)."),
           exhaustive: bool = typer.Option(False, "--exhaustive", help="Dual-Scale Repo-RAM review: Macro pass warms prefix, then focused <=batch-files micro batches + chunked verify."),
           batch_files: int = typer.Option(4, "--batch-files", help="Max changed files per micro batch when --exhaustive is enabled."),
           residual_pass: bool = typer.Option(False, "--residual-pass", help="Append cached Macro cross-repo & negative-conditioned second-look pass over already-reported findings."),
           propagate_siblings: bool = typer.Option(True, "--propagate-siblings/--no-propagate-siblings", help="One-shot Snap 1.3 propagation of verified findings across repeated-basename sibling files (>=3 in diff)."),
           as_json: bool = JsonOpt) -> None:
    """Whole-repo multi-roll review of the working-tree diff (including untracked files)."""
    _require_key(root)
    from zerogrep.tools.audit import review_pr

    res = review_pr(_engine(root, None), base_ref=base_ref, samples=samples, effort=effort,
                    verify=verify, min_confidence=min_confidence, shuffle_diff=shuffle_diff,
                    exhaustive=exhaustive, batch_files=max(1, batch_files), residual_pass=residual_pass,
                    propagate_siblings=propagate_siblings)
    out.print_json(json.dumps(res.to_dict(), default=str)) if as_json else out.print(Markdown(res.to_markdown()))


@app.command()
def audit(root: Path = RootOpt, under: str = typer.Option("", "--under", "-u"),
          samples: int = typer.Option(3, "--samples", "-k"),
          effort: str = typer.Option("high", "--effort", "-e"),
          verify: bool = typer.Option(True, "--verify/--no-verify"),
          min_confidence: str = typer.Option("medium", "--min-confidence"),
          as_json: bool = JsonOpt) -> None:
    """Whole-repo attacker-reachable security vulnerability audit."""
    _require_key(root)
    from zerogrep.tools.audit import audit_security

    res = audit_security(_engine(root, None), under=under, samples=samples, effort=effort,
                         verify=verify, min_confidence=min_confidence)
    out.print_json(json.dumps(res.to_dict(), default=str)) if as_json else out.print(Markdown(res.to_markdown()))


@app.command()
def spans(task: str, root: Path = RootOpt, files: str = typer.Option("", "--files", "-f"),
          effort: str = typer.Option("low", "--effort", "-e"),
          samples: int = typer.Option(3, "--samples", "-k"),
          skim: bool = typer.Option(True, "--skim/--no-skim", help="Prune peripheral spans with one Snap 1.3 ordinal pass (ord>=1.2, ~$0.001)."),
          as_json: bool = JsonOpt) -> None:
    """Extract exact Gate-1-verified line spans and symbols relevant to TASK."""
    _require_key(root)
    from zerogrep.tools.audit import extract_repo_spans

    flist = [f.strip() for f in files.split(",") if f.strip()] if files else None
    payload, md = extract_repo_spans(_engine(root, None), task, files=flist, effort=effort, samples=samples, skim=skim)
    out.print_json(json.dumps(payload, default=str)) if as_json else out.print(Markdown(md))


@app.command()
def triage(root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
           since: str = typer.Option("HEAD~100", "--since"),
           max_commits: int = typer.Option(200, "--max-commits"),
           max_candidates: int = typer.Option(16, "--max-candidates"),
           samples: int = typer.Option(3, "--samples", "-k"),
           min_votes: int = typer.Option(2, "--min-votes"),
           min_score: float = typer.Option(6.5, "--min-score"),
           as_json: bool = JsonOpt) -> None:
    """Scan recent git commits for silent high-severity security fixes (patchless window)."""
    _require_key(root)
    from zerogrep.tools.triage import triage_commits

    res = triage_commits(_engine(root, extra_repo), since=since, max_commits=max_commits,
                         max_candidates=max_candidates, samples=samples, min_votes=min_votes, min_score=min_score)
    out.print_json(json.dumps(res.to_dict(), default=str)) if as_json else out.print(Markdown(res.to_markdown()))


@app.command()
def hunt(root: Path = RootOpt, under: str = typer.Option("", "--under", "-u"),
         effort: str = typer.Option("low", "--effort", "-e"),
         max_shards: int = typer.Option(2, "--max-shards"),
         min_confidence: str = typer.Option("medium", "--min-confidence"),
         max_risk: str = typer.Option("medium", "--max-risk"),
         sibling_pass: bool = typer.Option(False, "--sibling-pass/--no-sibling-pass", help="Include symmetric-sibling differential audit pass over the cached shard prefix."),
         test_cmd: str = typer.Option("", "--test-cmd", help="Optional test command to gate patches in a temp copy."),
         apply: bool = typer.Option(False, "--apply", help="Apply verified patches in place (default: read-only diff)."),
         as_json: bool = JsonOpt) -> None:
    """Autonomous zero-hint whole-repository bug hunt returning verified minimal diffs."""
    _require_key(root)
    from zerogrep.tools.bug_sweep import hunt_bugs

    res = hunt_bugs(_engine(root, None), under=under, effort=effort, max_shards=max_shards,
                    min_confidence=min_confidence, max_risk=max_risk, sibling_pass=sibling_pass,
                    test_cmd=test_cmd, apply=apply)
    out.print_json(json.dumps(res.to_dict(), default=str)) if as_json else out.print(Markdown(res.to_markdown()))


@app.command()
def install(
    client: str = typer.Option("claude", "--client", "-c", help="Target client: claude | cursor | codex | opencode."),
    root: Path = RootOpt,
    apply: bool = typer.Option(False, "--apply", help="Write directly to the client's local MCP config file."),
) -> None:
    """Print (or apply) the MCP server config snippet for Claude Code, Cursor, Codex, or OpenCode."""
    r = str(root.resolve())
    entry = {
        "command": "uvx",
        "args": ["--from", "git+https://github.com/yigitkucuk/zerogrep", "zerogrep", "serve-mcp", "--root", r],
    }
    targets = {
        "claude": root.resolve() / ".mcp.json",
        "cursor": root.resolve() / ".cursor" / "mcp.json",
        "opencode": root.resolve() / "opencode.json",
    }
    c = client.lower().strip()
    if c == "codex":
        snippet = f'[mcp_servers.zerogrep]\ncommand = "uvx"\nargs = {json.dumps(entry["args"])}\n'
        out.print(snippet)
        if apply:
            cfg_p = Path.home() / ".codex" / "config.toml"
            cfg_p.parent.mkdir(parents=True, exist_ok=True)
            cur = cfg_p.read_text(encoding="utf-8") if cfg_p.exists() else ""
            if "[mcp_servers.zerogrep]" not in cur:
                cfg_p.write_text(cur.rstrip() + "\n\n" + snippet, encoding="utf-8")
                console.print(f"[green]Added zerogrep to {cfg_p}[/green]")
            else:
                console.print(f"[yellow][mcp_servers.zerogrep] already present in {cfg_p}[/yellow]")
        return
    if c not in targets:
        console.print(f"[red]Unknown client {client!r}. Choose claude | cursor | codex | opencode.[/red]")
        raise typer.Exit(2)
    cfg_p = targets[c]
    payload = {"mcpServers": {"zerogrep": entry}} if c != "opencode" else {"mcp": {"zerogrep": {"type": "local", "command": [entry["command"], *entry["args"]]}}}
    if apply:
        existing = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
        top_k = "mcpServers" if c != "opencode" else "mcp"
        existing.setdefault(top_k, {})["zerogrep"] = payload[top_k]["zerogrep"]
        cfg_p.parent.mkdir(parents=True, exist_ok=True)
        cfg_p.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        console.print(f"[green]Updated {cfg_p}[/green]")
    else:
        console.print(f"Target file: {cfg_p} (pass --apply to write)")
        out.print_json(json.dumps(payload))


@app.command("serve-mcp")
def serve_mcp(root: Path = RootOpt, extra_repo: list[str] = ExtraOpt) -> None:
    """Run the stdio MCP server (for Claude Code, Cursor, OpenCode, Codex...)."""
    from zerogrep.mcp_server import serve

    serve(root.resolve(), _extras(extra_repo))


@app.command()
def smoke(root: Path = RootOpt) -> None:
    """Live smoke test against the SubQ API (needs SUBQ_API_KEY)."""
    _require_key(root)
    from zerogrep.smoke import run_smoke

    checks = run_smoke(root.resolve())
    t = Table(title="ZeroGrep live smoke test")
    for c in ("check", "result", "detail"):
        t.add_column(c)
    for c in checks:
        t.add_row(c.name, "[green]PASS[/green]" if c.ok else "[red]FAIL[/red]",
                  (c.error or json.dumps(c.detail, default=str))[:240])
    out.print(t)
    if not all(c.ok for c in checks):
        raise typer.Exit(1)


if __name__ == "__main__":  # pragma: no cover
    app()
