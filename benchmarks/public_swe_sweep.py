"""SWE-sweep (arXiv:2611.35250, Meta/Harvard/Stanford/UW, Dec 2026): 100 repos, 4,068 bugs.

Autonomous whole-repository bug discovery and repair with ZERO hints about bug type or location.

Zero-leak staging:
  - Reads ONLY `tasks/swe-sweep__<name>/task.toml` (clone_url, base_ref, upstream_commit,
    n_subtasks, container_repo) and `tasks/swe-sweep__<name>/instruction.md` (and
    `environment/Dockerfile` strictly to detect the public runtime/test environment or build
    the sandbox image).
  - NEVER reads, lists, or touches `tasks/*/tests/`, `tasks/*/solution/`, or git history after
    `base_ref`. Each checkout strips `.git/` and creates a fresh single-commit `baseline` tag.

Pipeline:
  1. Stage repo at `base_ref` -> strip `.git/` -> create `baseline` commit & tag.
  2. Pack 100% of production source + docs (and visible pre-existing tests when the whole repo
     fits comfortably under budget) into `<= 1.4M`-token directory-grouped shards. Tracks exact
     `share_of_repo_read` (`packed_source_bytes / total_source_bytes`) for direct comparison
     against Paper Table 23 (Opus 5 median 3.8%, Sol 5.6 median 6.9%).
  3. Multi-pass prefix-cached SubQ Savant 1.4 sweep over each shard:
       - Pass 1: focused per-file-batch audits (~30K tok / <= 8 files per batch) sharing the
                 entire cached shard Repo RAM prefix (~99% cache hit rate).
       - Pass 2: cross-file & doc/docstring/type-annotation contract audit against the same
                 cached prefix.
       - Pass 3: adversarial verification + minimal exact search-and-replace edit synthesis
                 (strictly dropping speculative/out-of-band/stylistic/test edits).
  4. Build atomic `git diff baseline` patches per verified bug, rejecting any edit to test files
     or ambiguous/unmatched snippets, and resolve overlaps deterministically by confidence/risk.
  5. Optional regression-free visible-test bisection gate (`--gate local|docker|modal`):
     captures pristine baseline failing tests, runs visible tests with all candidate patches,
     and bisects out any bug that introduces even a single new failure (`0` regressions instead
     of losing the entire task score to SWE-sweep's `any_new_failures -> 0` rule).
  6. Optional official Harbor grading (`--grade --env modal|docker`) using unmodified
     `harbor run` + `swesweep.patch_agent:PatchAgent` (or `--agent nop` when patch is empty),
     aggregating with `swesweep.scoring`'s exact micro-average.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    REPO_ROOT,
    Checkpoint,
    envelope,
    log,
    require_key,
    write_result,
)

SWESWEEP_REPO = CACHE_DIR / "eval_repos" / "swe-sweep"
SWESWEEP_TASKS = SWESWEEP_REPO / "tasks"
SWESWEEP_HARBOR = SWESWEEP_REPO / ".venv" / "bin" / "harbor"
SRC_ROOT = CACHE_DIR / "scratch" / "swesweep_src"
PATCH_ROOT = CACHE_DIR / "scratch" / "swesweep_patches"
JOBS_ROOT = CACHE_DIR / "scratch" / "swesweep_jobs"

DEFAULT_SHARD_TOKENS = 1_350_000
DEFAULT_BATCH_TOKENS = 16_000
DEFAULT_BATCH_FILES = 4
MAX_DOCS_TOKENS = 280_000
MAX_TESTS_TOKENS = 260_000
SMALL_REPO_INCLUDE_TESTS_TOK = 950_000
MAX_FILE_BYTES = 512_000
MAX_DATA_BYTES = 32_768

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "vendor", "third_party", "3rdparty",
    "dist", "build", "out", "target", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", ".nox", ".venv", "venv", ".next", ".nuxt", ".gradle",
    ".idea", ".vscode", "coverage", ".nyc_output", "htmlcov", "site-packages",
    "bower_components", "Pods", "DerivedData", "cmake-build-debug", "cmake-build-release",
})

EXTRA_SKIP_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".svg", ".psd",
    ".woff", ".woff2", ".ttf", ".eot", ".otf", ".mp4", ".mp3", ".wav", ".ogg", ".mov",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".pdf", ".doc", ".docx",
    ".xls", ".xlsx", ".ppt", ".pptx", ".lock", ".min.js", ".min.css", ".map",
    ".sqlite", ".sqlite3", ".db", ".jar", ".war", ".class", ".pyc", ".pyo",
    ".so", ".dylib", ".dll", ".exe", ".bin", ".wasm", ".o", ".a", ".lib", ".obj",
    ".parquet", ".feather", ".arrow", ".npy", ".npz", ".h5", ".hdf5", ".pkl", ".pickle",
    ".pb", ".onnx", ".pt", ".pth", ".safetensors", ".mo", ".po", ".pot",
})

DOC_EXTS = frozenset({".md", ".rst", ".txt", ".adoc", ".mdx"})
CODE_EXTS = frozenset({
    ".py", ".pyi", ".pyx", ".pxd", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".go", ".rs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx",
    ".java", ".kt", ".kts", ".scala", ".groovy", ".cs", ".fs", ".fsx",
    ".rb", ".php", ".ex", ".exs", ".erl", ".hrl", ".hs", ".lhs", ".ml", ".mli",
    ".nim", ".v", ".d", ".di", ".jl", ".lua", ".pl", ".pm", ".r", ".dart", ".swift",
    ".lean", ".agda", ".idr", ".sql", ".sh", ".bash", ".zsh", ".ps1", ".zig", ".clj", ".cljs",
    ".lisp", ".el", ".scm", ".rkt", ".m", ".mm", ".s", ".asm", ".f90", ".f", ".for",
})

PUBLISHED_REFS = [
    {"name": "Sol 5.6 (xhigh)", "micro": 0.047, "macro": 0.103, "cost_per_repo_usd": 72.30, "regressions": 17, "median_repo_read": 0.069, "source": "arXiv:2611.35250 Table 3/20/23"},
    {"name": "Opus 5.5 (xhigh)", "micro": 0.036, "macro": None, "total_cost_usd": 2198.0, "regressions": None, "median_repo_read": None, "source": "swesweep.com"},
    {"name": "Luna 5.6 (xhigh)", "micro": 0.025, "macro": None, "cost_per_repo_usd": 2.24, "regressions": None, "median_repo_read": 0.044, "source": "arXiv:2611.35250 Table 3/23"},
    {"name": "DeepSeek-V4.1-Flash (max)", "micro": 0.016, "macro": None, "total_cost_usd": 174.0, "regressions": None, "median_repo_read": None, "source": "swesweep.com"},
    {"name": "Terra 5.6 (xhigh)", "micro": 0.015, "macro": None, "cost_per_repo_usd": None, "regressions": None, "median_repo_read": 0.026, "source": "arXiv:2611.35250 Table 3/23"},
    {"name": "Opus 5 (xhigh)", "micro": 0.013, "macro": 0.031, "cost_per_repo_usd": 53.63, "regressions": None, "median_repo_read": 0.038, "source": "arXiv:2611.35250 Table 3/20/23"},
    {"name": "Kimi K3 (max)", "micro": 0.006, "macro": None, "cost_per_repo_usd": None, "regressions": None, "median_repo_read": None, "source": "arXiv:2611.35250 Table 3"},
    {"name": "Gemini 3.5 Flash Lite", "micro": 0.001, "macro": None, "cost_per_repo_usd": None, "regressions": None, "median_repo_read": None, "source": "arXiv:2611.35250 Table 3"},
]

PAPER_PER_REPO = {
    "click": {"n_bugs": 13, "opus5": 0.000, "sol56": 0.462},
    "dateutil": {"n_bugs": 10, "opus5": 0.300, "sol56": 0.400},
    "dayjs": {"n_bugs": 11, "opus5": 0.182, "sol56": 0.545},
    "black": {"n_bugs": 21, "opus5": 0.000, "sol56": 0.095},
}

PROBE_REPOS = ("click", "dateutil", "dayjs")

_LINE_PREFIX_RE = re.compile(r"^\s*\d+\s*\|\s?", re.MULTILINE)


def is_test_path(rel: str) -> bool:
    """True when `rel` belongs to a test, benchmark, fixture, or example suite (never edit)."""
    p = rel.replace("\\", "/").lstrip("./")
    low = p.lower()
    parts = low.split("/")
    name = parts[-1]
    test_dirs = {
        "test", "tests", "testing", "spec", "specs", "__tests__", "__snapshots__",
        "testcases", "testdata", "fixtures", "fixture", "bench", "benches", "benchmark",
        "benchmarks", "e2e", "it", "integration_tests", "unit_tests", "selftest", "t",
    }
    if any(seg in test_dirs for seg in parts[:-1]):
        return True
    if name.startswith(("test_", "test-")):
        return True
    stem = name.rsplit(".", 1)[0]
    if stem.endswith(("_test", "-test", ".test", "_spec", "-spec", ".spec", "tests", "test")):
        return True
    if name.startswith("conftest.") or ".test." in name or ".spec." in name:
        return True
    return any(seg in {"examples", "example", "samples", "sample", "demos", "demo"} for seg in parts[:-1])


def is_doc_path(rel: str) -> bool:
    low = rel.replace("\\", "/").lower()
    parts = low.split("/")
    if any(seg in {"doc", "docs", "documentation", "manual"} for seg in parts[:-1]):
        return Path(low).suffix in DOC_EXTS or low.endswith((".html", ".tex"))
    return Path(low).suffix in DOC_EXTS


def is_source_path(rel: str) -> bool:
    if is_test_path(rel) or is_doc_path(rel):
        return False
    low = rel.replace("\\", "/").lower()
    parts = low.split("/")
    if parts[0] in {".github", ".circleci", ".gitlab", "ci", "scripts", "tools", "packaging", "release", "dist"}:
        return False
    return Path(low).suffix in CODE_EXTS


SYSTEM_PROMPT = """You are a principal software engineer auditing a repository to discover and fix REPOSITORY DISCOVERABLE BUGS.

Strict rules (from the benchmark specification):
1. A BUG is behavior that diverges from EXPECTED BEHAVIOR.
2. ACCEPTED SOURCES OF EXPECTED BEHAVIOR (and ONLY these):
   (a) User-facing documentation inside the repository: docs files, README, docstrings, CLI help strings, and type annotations.
   (b) Named external standards explicitly referenced by the repository (e.g. RFC 5545, ISO 8601, POSIX, ANSI SQL, IEEE 754, SemVer) or clearly established mathematical/scientific definitions claimed by the code.
   (c) Universally accepted expectations with a very high bar: crashes/segfaults/unhandled TypeError/AttributeError/IndexError/KeyError/ZeroDivisionError on valid documented inputs, infinite loops/hangs, accidental data loss, or dead/broken code paths (e.g. wrong variable name, unreachable return, inverted boolean, missing return, typo in attribute/method name).
3. STRICTLY OUT OF SCOPE (never report or fix):
   - New features, enhancements, refactors, style/lint nits, performance micro-optimizations, or deprecation changes.
   - Out-of-band speculation ("users probably want X", "maintainers later changed X").
   - Any modification to pre-existing tests (NEVER edit test files).
   - Any change that would break a pre-existing green test! If a pre-existing test asserts the current quirk, DO NOT change it.
4. Every finding MUST point to the exact lines in the numbered repository above (`NNNN | ` prefix) and cite concrete in-repo contract evidence (or a crisp concrete input that triggers a crash/wrong result/infinite loop).
5. Prefer high-impact, real, unambiguous bugs over speculative edge cases. Think carefully like a bug-hunter scanning a release right before dozens of patch-release bugfix PRs land.

# Pace
Keep internal reasoning tight and decisive (aim for ~1,500–4,500 reasoning tokens per call). Scan each target line range once, record clear contract violations or crashes, and emit JSON immediately — never spend tens of thousands of tokens proving clean code has no bugs or re-checking other slices."""

BATCH_AUDIT_PROMPT = """Audit ONLY the following target source slices for REPOSITORY DISCOVERABLE BUGS, using the entire cached repository above (callers, callees, helpers, types, docs, and any visible tests) for full context.

Target slices to audit ({n_targets} items; when a line range is listed, report bugs ONLY inside that range):
{target_list}

Scan each target slice ONCE for clear, high-confidence bugs:
- Docstring / CLI help / README / type-annotation vs implementation mismatches (`None`, `Optional`, defaults, return types, `bool`/`int`/`Path`/`str`/encoding/empty-input/sequence handling).
- Named-standard or math/date/time/timezone/locale/parser/formatter bugs (off-by-one, leap year, DST, regex anchors/escaping, quoting, precedence, rounding, boundaries).
- Wrong variable/attribute/argument/operator, inverted condition, missing `return`, shadowed variable, mutable default argument, aliasing/in-place mutation of caller input, stale cache.
- Unhandled exceptions on valid documented inputs (`AttributeError`, `TypeError`, `KeyError`, `IndexError`, `ValueError`, `ZeroDivisionError`, `RecursionError`, `UnicodeError`, `FileNotFoundError`, `OSError`), infinite loops, wrong `.format`/`%`/f-string formatting.
- Cross-file contract mismatches (caller passes shape/type A, callee expects B; subclass drops `**kwargs`/argument; platform/version branches).
- Skip anything a visible pre-existing test explicitly asserts as expected behavior.

Return every distinct genuine bug in the target slices (up to 12 per batch; if none are genuine, return `[]` immediately without over-analyzing)."""

DOC_AUDIT_PROMPT = """Perform a cross-file & documentation-vs-implementation audit of the repository above.

Compare every user-facing doc file, README, docstring, CLI help string, type annotation, and exported API signature against its actual implementation in the source files shown above (focusing on bugs that local single-file reading misses):
1. Parameters documented as accepted (types, `None`, `False`, tuples, sequences, `PathLike`, enums, callables) that the code mishandles, drops, or crashes on.
2. Documented interactions between combinations of options, flags, parameters, configuration keys, defaults, required fields, inheritance, chaining, or callbacks.
3. Documented defaults, return values, precedence rules, ordering, escaping, or named-standard compliance that contradict the implementation.
4. Cross-module contract violations where module A documents/calls module B with incompatible arguments, mutated state, or missing edge-case handling.
5. Skip anything already asserted as intentional by a pre-existing visible test.

Return up to 30 distinct, concrete, repository-discoverable bugs."""

SIBLING_AUDIT_PROMPT = """Perform a cross-file SYMMETRIC-SIBLING DIFFERENTIAL audit of the repository above.

Compare paired, parallel, or sibling functions, methods, classes, plugins, dialects, codecs, parsers, commands, and branches across the ENTIRE repository (this catches subtle bugs that reading a single file in isolation misses):
- Inverse / dual operations: `add`/`subtract`, `encode`/`decode`, `serialize`/`deserialize`, `pack`/`unpack`, `parse`/`format`, `load`/`dump`, `read`/`write`, `get`/`set`, `push`/`pop`, `startOf`/`endOf`, `min`/`max`, `union`/`intersection`, `lt`/`le`/`gt`/`ge`.
- Sibling implementations: subclasses overriding the same base method, dialect/backend/locale/plugin adapters, sync vs async twins, mutable vs immutable variants, streaming vs batch variants, scalar vs sequence inputs, POSIX vs Windows / Python-version branches.
- Look for ASYMMETRIES where sibling A properly guards against an edge case (`None`, empty, negative, `0`, `NaN`, `inf`, timezone/DST, leap year, Unicode/bytes, escaping, quoting, overflow, missing key, recursion, copy-on-mutate, error wrapping) while sibling B forgets the guard, uses the wrong variable/operator/default, drops an argument/`**kwargs`, or contradicts the repo's docs/standard/shared invariant.
- Skip intentional documented differences and anything already asserted by a pre-existing visible test.

Return up to 25 distinct, concrete, repository-discoverable bugs."""

VERIFY_PROMPT = """Below are candidate bugs found by independent passes over the EXACT SAME cached repository above.

Your job is to adversarially verify each candidate and produce ONLY genuine, minimal, regression-safe fixes with exact search-and-replace edits:
1. Check every single line cited against the exact `NNNN | ` numbered code above.
2. Trace a concrete input through the actual code step by step (including callers and callees!).
3. DROP any candidate if:
   - The code actually already behaves correctly on closer inspection.
   - It is out-of-band (no in-repo doc/docstring/type/standard/math contract and not a clear crash/hang/broken-code bug).
   - It is a new feature, refactor, style nit, or speculative change.
   - Fixing it would contradict a pre-existing visible test or break documented public compatibility.
   - It edits a test file, doc-only typo (unless the code is broken), or requires rewriting a huge subsystem.
4. MERGE duplicate candidates describing the same root cause.
5. For every KEPT bug, emit the SMALLEST, CLEANEST fix as exact search-and-replace edits in `edits`:
   - `path`: exact repo-relative path (NEVER a test file!).
   - `start_line`, `end_line`: exact 1-based line range of `old_text` in the numbered file above.
   - `old_text`: VERBATIM raw substring from the file (DO NOT include the `NNNN | ` line-number prefix! Include 1-3 lines of surrounding context so it is 100% unique inside the file, preserving exact indentation and blank lines).
   - `new_text`: exact replacement raw text (preserving exact indentation and style; no extraneous changes).
   - `confidence`: `"high"` (100% certain real bug + 100% certain minimal fix), `"medium"` (likely real bug, very clean fix), or `"low"` (uncertain — will be filtered out by default).
   - `regression_risk`: `"low"` (clearly safe wrt existing tests/callers), `"medium"`, or `"high"` (might change behavior an existing test checks).

Candidate bugs JSON:
{candidates}"""

CANDIDATE_BUGS_SCHEMA: tuple[str, dict[str, Any]] = (
    "swesweep_candidates",
    {
        "type": "object",
        "properties": {
            "bugs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "bug_id": {"type": "string"},
                        "title": {"type": "string"},
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                        "contract_type": {
                            "type": "string",
                            "enum": [
                                "docstring",
                                "docs",
                                "type_annotation",
                                "named_standard",
                                "math",
                                "universal_crash_or_hang",
                            ],
                        },
                        "contract_evidence": {"type": "string"},
                        "repro_trace": {"type": "string"},
                        "proposed_fix": {"type": "string"},
                    },
                    "required": [
                        "bug_id",
                        "title",
                        "path",
                        "start_line",
                        "end_line",
                        "contract_type",
                        "contract_evidence",
                        "repro_trace",
                        "proposed_fix",
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["bugs"],
        "additionalProperties": False,
    },
)

VERIFY_BUGS_SCHEMA: tuple[str, dict[str, Any]] = (
    "swesweep_verified_bugs",
    {
        "type": "object",
        "properties": {
            "bugs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "bug_id": {"type": "string"},
                        "title": {"type": "string"},
                        "contract_type": {
                            "type": "string",
                            "enum": [
                                "docstring",
                                "docs",
                                "type_annotation",
                                "named_standard",
                                "math",
                                "universal_crash_or_hang",
                            ],
                        },
                        "contract_evidence": {"type": "string"},
                        "repro_trace": {"type": "string"},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "regression_risk": {"type": "string", "enum": ["low", "medium", "high"]},
                        "edits": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string"},
                                    "start_line": {"type": "integer"},
                                    "end_line": {"type": "integer"},
                                    "old_text": {"type": "string"},
                                    "new_text": {"type": "string"},
                                },
                                "required": ["path", "start_line", "end_line", "old_text", "new_text"],
                                "additionalProperties": False,
                            },
                        },
                    },
                    "required": [
                        "bug_id",
                        "title",
                        "contract_type",
                        "contract_evidence",
                        "repro_trace",
                        "confidence",
                        "regression_risk",
                        "edits",
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["bugs"],
        "additionalProperties": False,
    },
)


@dataclass(frozen=True)
class SweepTask:
    name: str  # short name, e.g. "click"
    task_id: str  # "swe-sweep__click"
    task_dir: Path
    clone_url: str
    base_ref: str
    upstream_commit: str
    container_repo: str
    n_subtasks: int
    version: str


def load_tasks(names: list[str] | None = None) -> list[SweepTask]:
    out: list[SweepTask] = []
    wanted = {n.removeprefix("swe-sweep__") for n in names} if names else None
    for p in sorted(SWESWEEP_TASKS.glob("swe-sweep__*/task.toml")):
        d = tomllib.loads(p.read_text())
        m = d.get("metadata") or {}
        short = p.parent.name.removeprefix("swe-sweep__")
        if wanted is not None and short not in wanted:
            continue
        out.append(
            SweepTask(
                name=short,
                task_id=d.get("name") or p.parent.name,
                task_dir=p.parent,
                clone_url=str(m["clone_url"]),
                base_ref=str(m["base_ref"]),
                upstream_commit=str(m.get("upstream_commit") or ""),
                container_repo=str(m.get("container_repo") or f"/{short}"),
                n_subtasks=int(m.get("n_subtasks", 0)),
                version=str(m.get("version") or ""),
            )
        )
    if wanted is not None:
        found = {t.name for t in out}
        missing = sorted(wanted - found)
        if missing:
            raise ValueError(f"Unknown SWE-sweep task(s): {', '.join(missing)}")
    return out


def _run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 900, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=check, env=env)


def stage_repo(task: SweepTask) -> Path:
    """Clone `task` at `base_ref`, strip `.git/`, and commit a clean single `baseline` tag."""
    dst = SRC_ROOT / task.name
    marker = dst / ".zerogrep_swesweep_baseline_v1"
    if marker.exists() and (dst / ".git").exists():
        # Ensure clean baseline state (remove any stray untracked files except marker)
        _run(["git", "reset", "--hard", "-q", "baseline"], cwd=dst)
        _run(["git", "clean", "-fdq", "-e", ".zerogrep_swesweep_baseline_v1"], cwd=dst)
        return dst

    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = SRC_ROOT / f".tmp_{task.name}_{os.getpid()}"
    if tmp.exists():
        shutil.rmtree(tmp)

    log(f"[{task.name}] cloning {task.clone_url} @ {task.base_ref}")
    # Try fast shallow clone at tag/branch first; fall back to blobless clone + checkout
    cloned = False
    res = _run(
        ["git", "clone", "--quiet", "--depth", "1", "--branch", task.base_ref, task.clone_url, str(tmp)],
        check=False,
        timeout=1200,
    )
    if res.returncode == 0:
        cloned = True
    else:
        if tmp.exists():
            shutil.rmtree(tmp)
        _run(["git", "clone", "--quiet", "--no-checkout", "--filter=blob:none", task.clone_url, str(tmp)], timeout=1800)
        for ref in [task.base_ref, task.upstream_commit]:
            if not ref:
                continue
            r2 = _run(["git", "checkout", "--quiet", ref], cwd=tmp, check=False, timeout=900)
            if r2.returncode == 0:
                cloned = True
                break
        if not cloned and task.upstream_commit:
            _run(["git", "fetch", "--quiet", "--depth", "1", "origin", task.upstream_commit], cwd=tmp, timeout=900)
            _run(["git", "checkout", "--quiet", "FETCH_HEAD"], cwd=tmp, timeout=900)
            cloned = True
    if not cloned:
        raise RuntimeError(f"Failed to check out {task.name} at {task.base_ref}")

    if (tmp / ".gitmodules").exists():
        _run(["git", "submodule", "update", "--init", "--recursive", "--depth", "1", "--quiet"], cwd=tmp, check=False, timeout=900)

    # Strip all .git directories so zero history/future metadata exists
    for dp, dn, fn in os.walk(tmp, topdown=True):
        if ".git" in dn:
            shutil.rmtree(Path(dp) / ".git")
            dn.remove(".git")
        if ".git" in fn:
            (Path(dp) / ".git").unlink(missing_ok=True)

    # Create fresh single-commit baseline repo (matches upstream Dockerfile)
    _run(["git", "init", "-q"], cwd=tmp)
    _run(["git", "config", "user.email", "v@x"], cwd=tmp)
    _run(["git", "config", "user.name", "v"], cwd=tmp)
    _run(["git", "add", "-A"], cwd=tmp)
    _run(["git", "commit", "-q", "-m", f"{task.name} baseline"], cwd=tmp)
    _run(["git", "tag", "baseline"], cwd=tmp)
    (tmp / ".zerogrep_swesweep_baseline_v1").write_text(f"{task.base_ref}\n{task.upstream_commit}\n")
    tmp.rename(dst)
    return dst


@dataclass
class RepoFile:
    rel: str
    kind: str  # "source" | "doc" | "test" | "other"
    text: str
    n_bytes: int
    n_lines: int
    est_tokens: int


def _number_file(rel: str, text: str) -> str:
    lines = text.splitlines()
    w = max(3, len(str(len(lines))))
    body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
    return f'<file path="{rel}" lines="{len(lines)}">\n{body}\n</file>'


def collect_repo_files(ws: Path) -> list[RepoFile]:
    from zerogrep.packer.canonical import DATA_EXTS, MANIFEST_NAMES
    from zerogrep.packer.secrets import decode_text, redact_secrets, skip_reason_for_path

    out: list[RepoFile] = []
    for dp, dn, fn in os.walk(ws):
        dn[:] = sorted(d for d in dn if d not in SKIP_DIRS and not d.startswith(".git"))
        for f in sorted(fn):
            if f == ".zerogrep_swesweep_baseline_v1":
                continue
            full = Path(dp) / f
            if full.is_symlink():
                continue
            rel = full.relative_to(ws).as_posix()
            low = rel.lower()
            if any(low.endswith(ext) for ext in EXTRA_SKIP_EXTS):
                continue
            if skip_reason_for_path(rel) is not None:
                continue
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            if not raw or len(raw) > MAX_FILE_BYTES:
                continue
            if full.suffix.lower() in DATA_EXTS and full.name not in MANIFEST_NAMES and len(raw) > MAX_DATA_BYTES:
                continue
            if b"\x00" in raw[:8192]:
                continue
            text, _ = decode_text(raw)
            if not text:
                continue
            text, _ = redact_secrets(text)
            kind = "source" if is_source_path(rel) else "doc" if is_doc_path(rel) else "test" if is_test_path(rel) else "other"
            n_lines = text.count("\n") + (0 if text.endswith("\n") else 1)
            est_tok = (len(text) + n_lines * 8) // 4 + 16
            out.append(RepoFile(rel=rel, kind=kind, text=text, n_bytes=len(raw), n_lines=n_lines, est_tokens=est_tok))
    out.sort(key=lambda rf: rf.rel)
    return out


@dataclass
class RepoShard:
    index: int
    total_shards: int
    pack_text: str
    est_tokens: int
    source_files: list[RepoFile]
    doc_files: list[RepoFile]
    test_files: list[RepoFile]


def build_shards(
    files: list[RepoFile],
    *,
    max_shard_tokens: int = DEFAULT_SHARD_TOKENS,
    include_tests: bool = True,
) -> tuple[list[RepoShard], dict[str, Any]]:
    sources = [f for f in files if f.kind == "source"]
    docs = [f for f in files if f.kind == "doc"]
    tests = [f for f in files if f.kind == "test"]
    others = [f for f in files if f.kind == "other" and f.est_tokens <= 4000]

    total_src_bytes = sum(f.n_bytes for f in sources)
    total_src_tok = sum(f.est_tokens for f in sources)
    total_doc_tok = sum(f.est_tokens for f in docs)
    total_test_tok = sum(f.est_tokens for f in tests)

    # Compact file tree manifest (always included in shard prefix; cap at 2000 lines for huge repos)
    tree_lines = [f"{f.rel} ({f.n_lines}L, {f.kind})" for f in (sources + docs)]
    if len(tree_lines) > 2000:
        tree_lines = tree_lines[:2000] + [f"... ({len(sources) + len(docs) - 2000} more files)"]
    tree_block = "<repo_tree>\n" + "\n".join(tree_lines) + "\n</repo_tree>"
    tree_tok = len(tree_block) // 4 + 20

    # Select manifests/configs (pyproject.toml, setup.cfg, package.json, Cargo.toml, go.mod, etc.)
    manifest_names = {"pyproject.toml", "setup.cfg", "setup.py", "package.json", "tsconfig.json", "cargo.toml", "go.mod", "composer.json", "gemfile"}
    manifests = [f for f in others if Path(f.rel).name.lower() in manifest_names and f.rel.count("/") <= 1][:8]
    manifest_tok = sum(f.est_tokens for f in manifests)

    # Select shared docs (README first, then sorted by path)
    docs_sorted = sorted(docs, key=lambda f: (0 if "readme" in f.rel.lower() else 1, f.rel.count("/"), f.rel))
    doc_budget = min(MAX_DOCS_TOKENS, max_shard_tokens // 4)
    kept_docs: list[RepoFile] = []
    used_doc_tok = 0
    for d in docs_sorted:
        if used_doc_tok + d.est_tokens <= doc_budget:
            kept_docs.append(d)
            used_doc_tok += d.est_tokens

    # For small repos, include visible pre-existing tests so the auditor/verifier never breaks them
    kept_tests: list[RepoFile] = []
    used_test_tok = 0
    if include_tests and (total_src_tok + used_doc_tok + manifest_tok + tree_tok) <= SMALL_REPO_INCLUDE_TESTS_TOK:
        test_budget = min(MAX_TESTS_TOKENS, max_shard_tokens - (total_src_tok + used_doc_tok + manifest_tok + tree_tok) - 20_000)
        if test_budget > 4000:
            for t in tests:
                if used_test_tok + t.est_tokens <= test_budget:
                    kept_tests.append(t)
                    used_test_tok += t.est_tokens

    src_budget = max(120_000, max_shard_tokens - tree_tok - manifest_tok - used_doc_tok - used_test_tok - 10_000)

    # Group source files by top-level directory so related modules land in the same shard
    groups: list[list[RepoFile]] = []
    cur: list[RepoFile] = []
    cur_tok = 0
    for sf in sources:
        if sf.est_tokens > src_budget:
            # Skip single monstrous generated file (>1M tok) rather than dropping the whole shard
            continue
        if cur and cur_tok + sf.est_tokens > src_budget:
            groups.append(cur)
            cur = []
            cur_tok = 0
        cur.append(sf)
        cur_tok += sf.est_tokens
    if cur:
        groups.append(cur)

    if not groups:
        groups = [[]]

    shards: list[RepoShard] = []
    packed_src_bytes = 0
    for idx, grp in enumerate(groups):
        packed_src_bytes += sum(f.n_bytes for f in grp)
        parts = [f'<repository shard="{idx + 1}/{len(groups)}">', tree_block]
        for mf in manifests:
            parts.append(_number_file(mf.rel, mf.text))
        if kept_docs:
            parts.append("<documentation>")
            for df in kept_docs:
                parts.append(_number_file(df.rel, df.text))
            parts.append("</documentation>")
        parts.append("<source_files>")
        for sf in grp:
            parts.append(_number_file(sf.rel, sf.text))
        parts.append("</source_files>")
        if kept_tests and len(groups) == 1:
            parts.append("<visible_preexisting_tests_do_not_edit>")
            for tf in kept_tests:
                parts.append(_number_file(tf.rel, tf.text))
            parts.append("</visible_preexisting_tests_do_not_edit>")
        parts.append("</repository>")
        pack_text = "\n".join(parts)
        shards.append(
            RepoShard(
                index=idx,
                total_shards=len(groups),
                pack_text=pack_text,
                est_tokens=len(pack_text) // 4 + 32,
                source_files=grp,
                doc_files=kept_docs,
                test_files=kept_tests if len(groups) == 1 else [],
            )
        )

    stats = {
        "n_source_files": len(sources),
        "n_doc_files": len(docs),
        "n_test_files": len(tests),
        "n_packed_source_files": sum(len(s.source_files) for s in shards),
        "n_packed_doc_files": len(kept_docs),
        "n_packed_test_files": len(kept_tests) if len(groups) == 1 else 0,
        "total_source_bytes": total_src_bytes,
        "packed_source_bytes": packed_src_bytes,
        "share_of_repo_read": round(packed_src_bytes / total_src_bytes, 4) if total_src_bytes else 0.0,
        "total_source_tokens": total_src_tok,
        "total_doc_tokens": total_doc_tok,
        "total_test_tokens": total_test_tok,
        "n_shards": len(shards),
        "shard_tokens": [s.est_tokens for s in shards],
    }
    return shards, stats


@dataclass(frozen=True)
class TargetSlice:
    rel: str
    n_lines: int
    est_tokens: int
    start_line: int = 1
    end_line: int = 0  # 0 = whole file

    @property
    def span_lines(self) -> int:
        if self.end_line > 0:
            return max(1, self.end_line - self.start_line + 1)
        return max(1, self.n_lines)

    def label(self) -> str:
        if self.end_line > 0 and (self.start_line > 1 or self.end_line < self.n_lines):
            return f"{self.rel} (lines {self.start_line}-{self.end_line} of {self.n_lines})"
        return f"{self.rel} ({self.n_lines} lines)"


def make_target_batches(
    source_files: list[RepoFile],
    *,
    max_tokens: int = DEFAULT_BATCH_TOKENS,
    max_files: int = DEFAULT_BATCH_FILES,
    max_tiny_files: int = 24,
    max_target_lines: int = 0,
    max_batch_lines: int = 0,
) -> list[list[TargetSlice]]:
    """Group source files (optionally split into bounded line slices) into focused audit batches."""
    slices: list[TargetSlice] = []
    for sf in source_files:
        if max_target_lines > 0 and sf.n_lines > max_target_lines:
            n_chunks = (sf.n_lines + max_target_lines - 1) // max_target_lines
            step = (sf.n_lines + n_chunks - 1) // n_chunks
            for s in range(1, sf.n_lines + 1, step):
                e = min(sf.n_lines, s + step - 1)
                frac = (e - s + 1) / max(1, sf.n_lines)
                slices.append(TargetSlice(sf.rel, sf.n_lines, max(1, int(sf.est_tokens * frac)), s, e))
        else:
            slices.append(TargetSlice(sf.rel, sf.n_lines, sf.est_tokens))

    batches: list[list[TargetSlice]] = []
    cur: list[TargetSlice] = []
    cur_tok = 0
    cur_lines = 0
    for sl in slices:
        # Allow denser packing when the batch consists of tiny (<800 tok) files like locale stubs
        all_tiny = all(x.est_tokens < 800 for x in cur) and sl.est_tokens < 800
        limit_files = max_tiny_files if all_tiny else max_files
        over_tok = cur_tok + sl.est_tokens > max_tokens
        over_files = len(cur) >= limit_files
        over_lines = max_batch_lines > 0 and (cur_lines + sl.span_lines > max_batch_lines)
        if cur and (over_tok or over_files or over_lines):
            batches.append(cur)
            cur = []
            cur_tok = 0
            cur_lines = 0
        cur.append(sl)
        cur_tok += sl.est_tokens
        cur_lines += sl.span_lines
    if cur:
        batches.append(cur)
    return batches


def sweep_fingerprint(
    effort: str,
    max_shard_tokens: int,
    batch_tokens: int,
    doc_pass: bool,
    include_tests: bool,
    *,
    sibling_pass: bool = True,
    max_target_lines: int = 0,
    max_batch_lines: int = 0,
) -> str:
    h = hashlib.sha256(
        json.dumps([
            SYSTEM_PROMPT,
            BATCH_AUDIT_PROMPT,
            DOC_AUDIT_PROMPT,
            VERIFY_PROMPT,
            effort,
            max_shard_tokens,
            batch_tokens,
            doc_pass,
            sibling_pass,
            max_target_lines,
            max_batch_lines,
            include_tests,
            "swesweep-v3",
        ]).encode()
    )
    return h.hexdigest()[:10]


def run_savant_sweep(
    savant: Any,
    task: SweepTask,
    shards: list[RepoShard],
    *,
    effort: str,
    verify_effort: str = "",
    audit_k: int = 1,
    batch_tokens: int,
    doc_pass: bool,
    sibling_pass: bool = True,
    max_target_lines: int = 0,
    max_batch_lines: int = 0,
    audit_max_tokens: int = 0,
    max_empty_retries: int = 1,
    max_truncation_retries: int = 2,
    call_workers: int,
    max_shards: int = 0,
    job_ck: Checkpoint | None = None,
    fp: str = "",
) -> dict[str, Any]:
    t0 = time.perf_counter()
    v_effort = verify_effort or effort
    total_cost = 0.0
    total_in = 0
    total_cached = 0
    total_calls = 0
    resumed_jobs = 0
    all_candidates: list[dict[str, Any]] = []
    all_verified: list[dict[str, Any]] = []
    errors: list[str] = []
    shards_run = shards[:max_shards] if max_shards > 0 else shards
    audit_max_out = audit_max_tokens if audit_max_tokens > 0 else (48_000 if effort != "low" else 32_000)
    verify_max_out = 56_000 if v_effort != "low" else 36_000
    use_native_n = 2 <= audit_k <= 8 and hasattr(savant, "complete_many")

    for shard in shards_run:
        base_msgs = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Repository: {task.name} (version {task.version}, shard {shard.index + 1}/{shard.total_shards}, "
                    f"{len(shard.source_files)} source files in this shard, 1-based line numbers):\n\n{shard.pack_text}"
                ),
            },
        ]
        shard_cache_key = f"zg:sw:{task.name}:{shard.index}:{fp}" if fp else f"zg:sw:{task.name}:{shard.index}"
        batches = make_target_batches(
            shard.source_files,
            max_tokens=batch_tokens,
            max_target_lines=max_target_lines,
            max_batch_lines=max_batch_lines,
        )
        deadline = 1200.0 if effort != "low" else 720.0
        shard_cands: list[dict[str, Any]] = []

        def _call(
            msgs: list[dict[str, Any]],
            schema: tuple[str, dict[str, Any]],
            tag: str,
            extra_tok: int,
            *,
            call_effort: str = effort,
            call_max_out: int = audit_max_out,
            n_samples: int = 1,
            _shard_tok: int = shard.est_tokens,
            _deadline: float = deadline,
            _cache_key: str = shard_cache_key,
        ) -> tuple[list[dict[str, Any]] | None, float, int, int, str | None, bool]:
            nonlocal resumed_jobs
            ck_key = f"{task.name}::{tag}"
            if job_ck is not None:
                cached = job_ck.get(ck_key)
                if cached is not None and isinstance(cached.get("parsed_list"), list):
                    resumed_jobs += 1
                    return (
                        cached["parsed_list"],
                        float(cached.get("cost", 0.0)),
                        int(cached.get("in", 0)),
                        int(cached.get("cached", 0)),
                        None,
                        True,
                    )
            try:
                # Open-ended bug hunting thinks 120-500s before emitting JSON even at low effort;
                # never hedge (duplicate backups exhaust the 10-slot org cap).
                kw: dict[str, Any] = {
                    "schema": schema,
                    "reasoning_effort": call_effort,
                    "max_tokens": call_max_out,
                    "stream": True,
                    "est_input_tokens": _shard_tok + extra_tok,
                    "tag": tag,
                    "deadline_s": max(1200.0, _deadline) if call_effort != "low" else _deadline,
                    "prompt_cache_key": _cache_key,
                }
                if n_samples >= 2 and hasattr(savant, "complete_many"):
                    kw["n"] = n_samples
                    try:
                        many = savant.complete_many(msgs, **kw)
                    except TypeError as te:
                        if "prompt_cache_key" not in str(te):
                            raise
                        kw.pop("prompt_cache_key", None)
                        many = savant.complete_many(msgs, **kw)
                    res_list = list(getattr(many, "results", many))
                    parsed_list = [r.parsed for r in res_list if getattr(r, "parsed", None) is not None]
                    if hasattr(many, "usage") and hasattr(many, "cost_usd"):
                        u = many.usage
                        cost = float(many.cost_usd)
                    else:
                        u = getattr(res_list[0], "usage", None) if res_list else None
                        cost = sum(float(getattr(r, "cost_usd", 0.0)) for r in res_list)
                else:
                    if max_empty_retries != 1:
                        kw["max_empty_retries"] = max_empty_retries
                    if max_truncation_retries != 2:
                        kw["max_truncation_retries"] = max_truncation_retries
                    try:
                        r = savant.complete(msgs, **kw)
                    except TypeError as te:
                        if not any(k in str(te) for k in ("prompt_cache_key", "max_empty_retries", "max_truncation_retries")):
                            raise
                        kw.pop("prompt_cache_key", None)
                        kw.pop("max_empty_retries", None)
                        kw.pop("max_truncation_retries", None)
                        r = savant.complete(msgs, **kw)
                    parsed_list = [r.parsed] if r.parsed is not None else []
                    u = r.usage
                    cost = float(r.cost_usd)
                inp = int(getattr(u, "prompt_tokens", 0) or 0)
                ca = int(getattr(u, "cached_tokens", 0) or 0)
                if job_ck is not None and parsed_list:
                    job_ck.put(ck_key, {"parsed_list": parsed_list, "cost": cost, "in": inp, "cached": ca})
                return parsed_list, cost, inp, ca, None, False
            except Exception as e:
                return None, 0.0, 0, 0, f"{tag}: {type(e).__name__}: {e}"[:240], False

        jobs: list[tuple[str, list[dict[str, Any]], int, int, int]] = []
        for bi, bfiles in enumerate(batches):
            tlist = "\n".join(f"- {f.label()}" for f in bfiles)
            prompt = BATCH_AUDIT_PROMPT.format(n_targets=len(bfiles), target_list=tlist)
            extra = len(prompt) // 4 + 400
            btok = sum(f.est_tokens for f in bfiles)
            if use_native_n:
                jobs.append((f"sw:{task.name[:10]}:s{shard.index}:b{bi}:n{audit_k}", [*base_msgs, {"role": "user", "content": prompt}], extra, audit_k, btok))
            else:
                for ri in range(max(1, audit_k)):
                    jobs.append((f"sw:{task.name[:10]}:s{shard.index}:b{bi}:r{ri}", [*base_msgs, {"role": "user", "content": prompt}], extra, 1, btok))
        if doc_pass and shard.doc_files:
            jobs.append((f"sw:{task.name[:10]}:s{shard.index}:doc", [*base_msgs, {"role": "user", "content": DOC_AUDIT_PROMPT}], len(DOC_AUDIT_PROMPT) // 4 + 400, 1, 10**9))
        if sibling_pass and len(shard.source_files) >= 2:
            jobs.append((f"sw:{task.name[:10]}:s{shard.index}:sib", [*base_msgs, {"role": "user", "content": SIBLING_AUDIT_PROMPT}], len(SIBLING_AUDIT_PROMPT) // 4 + 400, 1, 10**9))

        def _record_audit(
            parsed_list: list[dict[str, Any]] | None,
            cost: float,
            inp: int,
            ca: int,
            err: str | None,
            _from_ck: bool,
            *,
            _dest: list[dict[str, Any]] = shard_cands,
        ) -> None:
            nonlocal total_cost, total_in, total_cached, total_calls
            total_cost += cost
            total_in += inp
            total_cached += ca
            total_calls += 1
            if err:
                errors.append(err)
            elif parsed_list:
                for parsed in parsed_list:
                    if isinstance(parsed, dict) and isinstance(parsed.get("bugs"), list):
                        _dest.extend(parsed["bugs"])

        # Warm the shard's KV prefix on the SMALLEST live batch so serial warmup finishes quickly
        # and every remaining batch hits ~99.9% cache.
        live_indices = [i for i, (t, _, _, _, _) in enumerate(jobs) if job_ck is None or job_ck.get(f"{task.name}::{t}") is None]
        first_live = min(live_indices, key=lambda i: jobs[i][4]) if (len(live_indices) > 1 and shard.est_tokens >= 16_000) else -1
        if first_live >= 0:
            tag0, msgs0, extra0, n0, _ = jobs[first_live]
            _record_audit(*_call(msgs0, CANDIDATE_BUGS_SCHEMA, tag0, extra0, n_samples=n0))

        rem_jobs = [job for i, job in enumerate(jobs) if i != first_live]
        if rem_jobs:
            # Respect SubQ's 5M concurrent_input_limit on >=600K-token shards to avoid 429 storms.
            eff_cw = call_workers if shard.est_tokens < 600_000 else max(2, min(call_workers, 4_800_000 // max(1, shard.est_tokens)))
            with ThreadPoolExecutor(max_workers=max(1, min(eff_cw, len(rem_jobs)))) as ex:
                futs = [
                    ex.submit(_call, msgs, CANDIDATE_BUGS_SCHEMA, tag, extra, n_samples=n_samp)
                    for tag, msgs, extra, n_samp, _ in rem_jobs
                ]
                for fut in as_completed(futs):
                    _record_audit(*fut.result())

        all_candidates.extend(shard_cands)

        # Deduplicate obvious same-(path, start_line) duplicates before verification
        deduped: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, int, str]] = set()
        for c in shard_cands:
            key = (str(c.get("path", "")), int(c.get("start_line", 0)) // 3, str(c.get("title", "")).lower()[:40])
            if key not in seen_keys:
                seen_keys.add(key)
                deduped.append(c)

        # Pass 3: Adversarial verification & minimal edit synthesis (chunked at 22 candidates)
        chunks = [deduped[i : i + 22] for i in range(0, len(deduped), 22)] if deduped else []
        if chunks:
            with ThreadPoolExecutor(max_workers=max(1, min(call_workers, len(chunks)))) as ex:
                vfuts = []
                for ci, chunk in enumerate(chunks):
                    cjson = json.dumps(chunk, indent=1)
                    vprompt = VERIFY_PROMPT.format(candidates=cjson)
                    vmsgs = [*base_msgs, {"role": "user", "content": vprompt}]
                    vfuts.append(ex.submit(
                        _call, vmsgs, VERIFY_BUGS_SCHEMA,
                        f"sw:{task.name[:10]}:s{shard.index}:v{ci}",
                        len(vprompt) // 4 + 400,
                        call_effort=v_effort, call_max_out=verify_max_out,
                    ))
                for fut in as_completed(vfuts):
                    parsed_list, cost, inp, ca, err, _from_ck = fut.result()
                    total_cost += cost
                    total_in += inp
                    total_cached += ca
                    total_calls += 1
                    if err:
                        errors.append(err)
                    elif parsed_list:
                        for parsed in parsed_list:
                            if isinstance(parsed, dict) and isinstance(parsed.get("bugs"), list):
                                all_verified.extend(parsed["bugs"])

        log(
            f"[{task.name}] shard {shard.index + 1}/{len(shards_run)} ({shard.est_tokens:,} tok, "
            f"{len(batches)} batches): cands={len(shard_cands)} -> verified={len(all_verified)} "
            f"cost=${total_cost:.4f} cache={(total_cached / total_in):.3f}" if total_in else
            f"[{task.name}] shard {shard.index + 1}/{len(shards_run)}: cands={len(shard_cands)} err={len(errors)}"
        )

    return {
        "task": task.name,
        "task_id": task.task_id,
        "n_subtasks": task.n_subtasks,
        "shards_run": len(shards_run),
        "n_shards_total": len(shards),
        "candidates": all_candidates,
        "verified": all_verified,
        "n_calls": total_calls,
        "resumed_jobs": resumed_jobs,
        "input_tokens": total_in,
        "cached_tokens": total_cached,
        "cached_share": round(total_cached / total_in, 4) if total_in else None,
        "cost_usd": round(total_cost, 6),
        "latency_s": round(time.perf_counter() - t0, 2),
        "errors": errors,
    }


def _strip_accidental_line_numbers(text: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    if all(_LINE_PREFIX_RE.match(ln) for ln in lines if ln.strip()):
        return "".join(_LINE_PREFIX_RE.sub("", ln, count=1) for ln in lines)
    return text


def _apply_one_edit(content: str, old_text: str, new_text: str, start_line: int) -> tuple[str | None, str]:
    old = old_text
    new = new_text
    if old == new:
        return None, "noop"

    # Try exact match first
    for cand_old, cand_new in ((old, new), (_strip_accidental_line_numbers(old), _strip_accidental_line_numbers(new))):
        if not cand_old:
            continue
        cnt = content.count(cand_old)
        if cnt == 1:
            return content.replace(cand_old, cand_new, 1), "ok"
        if cnt > 1:
            # Pick occurrence closest to start_line
            positions = []
            pos = 0
            while True:
                idx = content.find(cand_old, pos)
                if idx == -1:
                    break
                ln = content.count("\n", 0, idx) + 1
                positions.append((abs(ln - max(1, start_line)), idx))
                pos = idx + 1
            positions.sort()
            if len(positions) >= 2 and positions[0][0] == positions[1][0]:
                return None, "ambiguous_tie"
            _, best_idx = positions[0]
            return content[:best_idx] + cand_new + content[best_idx + len(cand_old) :], "ok_nearest"

    # Fallback: match ignoring trailing horizontal whitespace on each line
    src_lines = content.splitlines(keepends=True)
    old_lines = _strip_accidental_line_numbers(old).splitlines()
    if not old_lines:
        return None, "empty_old"
    m = len(old_lines)
    matches = []
    for i in range(len(src_lines) - m + 1):
        if all(src_lines[i + j].rstrip(" \t\r\n") == old_lines[j].rstrip(" \t\r\n") for j in range(m)):
            matches.append((abs((i + 1) - max(1, start_line)), i))
    if matches:
        matches.sort()
        _, best_i = matches[0]
        eol = "\r\n" if src_lines[best_i].endswith("\r\n") else "\n"
        new_clean = _strip_accidental_line_numbers(new)
        new_lines = [ln + eol for ln in new_clean.splitlines()]
        if new_lines and not src_lines[best_i + m - 1].endswith(("\n", "\r")):
            new_lines[-1] = new_lines[-1].rstrip("\r\n")
        return "".join(src_lines[:best_i] + new_lines + src_lines[best_i + m :]), "ok_rstrip"

    return None, "not_found"


@dataclass
class AtomicPatch:
    bug_id: str
    title: str
    confidence: str
    regression_risk: str
    files: list[str]
    patch_path: Path
    diff_text: str


def build_atomic_patches(
    ws: Path,
    task_name: str,
    verified_bugs: list[dict[str, Any]],
    *,
    min_confidence: str = "medium",
    max_risk: str = "medium",
) -> tuple[list[AtomicPatch], list[dict[str, str]], Path]:
    conf_order = {"high": 0, "medium": 1, "low": 2}
    risk_order = {"low": 0, "medium": 1, "high": 2}
    min_c = conf_order[min_confidence]
    max_r = risk_order[max_risk]

    out_dir = PATCH_ROOT / task_name
    bugs_dir = out_dir / "bugs"
    if bugs_dir.exists():
        shutil.rmtree(bugs_dir)
    bugs_dir.mkdir(parents=True, exist_ok=True)

    # Sort best candidates first so overlap resolution keeps highest-confidence / lowest-risk fixes
    ordered = sorted(
        enumerate(verified_bugs),
        key=lambda kv: (
            conf_order.get(str(kv[1].get("confidence", "low")), 2),
            risk_order.get(str(kv[1].get("regression_risk", "high")), 2),
            kv[0],
        ),
    )

    patches: list[AtomicPatch] = []
    rejected: list[dict[str, str]] = []
    used_ids: set[str] = set()

    for idx, bug in ordered:
        raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(bug.get("bug_id") or f"bug-{idx}")).strip("-")[:48] or f"bug-{idx}"
        bid = raw_id
        k = 2
        while bid in used_ids:
            bid = f"{raw_id[:42]}-{k}"
            k += 1
        used_ids.add(bid)

        conf = str(bug.get("confidence", "low"))
        risk = str(bug.get("regression_risk", "high"))
        if conf_order.get(conf, 2) > min_c:
            rejected.append({"bug_id": bid, "reason": f"confidence={conf}"})
            continue
        if risk_order.get(risk, 2) > max_r:
            rejected.append({"bug_id": bid, "reason": f"risk={risk}"})
            continue
        edits = bug.get("edits") or []
        if not edits:
            rejected.append({"bug_id": bid, "reason": "no_edits"})
            continue

        _run(["git", "reset", "--hard", "-q", "baseline"], cwd=ws)
        _run(["git", "clean", "-fdq", "-e", ".zerogrep_swesweep_baseline_v1"], cwd=ws)

        ok = True
        fail_reason = ""
        touched: list[str] = []
        for ed in edits:
            rel = str(ed.get("path", "")).lstrip("./")
            if not rel or is_test_path(rel) or ".." in Path(rel).parts:
                ok, fail_reason = False, f"forbidden_path:{rel}"
                break
            target = ws / rel
            if not target.is_file():
                ok, fail_reason = False, f"missing_file:{rel}"
                break
            try:
                content = target.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                ok, fail_reason = False, f"binary_file:{rel}"
                break
            updated, status = _apply_one_edit(
                content,
                str(ed.get("old_text", "")),
                str(ed.get("new_text", "")),
                int(ed.get("start_line", 1)),
            )
            if updated is None:
                ok, fail_reason = False, f"{status}:{rel}"
                break
            target.write_text(updated, encoding="utf-8")
            if rel not in touched:
                touched.append(rel)

        if not ok:
            rejected.append({"bug_id": bid, "reason": fail_reason})
            continue

        # Also quick Python syntax check when touching .py files
        py_err = ""
        for rel in touched:
            if rel.endswith(".py"):
                try:
                    compile((ws / rel).read_text(encoding="utf-8"), rel, "exec")
                except SyntaxError as se:
                    py_err = f"syntax_error:{rel}:{se.lineno}"
                    break
        if py_err:
            rejected.append({"bug_id": bid, "reason": py_err})
            continue

        diff = _run(["git", "diff", "baseline"], cwd=ws).stdout
        if not diff.strip():
            rejected.append({"bug_id": bid, "reason": "empty_diff"})
            continue

        pp = bugs_dir / f"{bid}.patch"
        pp.write_text(diff, encoding="utf-8")
        patches.append(
            AtomicPatch(
                bug_id=bid,
                title=str(bug.get("title", "")),
                confidence=conf,
                regression_risk=risk,
                files=touched,
                patch_path=pp,
                diff_text=diff,
            )
        )

    # Combine non-conflicting patches greedily
    _run(["git", "reset", "--hard", "-q", "baseline"], cwd=ws)
    _run(["git", "clean", "-fdq", "-e", ".zerogrep_swesweep_baseline_v1"], cwd=ws)
    compatible: list[AtomicPatch] = []
    for ap in patches:
        r = _run(["git", "apply", "--check", "--whitespace=nowarn", str(ap.patch_path)], cwd=ws, check=False)
        if r.returncode == 0:
            _run(["git", "apply", "--whitespace=nowarn", str(ap.patch_path)], cwd=ws)
            compatible.append(ap)
        else:
            rejected.append({"bug_id": ap.bug_id, "reason": "conflict_with_higher_priority"})

    combined_diff = _run(["git", "diff", "baseline"], cwd=ws).stdout
    combined_path = out_dir / "combined_raw.patch"
    combined_path.write_text(combined_diff, encoding="utf-8")
    _run(["git", "reset", "--hard", "-q", "baseline"], cwd=ws)
    return compatible, rejected, combined_path


def _combine_subset(ws: Path, subset: list[AtomicPatch], dest: Path) -> bool:
    _run(["git", "reset", "--hard", "-q", "baseline"], cwd=ws)
    _run(["git", "clean", "-fdq", "-e", ".zerogrep_swesweep_baseline_v1"], cwd=ws)
    for ap in subset:
        r = _run(["git", "apply", "--whitespace=nowarn", str(ap.patch_path)], cwd=ws, check=False)
        if r.returncode != 0:
            _run(["git", "reset", "--hard", "-q", "baseline"], cwd=ws)
            return False
    dest.write_text(_run(["git", "diff", "baseline"], cwd=ws).stdout, encoding="utf-8")
    _run(["git", "reset", "--hard", "-q", "baseline"], cwd=ws)
    return True


def _detect_dockerfile_test_cmd(task: SweepTask) -> tuple[str, list[str]]:
    """Detect visible test runner kind + command strictly from the public Dockerfile & repo manifest."""
    df_path = task.task_dir / "environment" / "Dockerfile"
    df = df_path.read_text(errors="replace") if df_path.is_file() else ""
    if "pytest" in df:
        return "pytest", ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts="]
    if "npm test" in df or "jest" in df or "mocha" in df:
        return "npm", ["npm", "test"]
    if "cargo test" in df:
        return "cargo", ["cargo", "test", "--no-fail-fast"]
    if "go test" in df:
        return "go", ["go", "test", "./..."]
    return "unknown", []


def _parse_failed_tests(kind: str, output: str) -> set[str]:
    failed: set[str] = set()
    if kind == "pytest":
        for m in re.finditer(r"^(?:FAILED|ERROR)\s+(\S+)", output, re.MULTILINE):
            failed.add(m.group(1))
    elif kind == "go":
        for m in re.finditer(r"^---\s+FAIL:\s+(\S+)", output, re.MULTILINE):
            failed.add(m.group(1))
    elif kind == "cargo":
        for m in re.finditer(r"^test\s+(\S+)\s+\.\.\.\s+FAILED$", output, re.MULTILINE):
            failed.add(m.group(1))
    else:
        for m in re.finditer(r"^(?:FAIL|✕|×|not ok)\s+(.+)$", output, re.MULTILINE):
            failed.add(m.group(1).strip()[:120])
    return failed


def bisect_regression_free(
    patches: list[AtomicPatch],
    baseline_failed: set[str],
    run_subset_fn: Any,
) -> tuple[list[AtomicPatch], list[str], int]:
    """Return the largest regression-free subset via recursive binary search + final verification."""
    if not patches:
        return [], [], 0
    runs = 0
    dropped: list[str] = []

    def is_clean(sub: list[AtomicPatch]) -> bool:
        nonlocal runs
        runs += 1
        res = run_subset_fn(sub)
        if res is None:
            return False
        return len(res - baseline_failed) == 0

    def filter_rec(sub: list[AtomicPatch]) -> list[AtomicPatch]:
        if not sub:
            return []
        if is_clean(sub):
            return list(sub)
        if len(sub) == 1:
            dropped.append(sub[0].bug_id)
            return []
        mid = len(sub) // 2
        return filter_rec(sub[:mid]) + filter_rec(sub[mid:])

    # If the full set itself is clean, filter_rec stops in 1 call (runs == 1).
    # Otherwise (runs > 1), verify the merged `kept` subset to catch cross-half pairwise interactions.
    kept = filter_rec(patches)
    if len(kept) > 1 and runs > 1 and not is_clean(kept):
        acc: list[AtomicPatch] = []
        for ap in kept:
            if is_clean([*acc, ap]):
                acc.append(ap)
            else:
                dropped.append(ap.bug_id)
        kept = acc
    return kept, dropped, runs


def run_docker_gate(task: SweepTask, ws: Path, patches: list[AtomicPatch], final_path: Path) -> dict[str, Any]:
    """Build task Dockerfile locally once, capture baseline failures, and bisect out regressions."""
    kind, cmd = _detect_dockerfile_test_cmd(task)
    if not cmd:
        return {"gate": "docker", "status": "skipped_unknown_runner", "kept": [p.bug_id for p in patches], "dropped": []}
    tag = f"swesweep-local:{task.name}"
    env_dir = task.task_dir / "environment"
    _run(["docker", "build", "-q", "-t", tag, str(env_dir)], timeout=3600)

    def _run_in_container(patch_file: Path | None) -> set[str] | None:
        with tempfile.TemporaryDirectory(prefix=f"swg_{task.name}_") as td:
            shell_cmd = shlex.join(cmd)
            if patch_file is not None and patch_file.stat().st_size > 0:
                dst_p = Path(td) / "sub.patch"
                shutil.copyfile(patch_file, dst_p)
                script = f"git reset --hard -q baseline && git apply --whitespace=nowarn /tmp/swg/sub.patch && {shell_cmd}"
                vols = ["-v", f"{td}:/tmp/swg:ro"]
            else:
                script = f"git reset --hard -q baseline && {shell_cmd}"
                vols = []
            r = _run(
                ["docker", "run", "--rm", "--network=none", "-w", task.container_repo, *vols, tag, "sh", "-c", script],
                check=False,
                timeout=900,
            )
            out = (r.stdout or "") + "\n" + (r.stderr or "")
            if r.returncode == 0:
                return set()
            failed = _parse_failed_tests(kind, out)
            return failed if failed else None

    baseline_failed = _run_in_container(None)
    if baseline_failed is None:
        return {"gate": "docker", "status": "baseline_parse_failed", "kept": [], "dropped": [p.bug_id for p in patches]}

    def _run_sub(sub: list[AtomicPatch]) -> set[str] | None:
        with tempfile.NamedTemporaryFile(suffix=".patch", delete=False) as tf:
            tp = Path(tf.name)
        try:
            if not _combine_subset(ws, sub, tp):
                return None
            return _run_in_container(tp)
        finally:
            tp.unlink(missing_ok=True)

    kept, dropped, n_runs = bisect_regression_free(patches, baseline_failed, _run_sub)
    _combine_subset(ws, kept, final_path)
    return {
        "gate": "docker",
        "status": "ok",
        "runner": kind,
        "baseline_failed": sorted(baseline_failed),
        "n_runs": n_runs,
        "kept": [p.bug_id for p in kept],
        "dropped": dropped,
    }


def run_local_gate(task: SweepTask, ws: Path, patches: list[AtomicPatch], final_path: Path, custom_cmd: str = "") -> dict[str, Any]:
    """Fast local visible-test gate (for pure-Python/JS repos when Docker/Modal is unavailable)."""
    kind, cmd = _detect_dockerfile_test_cmd(task)
    if custom_cmd:
        cmd = shlex.split(custom_cmd)
    elif kind == "pytest":
        cmd = ["uv", "run", "--no-project", "--with", "pytest", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts="]
    elif kind == "npm":
        if not (ws / "node_modules").exists():
            return {"gate": "local", "status": "skipped_no_node_modules", "kept": [p.bug_id for p in patches], "dropped": []}
        cmd = ["npm", "test"]
    else:
        return {"gate": "local", "status": f"skipped_unsupported_{kind}", "kept": [p.bug_id for p in patches], "dropped": []}

    with tempfile.TemporaryDirectory(prefix=f"swl_{task.name}_") as td:
        work = Path(td) / task.name
        shutil.copytree(ws, work, symlinks=True)
        env = dict(os.environ)
        env["PYTHONPATH"] = f"{work / 'src'}:{work}" if (work / "src").is_dir() else str(work)

        def _exec(sub: list[AtomicPatch] | None) -> set[str] | None:
            _run(["git", "reset", "--hard", "-q", "baseline"], cwd=work)
            _run(["git", "clean", "-fdq", "-e", ".zerogrep_swesweep_baseline_v1"], cwd=work)
            if sub:
                for ap in sub:
                    r = _run(["git", "apply", "--whitespace=nowarn", str(ap.patch_path)], cwd=work, check=False)
                    if r.returncode != 0:
                        return None
            try:
                r = _run(cmd, cwd=work, check=False, timeout=600, env=env)
            except subprocess.TimeoutExpired:
                return None
            out = (r.stdout or "") + "\n" + (r.stderr or "")
            if r.returncode == 0:
                return set()
            failed = _parse_failed_tests(kind, out)
            return failed if failed else None

        baseline_failed = _exec(None)
        if baseline_failed is None:
            return {"gate": "local", "status": "baseline_failed_unparseable", "kept": [p.bug_id for p in patches], "dropped": []}

        kept, dropped, n_runs = bisect_regression_free(patches, baseline_failed, _exec)
        _combine_subset(ws, kept, final_path)
        return {
            "gate": "local",
            "status": "ok",
            "runner": kind,
            "baseline_failed": sorted(baseline_failed),
            "n_runs": n_runs,
            "kept": [p.bug_id for p in kept],
            "dropped": dropped,
        }


def run_modal_gate(
    task: SweepTask,
    ws: Path,
    patches: list[AtomicPatch],
    final_path: Path,
    *,
    cpus: int = 4,
    mem_mb: int = 8192,
    custom_cmd: str = "",
) -> dict[str, Any]:
    """Run regression-free visible-test bisection inside a single warm offline Modal Sandbox."""
    py = SWESWEEP_REPO / ".venv" / "bin" / "python"
    helper = REPO_ROOT / "benchmarks" / "swesweep_modal_gate.py"
    if not py.exists():
        raise FileNotFoundError(f"SWE-sweep venv python not found at {py}")
    manifest_path = PATCH_ROOT / task.name / "gate_manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps([{"bug_id": p.bug_id, "patch_path": str(p.patch_path.resolve())} for p in patches], indent=1),
        encoding="utf-8",
    )
    cmd = [
        str(py),
        str(helper),
        "--task-dir", str(task.task_dir.resolve()),
        "--manifest", str(manifest_path.resolve()),
        "--final-patch", str(final_path.resolve()),
        "--cpus", str(cpus),
        "--memory-mb", str(mem_mb),
    ]
    if custom_cmd:
        cmd.extend(["--test-cmd", custom_cmd])
    r = _run(cmd, cwd=SWESWEEP_REPO, check=False, timeout=7200)
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip().startswith("{")]
    if r.returncode != 0 or not lines:
        return {
            "gate": "modal",
            "status": "error",
            "returncode": r.returncode,
            "stderr_tail": (r.stderr or "")[-800:],
            "kept": [],
            "dropped": [p.bug_id for p in patches],
        }
    info = json.loads(lines[-1])
    if info.get("status") == "ok":
        kept_ids = set(info.get("kept") or [])
        kept_patches = [p for p in patches if p.bug_id in kept_ids]
        _combine_subset(ws, kept_patches, final_path)
    return info


def run_harbor_grade(
    task: SweepTask,
    patch_path: Path,
    *,
    env_type: str,
    modal_cpus: int,
    modal_mem_mb: int,
    modal_storage_mb: int,
    timeout_s: int = 7200,
) -> dict[str, Any]:
    if not SWESWEEP_HARBOR.exists():
        raise FileNotFoundError(f"Harbor binary not found at {SWESWEEP_HARBOR}")
    job_dir = JOBS_ROOT / f"{task.name}_{int(time.time())}"
    job_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(SWESWEEP_HARBOR),
        "run",
        "--path",
        str(task.task_dir),
        "--env",
        env_type,
        "--jobs-dir",
        str(job_dir),
        "--n-concurrent",
        "1",
        "--yes",
    ]
    if patch_path.is_file() and patch_path.stat().st_size > 0:
        cmd.extend(["--agent", "swesweep.patch_agent:PatchAgent", "--agent-kwarg", f"patch_path={patch_path.resolve()}"])
    else:
        cmd.extend(["--agent", "nop"])
    if env_type == "modal":
        cmd.extend([
            "--override-cpus", str(modal_cpus),
            "--override-memory-mb", str(modal_mem_mb),
            "--override-storage-mb", str(modal_storage_mb),
        ])
    t0 = time.perf_counter()
    r = _run(cmd, cwd=SWESWEEP_REPO, check=False, timeout=timeout_s)
    elapsed = round(time.perf_counter() - t0, 2)
    reward_files = sorted(job_dir.rglob("reward.json"))
    if not reward_files:
        tail = ((r.stderr or "") + "\n" + (r.stdout or ""))[-1200:]
        return {"status": "error", "returncode": r.returncode, "elapsed_s": elapsed, "job_dir": str(job_dir), "tail": tail}
    rf = reward_files[-1]
    data = json.loads(rf.read_text())
    regressions: list[str] | None = None
    eval_file = rf.parent / "eval.json"
    if eval_file.is_file():
        try:
            ev = json.loads(eval_file.read_text())
            if isinstance(ev.get("regressions"), list):
                regressions = [str(x) for x in ev["regressions"]]
        except Exception:
            pass
    return {"status": "ok", "elapsed_s": elapsed, "job_dir": str(job_dir), "reward": data, "regressions": regressions}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasks", default="", help="Comma-separated task short names (e.g. click,dateutil,dayjs). Default: probe or all with --all.")
    ap.add_argument("--all", action="store_true", help="Run all 100 SWE-sweep tasks (sorted by bug count descending).")
    ap.add_argument("--sort-by", default="bugs_desc", choices=["bugs_desc", "bugs_asc", "name", "input"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--verify-effort", default="", choices=["", "low", "high", "max"], help="Optional override effort for Pass 3 verification.")
    ap.add_argument("--audit-k", type=int, default=1, help="Parallel audit rolls per batch (for recall union at low effort).")
    ap.add_argument("--max-shard-tokens", type=int, default=DEFAULT_SHARD_TOKENS)
    ap.add_argument("--batch-tokens", type=int, default=DEFAULT_BATCH_TOKENS)
    ap.add_argument("--max-target-lines", type=int, default=0, help="Split source files longer than N lines into bounded line slices (0 = no split).")
    ap.add_argument("--max-batch-lines", type=int, default=0, help="Cap total lines across target slices in one batch (0 = no cap).")
    ap.add_argument("--audit-max-tokens", type=int, default=0, help="Override max_tokens for audit calls (0 = default 32K/48K).")
    ap.add_argument("--max-empty-retries", type=int, default=1, help="Retries when finish_reason=length returns empty content.")
    ap.add_argument("--max-truncation-retries", type=int, default=2, help="Retries when finish_reason=length truncates partial content (escalates 1.5x).")
    ap.add_argument("--max-shards", type=int, default=0, help="Cap shards per repo (0 = all shards, 100%% repo coverage).")
    ap.add_argument("--doc-pass", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--sibling-pass", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--include-tests", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--min-confidence", default="medium", choices=["high", "medium", "low"])
    ap.add_argument("--max-risk", default="medium", choices=["low", "medium", "high"])
    ap.add_argument("--call-workers", type=int, default=4, help="Concurrent Savant calls within a shard (keep <= 8; org cap 10).")
    ap.add_argument("--repo-workers", type=int, default=1, help="Concurrent repos sweeping Savant (keep 1 to preserve 10-slot cap).")
    ap.add_argument("--gate", default="none", choices=["none", "local", "docker", "modal"])
    ap.add_argument("--local-cmd", default="", help="Optional override test command for --gate local.")
    ap.add_argument("--grade", action="store_true", help="Run official Harbor grading on final.patch.")
    ap.add_argument("--auto-nop", action=argparse.BooleanOptionalAction, default=True, help="When grading finds regressions alongside resolved bugs, run/cache a pristine `nop` Harbor baseline to distinguish new vs pre-existing regressions.")
    ap.add_argument("--env", default="modal", choices=["modal", "docker"], help="Harbor environment for --grade.")
    ap.add_argument("--modal-cpus", type=int, default=4)
    ap.add_argument("--modal-mem-mb", type=int, default=8192)
    ap.add_argument("--modal-storage-mb", type=int, default=10240)
    ap.add_argument("--stage-only", action="store_true", help="Only stage repos and print packing/coverage stats (zero API calls).")
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    if args.tasks:
        names = [x.strip() for x in args.tasks.split(",") if x.strip()]
        tasks = load_tasks(names)
    elif args.all:
        tasks = load_tasks(None)
    else:
        tasks = load_tasks(list(PROBE_REPOS))

    if args.sort_by == "bugs_desc":
        tasks.sort(key=lambda t: (-t.n_subtasks, t.name))
    elif args.sort_by == "bugs_asc":
        tasks.sort(key=lambda t: (t.n_subtasks, t.name))
    elif args.sort_by == "name":
        tasks.sort(key=lambda t: t.name)
    elif args.sort_by == "input" and args.tasks:
        order = {x.strip().removeprefix("swe-sweep__"): i for i, x in enumerate(args.tasks.split(",")) if x.strip()}
        tasks.sort(key=lambda t: order.get(t.name, 10**9))
    if args.limit > 0:
        tasks = tasks[: args.limit]

    v_eff = args.verify_effort or args.effort
    fp = sweep_fingerprint(
        f"{args.effort}:{v_eff}:k{args.audit_k}",
        args.max_shard_tokens,
        args.batch_tokens,
        args.doc_pass,
        args.include_tests,
        sibling_pass=args.sibling_pass,
        max_target_lines=args.max_target_lines,
        max_batch_lines=args.max_batch_lines,
    )
    ck = Checkpoint(f"swesweep_zg_{fp}", resume=args.resume)
    job_ck = Checkpoint(f"swesweep_jobs_{fp}", resume=args.resume)
    grade_ck = Checkpoint(f"swesweep_grade_{fp}", resume=args.resume)
    nop_ck = Checkpoint("swesweep_nop_v1", resume=True)

    savant = None
    if not args.stage_only:
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.config import Settings
        from zerogrep.telemetry.ledger import Ledger
        savant = SavantClient(
            Settings.from_env(REPO_ROOT),
            ledger=Ledger(CACHE_DIR / "ledgers" / "public_swe_sweep.jsonl"),
        )

    log(f"SWE-sweep ZeroGrep n={len(tasks)} ({sum(t.n_subtasks for t in tasks)} bugs) effort={args.effort} fp={fp} gate={args.gate} grade={args.grade}")
    lock = threading.Lock()
    records: list[dict[str, Any]] = []

    def process_one(task: SweepTask) -> None:
        ws = stage_repo(task)
        files = collect_repo_files(ws)
        shards, pack_stats = build_shards(files, max_shard_tokens=args.max_shard_tokens, include_tests=args.include_tests)
        if args.stage_only:
            log(
                f"[{task.name}] bugs={task.n_subtasks:3d} src={pack_stats['n_packed_source_files']}/{pack_stats['n_source_files']} "
                f"read={pack_stats['share_of_repo_read']:.1%} src_tok={pack_stats['total_source_tokens']:,} "
                f"shards={pack_stats['n_shards']} shard_tok={pack_stats['shard_tokens']}"
            )
            with lock:
                records.append({"task": task.name, "n_subtasks": task.n_subtasks, "pack": pack_stats})
            return

        sweep_rec = ck.get(task.name)
        if sweep_rec is None:
            sweep_rec = run_savant_sweep(
                savant,
                task,
                shards,
                effort=args.effort,
                verify_effort=v_eff,
                audit_k=args.audit_k,
                batch_tokens=args.batch_tokens,
                doc_pass=args.doc_pass,
                sibling_pass=args.sibling_pass,
                max_target_lines=args.max_target_lines,
                max_batch_lines=args.max_batch_lines,
                audit_max_tokens=args.audit_max_tokens,
                max_empty_retries=args.max_empty_retries,
                max_truncation_retries=args.max_truncation_retries,
                call_workers=args.call_workers,
                max_shards=args.max_shards,
                job_ck=job_ck,
                fp=fp,
            )
            if not sweep_rec.get("errors"):
                ck.put(task.name, sweep_rec)

        compatible, rejected, combined_raw = build_atomic_patches(
            ws,
            task.name,
            sweep_rec.get("verified") or [],
            min_confidence=args.min_confidence,
            max_risk=args.max_risk,
        )
        final_patch = PATCH_ROOT / task.name / "final.patch"
        gate_info: dict[str, Any] = {"gate": "none", "kept": [p.bug_id for p in compatible], "dropped": []}
        if args.gate == "modal":
            gate_info = run_modal_gate(
                task,
                ws,
                compatible,
                final_patch,
                cpus=args.modal_cpus,
                mem_mb=args.modal_mem_mb,
                custom_cmd=args.local_cmd,
            )
        elif args.gate == "docker":
            gate_info = run_docker_gate(task, ws, compatible, final_patch)
        elif args.gate == "local":
            gate_info = run_local_gate(task, ws, compatible, final_patch, custom_cmd=args.local_cmd)
        else:
            shutil.copyfile(combined_raw, final_patch)
        if args.gate == "none" or str(gate_info.get("status", "")).startswith("skipped_"):
            if not final_patch.exists():
                shutil.copyfile(combined_raw, final_patch)
        elif not final_patch.exists():
            # Gate errored before emitting a verified patch; keep empty rather than submitting an ungated patch
            final_patch.write_text("", encoding="utf-8")

        grade_info: dict[str, Any] | None = None
        if args.grade:
            patch_hash = hashlib.sha256(final_patch.read_bytes()).hexdigest()[:12]
            gkey = f"{task.name}::{args.env}::{patch_hash}"
            cached_grade = grade_ck.get(gkey)
            if cached_grade is not None and cached_grade.get("status") == "ok":
                grade_info = dict(cached_grade)
            else:
                grade_info = run_harbor_grade(
                    task,
                    final_patch,
                    env_type=args.env,
                    modal_cpus=args.modal_cpus,
                    modal_mem_mb=args.modal_mem_mb,
                    modal_storage_mb=args.modal_storage_mb,
                )
                if grade_info.get("status") == "ok":
                    grade_ck.put(gkey, grade_info)

            rew = (grade_info or {}).get("reward") or {}
            if (
                args.auto_nop
                and (grade_info or {}).get("status") == "ok"
                and int(rew.get("n_resolved") or 0) > 0
                and float(rew.get("visible_ok", 1)) < 1
                and float(rew.get("agent_patch_applied", 1)) >= 1
                and float(rew.get("agent_build_ok", 1)) >= 1
            ):
                nkey = f"{task.name}::{task.version}"
                nop_info = nop_ck.get(nkey)
                if nop_info is None:
                    empty_patch = PATCH_ROOT / task.name / "empty_nop.patch"
                    empty_patch.parent.mkdir(parents=True, exist_ok=True)
                    empty_patch.write_text("", encoding="utf-8")
                    log(f"[{task.name}] Running pristine `nop` Harbor baseline to verify {rew.get('n_regressions')} reported regression(s)...")
                    nop_info = run_harbor_grade(
                        task,
                        empty_patch,
                        env_type=args.env,
                        modal_cpus=args.modal_cpus,
                        modal_mem_mb=args.modal_mem_mb,
                        modal_storage_mb=args.modal_storage_mb,
                    )
                    if nop_info.get("status") == "ok":
                        nop_ck.put(nkey, nop_info)
                patch_regs = grade_info.get("regressions")
                nop_regs = (nop_info or {}).get("regressions") if (nop_info or {}).get("status") == "ok" else None
                if isinstance(patch_regs, list) and isinstance(nop_regs, list):
                    pset, nset = set(patch_regs), set(nop_regs)
                    new_regs = sorted(pset - nset)
                    grade_info["nop_regressions"] = sorted(nset)
                    grade_info["new_regressions"] = new_regs
                    grade_info["zero_new_regressions"] = len(new_regs) == 0
                    grade_ck.put(gkey, grade_info)

        rec = {
            "task": task.name,
            "task_id": task.task_id,
            "version": task.version,
            "n_subtasks": task.n_subtasks,
            "pack": pack_stats,
            "n_candidates": len(sweep_rec.get("candidates") or []),
            "n_verified": len(sweep_rec.get("verified") or []),
            "n_patches_compatible": len(compatible),
            "n_patches_rejected": len(rejected),
            "rejected": rejected,
            "final_patch": str(final_patch),
            "final_patch_bytes": final_patch.stat().st_size,
            "gate": gate_info,
            "grade": grade_info,
            "n_calls": sweep_rec.get("n_calls", 0),
            "cached_share": sweep_rec.get("cached_share"),
            "cost_usd": sweep_rec.get("cost_usd", 0.0),
            "latency_s": sweep_rec.get("latency_s", 0.0),
            "errors": sweep_rec.get("errors", []),
            "paper_ref": PAPER_PER_REPO.get(task.name),
        }
        log(
            f"[{task.name}] DONE bugs={task.n_subtasks} read={pack_stats['share_of_repo_read']:.1%} "
            f"cands={rec['n_candidates']} ver={rec['n_verified']} compat={rec['n_patches_compatible']} "
            f"kept={len(gate_info.get('kept') or [])} dropped={len(gate_info.get('dropped') or [])} "
            f"gate={gate_info.get('status', 'none')} "
            f"patch={rec['final_patch_bytes']}B cost=${rec['cost_usd']:.4f} "
            f"grade={(grade_info or {}).get('reward') or (grade_info or {}).get('status')}"
        )
        with lock:
            records.append(rec)
            live_out = CACHE_DIR / "scratch" / f"public_swe_sweep_live_{fp}.json"
            live_out.write_text(json.dumps({"fp": fp, "n_done": len(records), "tasks": records}, indent=1, default=str) + "\n")

    if args.repo_workers <= 1:
        for t in tasks:
            process_one(t)
    else:
        with ThreadPoolExecutor(max_workers=args.repo_workers) as ex:
            list(ex.map(process_one, tasks))

    records.sort(key=lambda r: (-int(r["n_subtasks"]), r["task"]))
    graded = [r for r in records if (r.get("grade") or {}).get("status") == "ok" and "reward" in (r["grade"].get("reward") or {})]
    graded_bugs = sum(int(r["grade"]["reward"]["n_subtasks"]) for r in graded)
    resolved_counted = sum(
        int(r["grade"]["reward"]["n_resolved"]) if float(r["grade"]["reward"].get("visible_ok", 0)) >= 1 else 0
        for r in graded
    )
    resolved_raw = sum(int(r["grade"]["reward"]["n_resolved"]) for r in graded)

    def _zero_new_reg(r: dict[str, Any]) -> bool:
        g = r.get("grade") or {}
        rew = g.get("reward") or {}
        if float(rew.get("visible_ok", 0)) >= 1:
            return True
        return bool(g.get("zero_new_regressions"))

    resolved_zero_new = sum(int(r["grade"]["reward"]["n_resolved"]) for r in graded if _zero_new_reg(r))
    reads = sorted(float(r["pack"]["share_of_repo_read"]) for r in records if "pack" in r)
    summary = {
        "n_tasks_run": len(records),
        "n_bugs_total": sum(int(r["n_subtasks"]) for r in records),
        "median_share_of_repo_read": reads[len(reads) // 2] if reads else None,
        "mean_share_of_repo_read": round(sum(reads) / len(reads), 4) if reads else None,
        "total_cost_usd": round(sum(float(r.get("cost_usd", 0.0)) for r in records), 4),
        "n_graded": len(graded),
        "graded_bugs": graded_bugs,
        "resolved_counted": resolved_counted,
        "resolved_zero_new_regressions": resolved_zero_new,
        "resolved_raw": resolved_raw,
        "micro_score": round(resolved_counted / graded_bugs, 4) if graded_bugs else None,
        "micro_score_zero_new_regressions": round(resolved_zero_new / graded_bugs, 4) if graded_bugs else None,
        "micro_score_ignoring_regressions": round(resolved_raw / graded_bugs, 4) if graded_bugs else None,
        "macro_score": round(
            sum(
                (int(r["grade"]["reward"]["n_resolved"]) / max(1, int(r["grade"]["reward"]["n_subtasks"])))
                if float(r["grade"]["reward"].get("visible_ok", 0)) >= 1
                else 0.0
                for r in graded
            )
            / len(graded),
            4,
        )
        if graded
        else None,
        "macro_score_zero_new_regressions": round(
            sum(
                (int(r["grade"]["reward"]["n_resolved"]) / max(1, int(r["grade"]["reward"]["n_subtasks"])))
                if _zero_new_reg(r)
                else 0.0
                for r in graded
            )
            / len(graded),
            4,
        )
        if graded
        else None,
        "regressions": sum(1 for r in graded if float(r["grade"]["reward"].get("visible_ok", 0)) < 1),
        "new_regressions_tasks": sum(1 for r in graded if not _zero_new_reg(r)),
    }

    if args.stage_only:
        log(f"STAGE SUMMARY: {json.dumps(summary)}")
        return

    from zerogrep.config import SAVANT_MODEL
    status = "measured" if (len(graded) == 100 and graded_bugs == 4068) else "partial"
    data = envelope(
        "public_swe_sweep",
        status,
        f"effort={args.effort},gate={args.gate},grade={args.grade}",
        {"tasks": [r["task"] for r in records], "total_bugs": summary["n_bugs_total"]},
        {
            "benchmark": "SWE-sweep (arXiv:2611.35250)",
            "savant_model": SAVANT_MODEL,
            "fingerprint": fp,
            "effort": args.effort,
            "max_shard_tokens": args.max_shard_tokens,
            "batch_tokens": args.batch_tokens,
            "min_confidence": args.min_confidence,
            "max_risk": args.max_risk,
            "gate": args.gate,
            "env": args.env,
            "zero_leak": "Only reads task.toml (clone_url/base_ref) and Dockerfile; strips .git/; never touches tasks/*/tests or tasks/*/solution.",
        },
    )
    data["summary"] = summary
    data["published_references"] = PUBLISHED_REFS
    data["tasks"] = records
    if len(records) == 100:
        log(f"wrote {write_result('public_swe_sweep.json', data)}")
    else:
        out = CACHE_DIR / "scratch" / f"public_swe_sweep_{len(records)}_{fp}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")
    log(f"SUMMARY: {json.dumps(summary)}")


if __name__ == "__main__":
    main()
