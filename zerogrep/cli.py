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


def _engine(root: Path, extra: list[str] | None, stream: bool = False):
    from zerogrep.tools.primitives import ZeroGrepEngine

    return ZeroGrepEngine(root, _extras(extra), stream=stream)


def _require_key() -> None:
    if not Settings.from_env().has_subq:
        console.print("[red]SUBQ_API_KEY is not set.[/red] Export it or add it to .env (see .env.example).")
        raise typer.Exit(2)


def _print_brief(brief, as_json: bool) -> None:
    if as_json:
        out.print_json(brief.model_dump_json())
    else:
        out.print(Markdown(brief.to_markdown()))


def _read_change(arg: str | None, diff_file: Path | None, root: Path) -> str:
    if diff_file:
        return diff_file.read_text()
    if arg:
        return arg
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data.strip():
            return data
    diff = subprocess.run(["git", "diff", "HEAD"], cwd=root, capture_output=True, text=True).stdout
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

    cfg = PackConfig(root=root, max_commits=max_commits, exclude_globs=tuple(exclude or ()),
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
    _require_key()
    eng = _engine(root, extra_repo, stream=True)
    res = eng.warm()
    out.print(f"warmed: prompt_tokens={res.usage.prompt_tokens:,} cached={res.usage.cached_tokens:,} "
              f"({res.cache_hit_pct:.1f}%) ttft={res.ttft_s} latency={res.latency_s:.1f}s cost=${res.cost_usd:.4f}")


@app.command()
def brief(task: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
          effort: str = typer.Option("low", "--effort", "-e", help="Savant reasoning_effort: low | high | max."),
          as_json: bool = JsonOpt) -> None:
    """Surgical brief: the minimal files/lines/symbols/tests/history needed to solve TASK."""
    _require_key()
    _print_brief(_engine(root, extra_repo).surgical_brief(task, effort), as_json)


@app.command()
def blast(change: str | None = typer.Argument(None, help="Diff or refactor plan (default: git diff HEAD)."),
          diff_file: Path | None = typer.Option(None, "--diff-file"), root: Path = RootOpt,
          extra_repo: list[str] = ExtraOpt, effort: str = EffortOpt, as_json: bool = JsonOpt) -> None:
    """Blast radius of a diff or refactor plan."""
    _require_key()
    _print_brief(_engine(root, extra_repo).blast_radius(_read_change(change, diff_file, root), effort), as_json)


@app.command()
def invariants(change: str | None = typer.Argument(None), diff_file: Path | None = typer.Option(None, "--diff-file"),
               root: Path = RootOpt, extra_repo: list[str] = ExtraOpt, effort: str = EffortOpt,
               as_json: bool = JsonOpt) -> None:
    """Negative-space invariant check of a diff or plan."""
    _require_key()
    _print_brief(_engine(root, extra_repo).check_invariants(_read_change(change, diff_file, root), effort), as_json)


@app.command()
def archaeology(question: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
                effort: str = EffortOpt, as_json: bool = JsonOpt) -> None:
    """Git archaeology: why is this code the way it is?"""
    _require_key()
    _print_brief(_engine(root, extra_repo).git_archaeology(question, effort), as_json)


@app.command()
def route(task: str, root: Path = RootOpt, as_json: bool = JsonOpt) -> None:
    """Show where TASK would be routed: local ast-grep or rg, locate, sweep, or Savant Repo-RAM."""
    _require_key()
    r = _engine(root, None).route(task)
    if as_json:
        out.print_json(r.model_dump_json())
    else:
        out.print(f"route={r.route} confidence={r.confidence} probs={r.probabilities} ({r.reason})")


@app.command()
def ask(task: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt, effort: str = EffortOpt,
        as_json: bool = JsonOpt) -> None:
    """Smart query: routed to local ast-grep / rg, locate, sweep, or a Repo-RAM surgical brief."""
    _require_key()
    _print_brief(_engine(root, extra_repo).smart_query(task, effort), as_json)


@app.command()
def locate(task: str, root: Path = RootOpt, extra_repo: list[str] = ExtraOpt,
           fast: bool = typer.Option(False, "--fast", help="Snap only: skip the focused Savant read."),
           top: int = typer.Option(0, "--top", min=0, help="Keep only the first N files (0: the default cut-off, "
                                                           "which returns at least the four leaders)."),
           precise: bool = typer.Option(False, "--precise", help="Fewer, surer files: one Savant read of the ten "
                                                                 "best-ranked files in full drops the ones a "
                                                                 "correct change neither edits nor needs."),
           as_json: bool = JsonOpt) -> None:
    """Which files does TASK touch? Snap sweeps every file; a focused Savant read confirms."""
    _require_key()
    res = _engine(root, extra_repo).locate(task, deep=not fast, max_files=top, precise=precise)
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
    _require_key()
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
    tools = {name: shutil.which(name) is not None for name in ("rg", "ast-grep", "git")}
    view = RepoView.scan(PackConfig(root=root, repo_name=root.name))
    by_lang: dict[str, int] = {}
    for o in view.outlines.values():
        by_lang[o.language] = by_lang.get(o.language, 0) + 1
    outline_tokens = int(sum(len(o.outline) for o in view.outlines.values()) / 3.3)
    full_tokens = int(sum(len(t) for t in view.files.values()) / 3.3)
    functions = sum(len(o.functions) for o in view.outlines.values())
    warm = (root / STATE_DIR_NAME / "session.json").exists()
    routes = {
        "ast_grep": (tools["ast-grep"], "local, no model call" if tools["ast-grep"] else "install ast-grep"),
        "local_rg": (tools["rg"], "local, no model call" if tools["rg"] else "install ripgrep"),
        "locate": (key, "Snap, no warm-up" if key else "set SUBQ_API_KEY"),
        "sweep": (key, "Snap, no warm-up" if key else "set SUBQ_API_KEY"),
        "savant_ram": (key and warm, "warm prefix found" if key and warm else
                       ("run `zerogrep init` to pack and warm the prefix" if key else "set SUBQ_API_KEY")),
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
    out.print(f"SUBQ_API_KEY: {report['subq_api_key']} · git repository: {'yes' if report['git_repository'] else 'no'}")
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

    s = RepoRAMSession.load(root.resolve() / STATE_DIR_NAME)
    old = s.base_sha256
    s.compact_snapshot()
    out.print(f"compacted: {old[:12]} -> {s.base_sha256[:12]} ({s.base_tokens:,} tokens)")


@app.command()
def calibrate(root: Path = RootOpt) -> None:
    """Two-point tokenizer calibration against Savant's usage.prompt_tokens."""
    _require_key()
    from zerogrep.clients.savant import SavantClient

    sample = "".join(p.read_text(errors="replace") for p in sorted(root.rglob("*.py"))
                     if ".venv" not in p.parts and STATE_DIR_NAME not in p.parts)[:400_000]
    cal = SavantClient().calibrate(sample)
    out.print_json(json.dumps(cal.to_dict()))


@app.command("serve-mcp")
def serve_mcp(root: Path = RootOpt, extra_repo: list[str] = ExtraOpt) -> None:
    """Run the stdio MCP server (for Claude Code, Cursor, OpenCode, Codex...)."""
    from zerogrep.mcp_server import serve

    serve(root.resolve(), _extras(extra_repo))


@app.command()
def smoke(root: Path = RootOpt) -> None:
    """Live smoke test against the SubQ API (needs SUBQ_API_KEY)."""
    _require_key()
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
