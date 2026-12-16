"""Shared benchmark plumbing: pinned corpus checkout, packing, checkpoints, bootstrap CIs, result envelopes.

Flagship corpus (pinned, real, zero padding): the Python web stack
    fastapi   (primary repo, with real git history in T4)
    starlette (T5 extra repo)
    pydantic  (T5 extra repo)
cloned once into `.bench_cache/repos/` and checked out as detached worktrees at the pins below.
"""

from __future__ import annotations

import datetime as _dt
import json
import random
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from zerogrep import __version__  # noqa: E402
from zerogrep.packer.canonical import ExtraRepo, PackConfig  # noqa: E402

CACHE_DIR = REPO_ROOT / ".bench_cache"
REPOS_DIR = CACHE_DIR / "repos"
WORKTREES_DIR = CACHE_DIR / "worktrees"
CHECKPOINT_DIR = CACHE_DIR / "checkpoints"
RESULTS_DIR = REPO_ROOT / "results"
TRACES_DIR = RESULTS_DIR / "traces"


@dataclass(frozen=True)
class RepoPin:
    name: str
    url: str
    ref: str  # release tag
    exclude_globs: tuple[str, ...] = ()


# Pins: the fastapi release of 2026-07-28 and the starlette/pydantic releases current at that date.
# Commits after FASTAPI_PIN (up to HOLDOUT_END) are never in the packed snapshot or its git history,
# so they serve as held-out ground truth for Pillar 2.
FASTAPI = RepoPin(
    "fastapi", "https://github.com/fastapi/fastapi.git", "0.140.13",
    # Translated docs (dozens of languages) are excluded; English docs, docs_src examples, source,
    # tests and history are kept.
    exclude_globs=("docs/*/", "!docs/en/", "docs/en/data/", "scripts/playwright/", "docs/en/docs/img/"),
)
STARLETTE = RepoPin("starlette", "https://github.com/encode/starlette.git", "1.3.1",
                    exclude_globs=("docs/img/",))
# pydantic (pydantic-core now lives in the same repo): runtime Python package + core type stubs;
# the Rust sources, the test-suite, the legacy v1 package and the docs site are left out to stay
# inside the ~2.5M-token flagship budget.
PYDANTIC = RepoPin("pydantic", "https://github.com/pydantic/pydantic.git", "v2.13.4",
                   exclude_globs=("docs/", "tests/", "pydantic/v1/", "pydantic-core/src/", "pydantic-core/tests/",
                                  "pydantic-core/benches/", "pydantic-core/wasm-preview/", "HISTORY.md",
                                  ".github/", "release/"))
HOLDOUT_END = "0.167.0"
PRIMARY = FASTAPI
EXTRAS = (STARLETTE, PYDANTIC)

DEFAULT_PRIMARY_COMMITS = 300
DEFAULT_EXTRA_COMMITS = 40


# --------------------------------------------------------------------------------------
# git helpers
# --------------------------------------------------------------------------------------
def git(cwd: Path, *args: str, check: bool = True, timeout: int = 900) -> str:
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd, capture_output=True, text=True,
                          check=check, timeout=timeout).stdout


def ensure_clone(pin: RepoPin) -> Path:
    """Full clone (history is part of the corpus) into .bench_cache/repos/<name>."""
    dest = REPOS_DIR / pin.name
    if not (dest / ".git").exists():
        REPOS_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--quiet", pin.url, str(dest)], check=True, timeout=3600)
    if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{pin.ref}^{{commit}}"], cwd=dest,
                      capture_output=True).returncode != 0:
        git(dest, "fetch", "--quiet", "--tags", "origin")
    return dest


def resolve(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", f"{ref}^{{commit}}").strip()


def checkout(pin: RepoPin, ref: str | None = None, label: str | None = None, fresh: bool = False) -> Path:
    """Detached worktree of `pin` at `ref` (default: the pinned tag) under .bench_cache/worktrees/."""
    src = ensure_clone(pin)
    ref = ref or pin.ref
    sha = resolve(src, ref)
    dest = WORKTREES_DIR / f"{pin.name}@{label or sha[:12]}"
    if dest.exists() and fresh:
        git(src, "worktree", "remove", "--force", str(dest), check=False)
    if not dest.exists():
        WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
        git(src, "worktree", "prune", check=False)
        git(src, "worktree", "add", "--detach", "--force", str(dest), sha)
    else:
        git(dest, "checkout", "--quiet", "--detach", "--force", sha)
        git(dest, "clean", "-fdq")
    return dest


def corpus_pack_config(primary_dir: Path, extra_dirs: dict[str, Path], max_commits: int = DEFAULT_PRIMARY_COMMITS,
                       extra_commits: int = DEFAULT_EXTRA_COMMITS, max_tokens: int = 3_200_000) -> PackConfig:
    pins = {p.name: p for p in EXTRAS}
    return PackConfig(
        root=primary_dir, repo_name=PRIMARY.name, max_tokens=max_tokens, max_commits=max_commits,
        exclude_globs=PRIMARY.exclude_globs,
        extra_repos=[ExtraRepo(name, path, extra_commits, pins[name].exclude_globs if name in pins else ())
                     for name, path in extra_dirs.items()],
    )


def flagship_checkout() -> tuple[Path, dict[str, Path]]:
    primary = checkout(PRIMARY, label="pin")
    extras = {p.name: checkout(p, label="pin") for p in EXTRAS}
    return primary, extras


def corpus_info(primary: Path, extras: dict[str, Path]) -> list[dict[str, str]]:
    out = []
    for pin, path in [(PRIMARY, primary), *[(p, extras[p.name]) for p in EXTRAS if p.name in extras]]:
        out.append({"name": pin.name, "url": pin.url, "ref": pin.ref, "commit": resolve(path, "HEAD")})
    return out


# --------------------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------------------
def mean(xs: Sequence[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return (sum(xs) / len(xs)) if xs else None


def bootstrap_ci(xs: Sequence[float], iters: int = 10_000, alpha: float = 0.05, seed: int = 1234) -> list[float] | None:
    """Percentile bootstrap 95% CI of the mean (deterministic seed)."""
    xs = [float(x) for x in xs if x is not None]
    if not xs:
        return None
    if len(xs) == 1:
        return [xs[0], xs[0]]
    rng = random.Random(seed)
    n = len(xs)
    means = sorted(sum(xs[rng.randrange(n)] for _ in range(n)) / n for _ in range(iters))
    lo = means[int((alpha / 2) * iters)]
    hi = means[min(iters - 1, int((1 - alpha / 2) * iters))]
    return [round(lo, 4), round(hi, 4)]


def stat(xs: Sequence[float]) -> dict[str, Any]:
    m = mean(xs)
    return {"mean": round(m, 4) if m is not None else None, "ci95": bootstrap_ci(xs),
            "n": len([x for x in xs if x is not None])}


# --------------------------------------------------------------------------------------
# Checkpointing (one JSONL line per finished trial -> --resume never repeats paid work)
# --------------------------------------------------------------------------------------
class Checkpoint:
    def __init__(self, name: str, resume: bool = True) -> None:
        CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
        self.path = CHECKPOINT_DIR / f"{name}.jsonl"
        self._lock = threading.Lock()
        if not resume and self.path.exists():
            self.path.unlink()
        self.done: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                if line.strip():
                    try:
                        rec = json.loads(line)
                        self.done[rec["key"]] = rec["value"]
                    except (json.JSONDecodeError, KeyError):
                        continue

    def get(self, key: str) -> dict[str, Any] | None:
        return self.done.get(key)

    def put(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            self.done[key] = value
            with self.path.open("a") as fh:
                fh.write(json.dumps({"key": key, "value": value}, default=str) + "\n")


# --------------------------------------------------------------------------------------
# Result envelopes
# --------------------------------------------------------------------------------------
def now_iso() -> str:
    return _dt.datetime.now(_dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def envelope(pillar: int, status: str, mode: str, corpus: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    return {"pillar": pillar, "status": status, "mode": mode, "generated_at": now_iso(),
            "zerogrep_version": __version__, "corpus": corpus, "config": config}


def write_result(name: str, data: dict[str, Any]) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False, default=str) + "\n")
    tmp.replace(path)
    return path


def log(msg: str) -> None:
    print(f"[{_dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def require_key() -> bool:
    from zerogrep.config import Settings

    return Settings.from_env(REPO_ROOT).has_subq


# --------------------------------------------------------------------------------------
# Text helpers
# --------------------------------------------------------------------------------------
_PATHISH = re.compile(r"(?<![\w/])(?:[\w.-]+/)+[\w.-]+\.\w+|\b[\w-]+\.(?:py|md|toml|yml|yaml|json|txt|cfg|ini)\b")
_PRNUM = re.compile(r"\s*\(#\d+\)\s*$")
_TRAILERS = re.compile(r"^(co-authored-by|signed-off-by|reviewed-by):.*$", re.I | re.M)


def strip_paths(text: str) -> str:
    """Remove explicit file paths from an issue prompt (ground-truth leakage guard)."""
    return _PATHISH.sub("[path]", text)


def clean_commit_message(subject: str, body: str) -> str:
    subject = _PRNUM.sub("", subject).strip()
    body = _TRAILERS.sub("", body or "").strip()
    body = re.sub(r"\n{3,}", "\n\n", body)
    return (subject + ("\n\n" + body[:2000] if body else "")).strip()


def tokens_of(text: str) -> set[str]:
    """Lower-case identifier sub-tokens (split snake_case / CamelCase / paths)."""
    raw = re.findall(r"[A-Za-z][A-Za-z0-9]*", re.sub(r"([a-z])([A-Z])", r"\1 \2", text))
    return {t.lower() for t in raw if len(t) >= 3}


def run_parallel(fn: Callable[[Any], Any], items: Iterable[Any], workers: int = 4) -> list[Any]:
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(fn, items))
