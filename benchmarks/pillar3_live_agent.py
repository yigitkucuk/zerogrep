"""Pillar 3 - live coding agent on 10 pytest-verified tasks: Arm A (rg) vs B (+RAG) vs C (+ZeroGrep).

Every task is a REAL upstream fastapi change made after the pinned snapshot (0.140.13..0.167.0):
  * 6 historical bug fixes
  * 2 cross-library seam fixes (the root cause sits in how fastapi drives starlette / pydantic)
  * 2 negative-space invariant tasks (the hidden tests mostly pin behaviour that must NOT change)
The agent works on a fresh worktree at the fix commit's parent. After it finishes, the upstream test
files of the fix commit are restored and two sets of tests are run in a pinned venv (starlette 1.3.1,
pydantic 2.13.4):
  F2P  tests that fail at the parent and pass at the upstream fix   (the task is solved)
  P2P  tests that pass at both                                       (nothing else broke)
Both sets are computed by `--validate`, which really runs the tests before/after the upstream fix and
writes benchmarks/tasks/pillar3_tasks.json. A task is kept only if F2P is non-empty and every test in
the touched test files passes at the fix.

Arms share the executor, the system prompt, the turn budget (30) and the base tools
(rg, find_files, read_file, git_log, edit_file, run_pytest); they differ ONLY in extra tools:
  A  -
  B  rag_search          (hybrid BM25 + TF-IDF over the task checkout)
  C  zerogrep_*          (prefix-cached whole-corpus Savant 1.4 + diff tail + Gate 1 + Gate 2)
Tool calls are reported by category (BOOKKEEPING / EXECUTION / RETRIEVAL) so the bookkeeping
reduction is never inflated by hiding retrieval calls.

Usage:
  python -m benchmarks.pillar3_live_agent --validate          # offline: (re)build + verify the task set
  python -m benchmarks.pillar3_live_agent --quick|--full [--arms A,B,C] [--resume]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    FASTAPI,
    PYDANTIC,
    REPO_ROOT,
    RESULTS_DIR,
    STARLETTE,
    TRACES_DIR,
    Checkpoint,
    checkout,
    clean_commit_message,
    corpus_info,
    corpus_pack_config,
    ensure_clone,
    envelope,
    flagship_checkout,
    git,
    log,
    require_key,
    stat,
    strip_paths,
    write_result,
)
from zerogrep.config import (
    COMPACTION_THRESHOLD_TOKENS,
    DEFAULT_ANTHROPIC_EXECUTOR_MODEL,
    SAVANT_MODEL,
    SNAP_MODEL,
    sonnet_cost_usd,
)

TASKS_FILE = REPO_ROOT / "benchmarks" / "tasks" / "pillar3_tasks.json"
VENV_ROOT = CACHE_DIR / "venvs"
STATE_DIR = CACHE_DIR / "p3_state"
MAX_TURNS = 30
QUICK_TASKS = ("h01", "s01", "i01")
ARMS = ("A", "B", "C", "D")
# Added with v0.2, after arms A-D had run. Kept out of ARMS on purpose: ARMS is part of the harness
# fingerprint, and the A-D runs must stay valid. Arm E uses the same system prompt, tools, turn budget
# and first-call rule as the others; only its extra tool differs.
V2_ARMS = ("E",)
ARM_C_REV = "c2"  # Arm C: fixed Gate 2 adjudicator, AST-hydrated function snippets, low-effort surgical_brief, separated cold warmup, --dist loadgroup
ARM_E_REV = "e2"  # Arm E v2: Snap-only function-ranked & disk-hydrated locate + related_tests, --dist loadgroup
STRUCTURAL_TOOLS = ["ast_grep", "symbol_map"]  # Arm D: structural search + repo map
BASE_TOOLS = ["rg", "find_files", "read_file", "git_log", "edit_file", "run_pytest"]
PYTEST_TIMEOUT_S = 900

# Test runtime = fastapi's OWN lockfile at the pin (main deps + `tests` group + `all` extra), which
# pins starlette 1.3.1 / pydantic 2.13.4 - the exact releases packed into the corpus.
LOCK_EXPORT = ("export", "--frozen", "--no-default-groups", "--group", "tests", "--extra", "all", "--no-hashes",
               "--no-emit-project", "--no-header", "-q")
PYTEST_ARGS = ("-q", "-rA", "-p", "no:cacheprovider", "--no-header", "--continue-on-collection-errors",
               "-n", "4", "--dist", "loadgroup")

# Candidate pools (in preference order). `--validate` keeps the first that pass validation:
# 6 historical, 2 seam, 2 invariant. Commits used by Pillar 2 are excluded on purpose.
POOLS: dict[str, tuple[str, ...]] = {
    "historical": ("d62354434", "ac88f563d", "5e6a1eec1", "d1fd422fd", "0890e2a32", "c059fbf0f", "f90d03693",
                   "19c0b7a5b"),
    "seam": ("b47e166dd", "f8cba1038", "fab6eeaca"),
    "invariant": ("2d64371a2", "eb2f4926d", "5f4f9c197"),
}
QUOTA = {"historical": 6, "seam": 2, "invariant": 2}
PREFIX = {"historical": "h", "seam": "s", "invariant": "i"}

# The upstream commit messages are one-line subjects. Where the hidden tests pin a concrete
# behaviour, an issue-style description of the EXPECTED BEHAVIOUR is added (written from the upstream
# change, never naming test files or test functions). Logged verbatim in the task file.
ISSUE_TEXT: dict[str, str] = {}
ISSUE_FILE = REPO_ROOT / "benchmarks" / "tasks" / "pillar3_issue_text.json"
if ISSUE_FILE.is_file():
    ISSUE_TEXT = json.loads(ISSUE_FILE.read_text())

SYSTEM = """You are a senior Python engineer working on the `fastapi` repository, checked out at the working directory at a specific commit. The source of its runtime dependencies is available read-only under the path prefixes `starlette/` and `pydantic/` (exactly the versions installed in the test environment).

Resolve the issue in the user message by editing the library code of this repository. Investigate with the tools, make minimal, focused edits with `edit_file`, and check your work with `run_pytest` (you may add or update tests). Use whichever tools fit each step best: when a single tool call can answer a question about the codebase, prefer it over many single-file reads. Hidden upstream tests will be run after you finish, together with the existing tests of the affected area, so preserve all existing behaviour that the issue does not ask to change. When the fix is complete, call `finish` with a short summary."""


def _ck_key(task_id: str, arm: str) -> str:
    if arm == "C":
        return f"{task_id}|C@{ARM_C_REV}"
    if arm == "E":
        return f"{task_id}|E@{ARM_E_REV}"
    return f"{task_id}|{arm}"


def first_tools_for(arm: str, defs: list[Any]) -> list[str]:
    """The arm's own extra tools (everything beyond Arm A's base set, `finish`, and post-edit verifiers)."""
    if arm == "A":
        return []
    return [d.name for d in defs if d.name not in BASE_TOOLS and d.name not in ("finish", "zerogrep_verify_change")]


def harness_fingerprint() -> str:
    """Short hash of everything an agent run depends on besides the task: prompt, turn budget, tool sets.
    It is part of the checkpoint name, so `--resume` never reuses runs made under a different harness."""
    from benchmarks.rg_agent import RepoTools, first_call_rule

    defs = RepoTools(REPO_ROOT).defs(BASE_TOOLS + STRUCTURAL_TOOLS)
    blob = json.dumps({"system": SYSTEM, "max_turns": MAX_TURNS, "arms": ARMS,
                       "first_call_rule": first_call_rule(["<arm tools>"]),
                       "tools": [[d.name, d.description, sorted(d.properties)] for d in defs]}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:10]


# --------------------------------------------------------------------------------------
# Test environment
# --------------------------------------------------------------------------------------
def lock_requirements(wt: Path) -> str:
    """fastapi's own lockfile at this checkout -> pinned requirements (main deps + tests group + `all`)."""
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required to build the Pillar 3 test venvs")
    return subprocess.run([uv, *LOCK_EXPORT], cwd=wt, capture_output=True, text=True, check=True).stdout


def runtime_versions(reqs: str) -> dict[str, str]:
    pins = dict(re.findall(r"^([A-Za-z0-9_.-]+)==([^\s;]+)", reqs, flags=re.M))
    return {k: pins[k] for k in ("starlette", "pydantic", "pydantic-core", "anyio", "pytest", "httpx2",
                                 "opentelemetry-sdk") if k in pins}


def venv_for(wt: Path) -> str:
    """One venv per distinct lockfile (keyed by its hash) - built once, reused across tasks/arms."""
    reqs = lock_requirements(wt)
    key = hashlib.sha256(reqs.encode()).hexdigest()[:12]
    vdir = VENV_ROOT / f"fastapi-{key}"
    py = vdir / "bin" / "python"
    if not py.exists():
        uv = shutil.which("uv") or "uv"
        VENV_ROOT.mkdir(parents=True, exist_ok=True)
        req_file = VENV_ROOT / f"fastapi-{key}.requirements.txt"
        req_file.write_text(reqs)
        log(f"building test venv {vdir.name} (starlette {runtime_versions(reqs).get('starlette')}, "
            f"pydantic {runtime_versions(reqs).get('pydantic')}) ...")
        subprocess.run([uv, "venv", "-q", "--python", "3.13", str(vdir)], check=True)
        subprocess.run([uv, "pip", "install", "-q", "-r", str(req_file)], check=True,
                       env={**os.environ, "VIRTUAL_ENV": str(vdir)})
    return str(py)


def task_extras(task: dict[str, Any]) -> dict[str, Path]:
    """starlette / pydantic sources at exactly the versions installed in the task's venv."""
    rv = task["runtime"]
    return {"starlette": checkout(STARLETTE, ref=rv["starlette"], label=f"v{rv['starlette']}"),
            "pydantic": checkout(PYDANTIC, ref=f"v{rv['pydantic']}", label=f"v{rv['pydantic']}")}


_RESULT_LINE = re.compile(r"^(PASSED|FAILED|ERROR|XPASS|XFAIL) (\S.*?)(?: - .*)?$")


def run_tests(wt: Path, targets: list[str], python: str, timeout_s: int = PYTEST_TIMEOUT_S) -> dict[str, Any]:
    """Run pytest in `wt` with the pinned venv; return {nodeid: outcome} parsed from `-rA`."""
    if not targets:
        return {"outcomes": {}, "exit": 0, "seconds": 0.0, "tail": ""}
    cmd = [python, "-m", "pytest", *PYTEST_ARGS, *targets]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(cmd, cwd=wt, capture_output=True, text=True, timeout=timeout_s,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        out, code = proc.stdout + "\n" + proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as e:
        out, code = (e.stdout or "") if isinstance(e.stdout, str) else "", -9
    outcomes: dict[str, str] = {}
    for line in out.splitlines():
        m = _RESULT_LINE.match(line.strip())
        if m and "::" in m.group(2):
            outcomes[m.group(2).strip()] = m.group(1)
    return {"outcomes": outcomes, "exit": code, "seconds": round(time.perf_counter() - t0, 2),
            "tail": "\n".join(out.strip().splitlines()[-15:])}


# --------------------------------------------------------------------------------------
# Task construction + validation (offline, real pytest runs)
# --------------------------------------------------------------------------------------
def _changed(repo: Path, sha: str) -> list[tuple[str, str]]:
    out = git(repo, "show", "--name-status", "--format=", "--no-renames", sha)
    return [(ln.split("\t")[0], ln.split("\t")[1]) for ln in out.splitlines() if "\t" in ln]


def _is_test(path: str) -> bool:
    return path.startswith("tests/") and path.endswith(".py")


def _restore_tests(wt: Path, sha: str, test_files: list[str], status: dict[str, str]) -> None:
    for f in test_files:
        if status.get(f) == "D":
            (wt / f).unlink(missing_ok=True)
        else:
            git(wt, "checkout", sha, "--", f)


def _prompt_for(sha: str, subject: str, body: str) -> str:
    base = strip_paths(clean_commit_message(subject, body))
    base = re.sub(r"^[^\w`]+\s*", "", base)  # drop the gitmoji
    base = re.sub(r"\n+## AI Disclaimer.*", "", base, flags=re.S).strip()
    first, _, rest = base.partition("\n")
    rest = "\n".join(ln for ln in rest.splitlines() if re.sub(r"^[^\w`]+\s*", "", ln).strip() != first.strip())
    base = (first + ("\n\n" + rest.strip() if rest.strip() else "")).strip()
    issue = ISSUE_TEXT.get(sha[:9])
    return f"{base}\n\n{issue}" if issue else base


def validate_commit(kind: str, short: str) -> dict[str, Any]:
    repo = ensure_clone(FASTAPI)
    sha = git(repo, "rev-parse", f"{short}^{{commit}}").strip()
    parent = git(repo, "rev-parse", f"{sha}^").strip()
    subject = git(repo, "log", "-1", "--format=%s", sha).strip()
    body = git(repo, "log", "-1", "--format=%b", sha).strip()
    changes = _changed(repo, sha)
    status = {p: s for s, p in changes}
    test_files = [p for _, p in changes if _is_test(p)]
    src_files = [p for _, p in changes if not _is_test(p)]
    wt = checkout(FASTAPI, ref=parent, label="p3-validate", fresh=True)
    reqs = lock_requirements(wt)
    py = venv_for(wt)
    _restore_tests(wt, sha, test_files, status)
    before = run_tests(wt, ["tests"], py)
    for f in src_files:
        if status.get(f) == "D":
            (wt / f).unlink(missing_ok=True)
        else:
            git(wt, "checkout", sha, "--", f)
    after = run_tests(wt, ["tests"], py)
    b, a = before["outcomes"], after["outcomes"]
    f2p = sorted(t for t, o in a.items() if o == "PASSED" and b.get(t) != "PASSED")
    p2p = sorted(t for t, o in a.items() if o == "PASSED" and b.get(t) == "PASSED")
    # Tests failing both before AND after the upstream fix are environment failures (e.g. optional
    # integrations); they are recorded and excluded from grading. A test that passed before but fails
    # after the upstream fix would make the task invalid.
    bad_after = sorted(t for t, o in a.items() if o in ("FAILED", "ERROR") and b.get(t) == "PASSED")
    env_failures = sorted(t for t, o in a.items() if o in ("FAILED", "ERROR") and b.get(t) != "PASSED")
    collected_after = len(a) > 0 and not re.search(r"^ERROR \S+\.py( |$)", after["tail"], flags=re.M)
    ok = bool(f2p) and not bad_after and collected_after
    touched = tuple(f + "::" for f in test_files)
    return {
        "kind": kind, "commit": sha, "base_commit": parent, "subject": subject,
        "prompt": _prompt_for(sha, subject, body), "issue_text_added": sha[:9] in ISSUE_TEXT,
        "source_files": src_files, "test_files": test_files, "file_status": status,
        "runtime": runtime_versions(reqs), "lock_sha256": hashlib.sha256(reqs.encode()).hexdigest(),
        "f2p": f2p,
        # P2P = every test of the WHOLE suite that passes both before and after the upstream fix.
        "p2p_scope": "tests/ (whole suite)", "p2p_count": len(p2p),
        "p2p_sha256": hashlib.sha256("\n".join(p2p).encode()).hexdigest(),
        "p2p_in_touched_files": [t for t in p2p if t.startswith(touched)],
        "env_failures": env_failures,
        "validation": {"valid": ok, "before_exit": before["exit"], "after_exit": after["exit"],
                       "before_seconds": before["seconds"], "after_seconds": after["seconds"],
                       "n_before_passed": sum(1 for o in b.values() if o == "PASSED"),
                       "n_after_passed": sum(1 for o in a.values() if o == "PASSED"),
                       "regressions_after": bad_after[:20], "env_failures": env_failures[:20],
                       "after_tail": after["tail"] if not ok else ""},
    }


def build_tasks(log_fn: Any = log) -> dict[str, Any]:
    tasks, rejected = [], []
    for kind, pool in POOLS.items():
        kept = 0
        for short in pool:
            if kept >= QUOTA[kind]:
                break
            log_fn(f"validating {kind} {short} ...")
            t = validate_commit(kind, short)
            v = t["validation"]
            log_fn(f"  F2P={len(t['f2p'])} P2P={t['p2p_count']} valid={v['valid']} "
                   f"({v['before_seconds']}s / {v['after_seconds']}s)")
            if v["valid"]:
                kept += 1
                t["id"] = f"{PREFIX[kind]}{kept:02d}"
                tasks.append(t)
            else:
                rejected.append({"kind": kind, "commit": t["commit"], "subject": t["subject"],
                                 "reason": v})
    data = {"generated_at": _now(), "fastapi_pin": FASTAPI.ref,
            "venv_source": "uv " + " ".join(LOCK_EXPORT) + "  (fastapi's own uv.lock at each task's base commit)",
            "pytest_args": list(PYTEST_ARGS),
            "tasks": tasks, "rejected": rejected}
    TASKS_FILE.parent.mkdir(parents=True, exist_ok=True)
    TASKS_FILE.write_text(json.dumps(data, indent=2) + "\n")
    return data


def _now() -> str:
    from benchmarks.common import now_iso

    return now_iso()


def load_tasks() -> list[dict[str, Any]]:
    if not TASKS_FILE.is_file():
        raise SystemExit(f"{TASKS_FILE} missing - run `python -m benchmarks.pillar3_live_agent --validate` first")
    data = json.loads(TASKS_FILE.read_text())
    changed = False
    for t in data["tasks"]:  # issue text may be refined after validation; prompts are rebuilt from source
        body = git(ensure_clone(FASTAPI), "log", "-1", "--format=%b", t["commit"]).strip()
        prompt, added = _prompt_for(t["commit"], t["subject"], body), t["commit"][:9] in ISSUE_TEXT
        if prompt != t.get("prompt") or added != t.get("issue_text_added"):
            t["prompt"], t["issue_text_added"], changed = prompt, added, True
    if changed:
        TASKS_FILE.write_text(json.dumps(data, indent=2) + "\n")
    return data["tasks"]


# --------------------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------------------
def reset_tests(wt: Path, task: dict[str, Any]) -> None:
    """Undo any agent edits under tests/, drop agent-added test files and stray tutorial fixtures, then install hidden tests."""
    git(wt, "checkout", task["base_commit"], "--", "tests")
    git(wt, "clean", "-fdq", "--", "tests")
    for stray in ("templates", "static"):
        p = wt / stray
        if p.exists() and not git(wt, "ls-files", stray):
            shutil.rmtree(p, ignore_errors=True)
    _restore_tests(wt, task["commit"], task["test_files"], task["file_status"])


def grade(task: dict[str, Any], wt: Path) -> dict[str, Any]:
    reset_tests(wt, task)
    res = run_tests(wt, ["tests"], venv_for(wt))
    o = res["outcomes"]
    f2p = set(task["f2p"])
    f2p_passed = sum(1 for t in f2p if o.get(t) == "PASSED")
    rest = {t: v for t, v in o.items() if t not in f2p}
    p2p_passed = sum(1 for v in rest.values() if v == "PASSED")
    env = set(task.get("env_failures") or [])
    broken = sorted(t for t, v in rest.items() if v in ("FAILED", "ERROR") and t not in env)
    f2p_ok = f2p_passed == len(f2p)
    p2p_ok = not broken and p2p_passed >= task["p2p_count"]
    return {"passed": f2p_ok and p2p_ok, "f2p_pass": f2p_ok, "p2p_pass": p2p_ok,
            "f2p_passed": f2p_passed, "f2p_total": len(f2p), "p2p_passed": p2p_passed,
            "p2p_total": task["p2p_count"], "broken_tests": broken[:30], "pytest_exit": res["exit"],
            "pytest_seconds": res["seconds"]}


# --------------------------------------------------------------------------------------
# Arm C: ZeroGrep tools on a pin-snapshot session + per-task diff tail
# --------------------------------------------------------------------------------------
class ZeroGrepTools:
    def __init__(self, wt: Path, extras: dict[str, Path], base_state: Path, task_state: Path,
                 savant: Any, snap: Any, ledger: Any, effort: str | None, task_prompt: str = "") -> None:
        from zerogrep.cache.delta_tail import RepoRAMSession
        from zerogrep.tools.primitives import ZeroGrepEngine

        if task_state.exists():
            shutil.rmtree(task_state)
        shutil.copytree(base_state, task_state)
        session = RepoRAMSession.load(task_state)  # product defaults: compact above 60K delta tokens
        point_session_at(session, wt, extras)  # same pinned prefix; the tail diffs this checkout + dep versions
        first = session.refresh()
        self.setup: dict[str, Any] = {
            "initial_delta_tokens": first.tokens if first else 0,
            "initial_delta_files": len(first.changed_files) if first else 0,
            "compacted": False,
            "warmed_after_compact": False,
            "cold_setup_cost_usd": 0.0,
            "cold_setup_latency_s": 0.0,
        }
        self.setup_s = 0.0
        if session.needs_compaction:
            # A base that is months behind the checkout is rebased once - exactly what `zerogrep compact` +
            # `zerogrep warm` does: one deliberate cold setup before the coding session starts, so the agent's
            # queries hit a warm prefix and one-time rebase cost is separated from steady-state query spend.
            t0 = time.perf_counter()
            session.compact_snapshot()
            compact_s = round(time.perf_counter() - t0, 2)
            self.setup.update({"compacted": True, "compact_s": compact_s,
                               "rebased_prefix_sha256": session.prefix_sha256(),
                               "rebased_base_tokens": session.base_tokens})
            self.setup_s += compact_s
        cfg = session.config
        self.engine = ZeroGrepEngine(wt, extras, state_dir=task_state, savant=savant, snap=snap, session=session,
                                     pack_config=cfg, ledger=ledger, stream=True)
        if self.setup["compacted"]:
            log("    warming rebased prefix cache after compaction (one-time cold setup) ...")
            w = self.engine.warm(effort="low")
            self.setup.update({
                "warmed_after_compact": True,
                "cold_setup_prompt_tokens": w.usage.prompt_tokens,
                "cold_setup_cached_tokens": w.usage.cached_tokens,
                "cold_setup_cost_usd": round(w.cost_usd, 6),
                "cold_setup_latency_s": round(w.latency_s, 2),
            })
            self.setup_s += w.latency_s
        self.effort = None if effort in (None, "", "auto") else effort
        self.task_prompt = task_prompt
        self.calls: list[dict[str, Any]] = []
        self.briefs: list[dict[str, Any]] = []
        self._guard_ran: bool = False
        self._guard_blocked: bool = False
        self._guard_verdict: str | None = None
        self._verify_called_at_edits: int = -1

    def _record_brief(self, primitive: str, eff: str, brief: Any) -> str:
        raw_cits = getattr(brief, "citations", ())
        delivered = raw_cits() if callable(raw_cits) else list(raw_cits or ())
        unverified = sum(1 for c in delivered if str(getattr(c, "status", "")).upper().endswith("UNGROUNDED"))
        md = brief.to_markdown()
        self.calls.append({"primitive": primitive, "effort": eff, "prompt_tokens": brief.usage.prompt_tokens,
                           "cached_tokens": brief.usage.cached_tokens, "cost_usd": brief.usage.cost_usd,
                           "snap_adjudication_cost_usd": round(brief.adjudication.snap_cost_usd, 8),
                           "sufficient_evidence": brief.adjudication.sufficient_evidence,
                           "uncached_equivalent_usd": brief.usage.uncached_equivalent_usd,
                           "latency_s": brief.usage.latency_s, "delta_tokens": brief.cache.get("delta_tokens"),
                           "delta_rev": brief.cache.get("delta_rev"), "citations": len(delivered),
                           "unverified_delivered": unverified, "abstained": brief.abstained,
                           "verdict": getattr(brief, "verdict", None),
                           "grounding": brief.grounding.model_dump()})
        self.briefs.append({"primitive": primitive, "markdown": md})
        return md

    def _run(self, primitive: str, text: str) -> str:
        from zerogrep.tools.primitives import PRIMITIVE_DEFAULT_EFFORT

        if not text.strip():
            return "error: empty request"
        eff = self.effort or PRIMITIVE_DEFAULT_EFFORT[primitive]
        brief = self.engine.run_primitive(primitive, text, eff)
        return self._record_brief(primitive, eff, brief)

    def _verify(self, task: str = "", edit_count: int = 0) -> tuple[str, str]:
        brief = self.engine.verify_change(task=task.strip() or self.task_prompt, effort="low")
        md = self._record_brief("verify_change", "low", brief)
        self._verify_called_at_edits = edit_count
        return md, str(getattr(brief, "verdict", "pass") or "pass")

    def make_finish_guard(self, edits_list: list[Any], task_prompt: str) -> Any:
        def guard(_finish_args: dict[str, Any]) -> tuple[str, str | None] | None:
            if self._guard_ran or not edits_list or self._verify_called_at_edits == len(edits_list):
                return None
            self._guard_ran = True
            md, verdict = self._verify(task=task_prompt, edit_count=len(edits_list))
            self._guard_verdict = verdict
            if verdict == "revise":
                self._guard_blocked = True
                return (
                    verdict,
                    "Pre-finish `zerogrep_verify_change` flagged a concrete issue in your diff. "
                    "Review the verified findings below, fix any real bug/over-reach, re-run tests, then call `finish`:\n\n"
                    + md,
                )
            return verdict, None

        return guard

    def defs(self, edits_list: list[Any] | None = None) -> list[Any]:
        from benchmarks.rg_agent import ToolDef

        s = {"type": "string"}
        return [
            ToolDef("zerogrep_surgical_brief",
                    "Ask a prefix-cached model that holds the WHOLE repository (+ starlette, pydantic, git history and "
                    "your uncommitted edits) where and how to implement a task. Returns line-verified citations with "
                    "verbatim disk-hydrated function bodies, contracts to preserve, and existing tests to run.",
                    {"task": s}, ["task"], lambda a: self._run("surgical_brief", str(a.get("task", "")))),
            ToolDef("zerogrep_verify_change",
                    "Fast pre-finish check of your current git diff against the task (takes no required arguments). "
                    "Checks for out-of-scope over-reach, sibling parity gaps, and existing tests to run.",
                    {"task": s}, [], lambda a: self._verify(str(a.get("task", "")), len(edits_list or []))[0]),
            ToolDef("zerogrep_blast_radius",
                    "Given a planned change or diff, list every caller, test, doc and dependent that it affects "
                    "(verified citations).",
                    {"diff_or_plan": s}, ["diff_or_plan"],
                    lambda a: self._run("blast_radius", str(a.get("diff_or_plan", "")))),
            ToolDef("zerogrep_check_invariants",
                    "Check a planned change or diff against the repository's implicit invariants and contracts "
                    "(verified citations).",
                    {"diff_or_plan": s}, ["diff_or_plan"],
                    lambda a: self._run("check_invariants", str(a.get("diff_or_plan", "")))),
            ToolDef("zerogrep_git_archaeology",
                    "Explain why a symbol or code path is written the way it is, from the git history "
                    "(verified commits + citations).",
                    {"symbol_or_question": s}, ["symbol_or_question"],
                    lambda a: self._run("git_archaeology", str(a.get("symbol_or_question", "")))),
        ]

    def usage(self) -> dict[str, Any]:
        # Report Repo-RAM prefix cache-hit rate strictly over warm prefix calls (excluding FocusPack verify_change),
        # while including 100% of verify_change tokens and cost in total savant spend.
        prefix_calls = [c for c in self.calls if c["primitive"] != "verify_change"]
        guard_calls = [c for c in self.calls if c["primitive"] == "verify_change"]
        p = sum(c["prompt_tokens"] for c in prefix_calls)
        c = sum(c["cached_tokens"] for c in prefix_calls)
        p_all = sum(x["prompt_tokens"] for x in self.calls)
        c_all = sum(x["cached_tokens"] for x in self.calls)
        return {"zerogrep_setup": self.setup,
                "savant_calls": len(self.calls), "savant_prompt_tokens": p, "savant_cached_tokens": c,
                "savant_cached_pct": round(100 * c / p, 3) if p else None,
                "savant_cached_pct_all_calls": round(100 * c_all / p_all, 3) if p_all else None,
                "guard_calls": len(guard_calls),
                "guard_ran": self._guard_ran,
                "guard_blocked": self._guard_blocked,
                "guard_verdict": self._guard_verdict,
                "guard_prompt_tokens": sum(x["prompt_tokens"] for x in guard_calls),
                "guard_cost_usd": round(sum(x["cost_usd"] for x in guard_calls), 6),
                "savant_cost_usd": round(sum(x["cost_usd"] for x in self.calls), 6),
                "savant_uncached_equivalent_usd": round(sum(x["uncached_equivalent_usd"] for x in self.calls), 6),
                "unverified_citations_delivered": sum(x["unverified_delivered"] for x in self.calls),
                "zerogrep_calls": self.calls}


class LocateTools:
    """Arm E: ZeroGrep v0.2. One extra tool, `zerogrep_locate`: Snap reads the checkout (and the dependency
    sources), names the files a change touches, ranks functions inside the top files with Snap, and hydrates
    their verbatim bodies from disk + related tests. No Savant call, no warm prefix, nothing kept between tasks."""

    def __init__(self, wt: Path, extras: dict[str, Path], snap: Any) -> None:
        from zerogrep.tools.sweep import SnapSweeper

        self.wt = wt
        self.extras = extras
        self.config = corpus_pack_config(wt, extras)  # the same files Arm B indexes
        self.sweeper = SnapSweeper(snap)
        self.calls: list[dict[str, Any]] = []
        self.briefs: list[dict[str, Any]] = []

    def _locate(self, task: str) -> str:
        from zerogrep.tools.locate import Locator
        from zerogrep.tools.locate_hydrate import hydrate_locate_for_agent
        from zerogrep.tools.scale import narrow_view

        if not task.strip():
            return "error: empty request"
        loc = Locator(self.config, self.sweeper, None)
        view = loc.focus.view(refresh=True)  # re-scanned on every call: the agent's own edits are seen
        loc.focus._view = narrow_view(view, task)
        res = loc.locate(task, deep=False, refresh=False, tag="p3:locate")
        res.files_in_tree = len(view.files)
        try:
            md, hstats = hydrate_locate_for_agent(self.sweeper, view, res, task, self.wt, self.extras, tag="p3:hydrate")
        except Exception as e:  # hydrate failure must never discard a completed locate result
            md = res.to_markdown()
            hstats = {"hydrate_s": 0.0, "hydrate_cost_usd": 0.0, "hydrate_snap_tokens": 0,
                      "hydrate_snap_calls": 0, "error": f"{type(e).__name__}: {e}"[:200]}
        total_cost = res.cost_usd + hstats["hydrate_cost_usd"]
        total_lat = res.latency_s + hstats["hydrate_s"]
        self.calls.append({"primitive": "locate", "cost_usd": round(total_cost, 6), "latency_s": round(total_lat, 3),
                           "files_in_tree": len(view.files), "files_swept": res.files_total,
                           "snap_input_tokens": res.snap.input_tokens + hstats["hydrate_snap_tokens"],
                           "snap_calls": res.snap.snap_calls + hstats["hydrate_snap_calls"],
                           "hydrate": hstats, "files": res.paths, "error": res.error})
        self.briefs.append({"primitive": "locate", "markdown": md})
        return md

    def defs(self) -> list[Any]:
        from benchmarks.rg_agent import ToolDef

        return [ToolDef("zerogrep_locate",
                        "Ask which files and functions a change touches. A fast model scores every file in the "
                        "repository and its dependency sources, ranks functions in the top files, and returns "
                        "verbatim disk-hydrated function bodies plus related tests. Takes seconds.",
                        {"task": {"type": "string"}}, ["task"], lambda a: self._locate(str(a.get("task", ""))))]

    def usage(self) -> dict[str, Any]:
        return {"snap_cost_usd": round(sum(c["cost_usd"] for c in self.calls), 6), "zerogrep_calls": self.calls,
                "zerogrep_setup": None}


def point_session_at(session: Any, wt: Path, extras: dict[str, Path]) -> None:
    """Keep the pinned base snapshot; diff the tail against `wt` and the task's dependency versions."""
    session.config.root = Path(wt).resolve()
    for er in session.config.extra_repos:
        if er.name in extras:
            er.path = Path(extras[er.name]).resolve()


def ensure_base_state(primary: Path, extras: dict[str, Path]) -> Path:
    from zerogrep.cache.delta_tail import RepoRAMSession

    base = STATE_DIR / "_base"
    if not (base / "session.json").is_file():
        log("packing the pinned corpus for Arm C (one-time) ...")
        RepoRAMSession.create(corpus_pack_config(primary, extras), base)
    return base


# --------------------------------------------------------------------------------------
# One run
# --------------------------------------------------------------------------------------
def _exec_meta(executor: Any) -> dict[str, Any]:
    return {"provider": getattr(executor, "provider", "?"), "model": getattr(executor, "model", "?"),
            "modeled_model": DEFAULT_ANTHROPIC_EXECUTOR_MODEL}


def run_one(task: dict[str, Any], arm: str, make_exec: Any, shared: dict[str, Any], zg_effort: str,
            write_trace: bool = True) -> dict[str, Any]:
    from benchmarks.rag_baseline import HybridRAG
    from benchmarks.rg_agent import RepoTools, ToolDef, first_call_rule, run_agent

    wt = checkout(FASTAPI, ref=task["base_commit"], label=f"p3-{task['id']}-{arm}", fresh=True)
    extras = task_extras(task)
    repo_tools = RepoTools(wt, extras, python=venv_for(wt))
    defs = repo_tools.defs(BASE_TOOLS)
    zg = None
    setup_s = 0.0
    if arm == "B":
        t0 = time.perf_counter()
        rag = HybridRAG.from_config(corpus_pack_config(wt, extras))
        setup_s = time.perf_counter() - t0
        defs.append(ToolDef("rag_search", "Hybrid BM25 + TF-IDF search over the repository and dependency sources; "
                            "returns the top matching code chunks with line numbers.",
                            {"query": {"type": "string"}}, ["query"], lambda a: rag.search_tool(str(a.get("query", "")))))
    elif arm == "D":
        defs += repo_tools.defs(STRUCTURAL_TOOLS)
    elif arm == "C":
        zg = ZeroGrepTools(wt, extras, shared["base_state"], STATE_DIR / f"{task['id']}-C", shared["savant"],
                           shared["snap"], shared["ledger"], zg_effort, task_prompt=task["prompt"])
        setup_s = zg.setup_s
        defs += zg.defs(repo_tools.edits)
    elif arm == "E":
        zg = LocateTools(wt, extras, shared["snap"])
        defs += zg.defs()
    defs.append(ToolDef("finish", "Call when the fix is complete (hidden tests run afterwards).",
                        {"summary": {"type": "string"}}, ["summary"], lambda a: "ok"))
    executor = make_exec()
    user = f"<issue>\n{task['prompt']}\n</issue>"
    first = first_tools_for(arm, defs)
    if first:
        # Same rule for every arm that has extra tools: its first action uses one of them (the agent writes the
        # query); every later turn is free. Enforced by the action schema; stated in the task text as well.
        user += "\n\n" + first_call_rule(first)
        if hasattr(executor, "first_tools"):
            executor.first_tools = first
    def zg_cost() -> float:  # what the arm's own tool has spent so far: Savant for Arm C, Snap for Arm E
        u = zg.usage()
        return (u.get("savant_cost_usd") or 0.0) + (u.get("snap_cost_usd") or 0.0)

    run = run_agent(executor, SYSTEM, user, defs, max_turns=MAX_TURNS, extra_cost=zg_cost if zg else None)
    try:
        final_diff = git(wt, "diff", "HEAD", "--", ":(exclude)tests/")[:40_000]
    except Exception:
        final_diff = ""
    g = grade(task, wt)
    cats = run.by_category
    calls = run.tool_calls or 0
    zu = zg.usage() if zg else {}
    modeled = sonnet_cost_usd(run.input_tokens, run.output_tokens, run.cached_input_tokens)
    exec_cost = run.cost_usd
    warm_tool_cost = (zu.get("savant_cost_usd") or 0.0) + (zu.get("snap_cost_usd") or 0.0)
    cold_setup_cost = float((zu.get("zerogrep_setup") or {}).get("cold_setup_cost_usd") or 0.0)
    steady_state_warm = (exec_cost if exec_cost is not None else modeled) + warm_tool_cost
    total_incl_cold = steady_state_warm + cold_setup_cost
    modeled_sonnet_total = modeled + warm_tool_cost
    modeled_sonnet_total_incl_cold = modeled_sonnet_total + cold_setup_cost
    run.events.append({"t": run.wall_clock_s, "turn": run.turns, "type": "pytest", "tool": "pytest",
                       "category": "-", "summary": f"hidden tests: F2P {g['f2p_passed']}/{g['f2p_total']}, "
                                                   f"P2P {g['p2p_passed']}/{g['p2p_total']}",
                       "cost_usd_cum": round(steady_state_warm, 6), "passed": g["passed"]})
    rec = {
        "task_id": task["id"], "arm": arm, **g,
        "turns": run.turns, "tool_calls": calls, "finished": run.finished,
        "bookkeeping_calls": cats.get("BOOKKEEPING", 0), "retrieval_calls": cats.get("RETRIEVAL", 0),
        "execution_calls": cats.get("EXECUTION", 0),
        "bookkeeping_pct": round(100 * cats.get("BOOKKEEPING", 0) / calls, 2) if calls else 0.0,
        "retrieval_inclusive_pct": round(100 * (cats.get("BOOKKEEPING", 0) + cats.get("RETRIEVAL", 0)) / calls, 2)
        if calls else 0.0,
        "wall_clock_s": round(run.wall_clock_s, 2), "setup_s": round(setup_s, 2),
        "executor_input_tokens": run.input_tokens, "executor_cached_input_tokens": run.cached_input_tokens,
        "executor_output_tokens": run.output_tokens, "executor_cost_usd": exec_cost,
        "modeled_sonnet_cost_usd": round(modeled, 6),
        "modeled_sonnet_total_usd": round(modeled_sonnet_total, 6),
        "modeled_sonnet_total_incl_cold_setup_usd": round(modeled_sonnet_total_incl_cold, 6),
        "savant_prompt_tokens": zu.get("savant_prompt_tokens", 0), "savant_cached_tokens": zu.get("savant_cached_tokens", 0),
        "savant_cached_pct": zu.get("savant_cached_pct"),
        "savant_cached_pct_all_calls": zu.get("savant_cached_pct_all_calls"),
        "guard_calls": zu.get("guard_calls", 0), "guard_ran": zu.get("guard_ran", False),
        "guard_blocked": zu.get("guard_blocked", False), "guard_verdict": zu.get("guard_verdict"),
        "guard_prompt_tokens": zu.get("guard_prompt_tokens", 0), "guard_cost_usd": zu.get("guard_cost_usd", 0.0),
        "savant_cost_usd": zu.get("savant_cost_usd", 0.0),
        "savant_uncached_equivalent_usd": zu.get("savant_uncached_equivalent_usd", 0.0),
        "snap_cost_usd": zu.get("snap_cost_usd", 0.0),
        "cold_setup_cost_usd": round(cold_setup_cost, 6),
        "steady_state_warm_cost_usd": round(steady_state_warm, 6),
        "total_cost_incl_cold_setup_usd": round(total_incl_cold, 6),
        "total_cost_usd": round(steady_state_warm, 6),
        "total_cost_basis": "executor_actual" if exec_cost is not None else "executor_modeled_sonnet",
        "unverified_citations_delivered": zu.get("unverified_citations_delivered") if zg else None,
        "zerogrep_calls": zu.get("zerogrep_calls", []), "zerogrep_setup": zu.get("zerogrep_setup"),
        "edits": repo_tools.edits, "error": run.error, "executor": _exec_meta(executor),
        "trace": f"results/traces/{task['id']}__{arm}.json",
    }
    if not write_trace:
        return rec
    TRACES_DIR.mkdir(parents=True, exist_ok=True)
    (TRACES_DIR / f"{task['id']}__{arm}.json").write_text(json.dumps({
        "task_id": task["id"], "arm": arm, "title": task["subject"], "kind": task["kind"], "events": run.events,
        "briefs": getattr(zg, "briefs", []) if zg else [], "final_diff": final_diff,
        "final": {"passed": g["passed"], "f2p_pass": g["f2p_pass"], "p2p_pass": g["p2p_pass"],
                  "wall_clock_s": rec["wall_clock_s"], "total_cost_usd": rec["total_cost_usd"]}}, indent=1) + "\n")
    return rec


# --------------------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------------------
def summarize(runs: list[dict[str, Any]], arms: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm in arms:
        rs = [r for r in runs if r["arm"] == arm]
        if not rs:
            continue
        calls = sum(r["tool_calls"] for r in rs)
        passed = stat([1.0 if r["passed"] else 0.0 for r in rs])
        reads = stat([r["bookkeeping_calls"] for r in rs])
        prompt = sum(r["savant_prompt_tokens"] for r in rs)
        cold = sum(r.get("cold_setup_cost_usd") or 0.0 for r in rs)
        warm = sum(r.get("steady_state_warm_cost_usd", r["total_cost_usd"]) for r in rs)
        incl = sum(r.get("total_cost_incl_cold_setup_usd", r["total_cost_usd"] + (r.get("cold_setup_cost_usd") or 0.0))
                   for r in rs)
        sonnet_total = sum(
            r.get("modeled_sonnet_total_usd",
                  r["modeled_sonnet_cost_usd"] + (r.get("savant_cost_usd") or 0.0) + (r.get("snap_cost_usd") or 0.0))
            for r in rs
        )
        sonnet_total_incl = sum(
            r.get("modeled_sonnet_total_incl_cold_setup_usd",
                  r["modeled_sonnet_cost_usd"] + (r.get("savant_cost_usd") or 0.0) + (r.get("snap_cost_usd") or 0.0)
                  + (r.get("cold_setup_cost_usd") or 0.0))
            for r in rs
        )
        out[arm] = {
            "n": len(rs),
            "pass_at_1": passed["mean"], "pass_at_1_ci95": passed["ci95"],
            "passed": sum(1 for r in rs if r["passed"]),
            "mean_read_tool_calls": reads["mean"], "mean_read_tool_calls_ci95": reads["ci95"],
            "bookkeeping_step_pct": round(100 * sum(r["bookkeeping_calls"] for r in rs) / calls, 2) if calls else 0.0,
            "retrieval_inclusive_step_pct": round(100 * sum(r["bookkeeping_calls"] + r["retrieval_calls"] for r in rs)
                                                  / calls, 2) if calls else 0.0,
            "mean_retrieval_calls": stat([r["retrieval_calls"] for r in rs])["mean"],
            "mean_total_turns": stat([r["turns"] for r in rs])["mean"],
            "mean_wall_clock_s": stat([r["wall_clock_s"] for r in rs])["mean"],
            "mean_setup_s": stat([r.get("setup_s") or 0.0 for r in rs])["mean"],
            "executor_tokens_used": sum(r["executor_input_tokens"] + r["executor_output_tokens"] for r in rs),
            "savant_cached_pct": round(100 * sum(r["savant_cached_tokens"] for r in rs) / prompt, 3) if prompt else None,
            "cold_setup_cost_usd": round(cold, 6),
            "steady_state_warm_cost_usd": round(warm, 6),
            "total_cost_incl_cold_setup_usd": round(incl, 6),
            "total_cost_usd": round(warm, 6),
            "modeled_sonnet_cost_usd": round(sum(r["modeled_sonnet_cost_usd"] for r in rs), 6),
            "modeled_sonnet_total_usd": round(sonnet_total, 6),
            "modeled_sonnet_total_incl_cold_setup_usd": round(sonnet_total_incl, 6),
            "savant_cost_usd": round(sum(r["savant_cost_usd"] or 0 for r in rs), 6),
            "snap_cost_usd": round(sum(r.get("snap_cost_usd") or 0 for r in rs), 6),
            "unverified_citations_delivered": (sum(r["unverified_citations_delivered"] or 0 for r in rs)
                                               if arm == "C" else None),
            "errors": sum(1 for r in rs if r.get("error")),
        }
    a, c = out.get("A"), out.get("C")
    if a and c and a["mean_read_tool_calls"]:
        out["read_call_reduction_pct_C_vs_A"] = round(
            100 * (1 - c["mean_read_tool_calls"] / a["mean_read_tool_calls"]), 2)
    for other in ("B", "D", "E"):
        o = out.get(other)
        if a and o and a["mean_read_tool_calls"]:
            out[f"read_call_reduction_pct_{other}_vs_A"] = round(
                100 * (1 - o["mean_read_tool_calls"] / a["mean_read_tool_calls"]), 2)
    return out


def _task_public(t: dict[str, Any]) -> dict[str, Any]:
    return {"id": t["id"], "kind": t["kind"], "title": t["subject"], "prompt": t["prompt"], "commit": t["commit"],
            "base_commit": t["base_commit"], "source_files": t["source_files"], "test_files": t["test_files"],
            "f2p": t["f2p"], "n_f2p": len(t["f2p"]), "p2p_scope": t["p2p_scope"], "n_p2p": t["p2p_count"],
            "p2p_in_touched_files": t["p2p_in_touched_files"], "env_failures": t.get("env_failures", []),
            "runtime": t.get("runtime", {}), "issue_text_added": t.get("issue_text_added", False),
            "validation": t["validation"]}


def offline_delta_sizes(tasks: list[dict[str, Any]], primary: Path, extras: dict[str, Path]) -> dict[str, Any]:
    """Diff-tail size each Arm C task would start with (pin snapshot -> task base). Local, no API."""
    from zerogrep.cache.delta_tail import RepoRAMSession

    base = ensure_base_state(primary, extras)
    out = {}
    for t in tasks:
        wt = checkout(FASTAPI, ref=t["base_commit"], label="p3-validate", fresh=True)
        s = RepoRAMSession.load(base, compaction_threshold=10**9, max_deltas=10**6)  # measure only
        point_session_at(s, wt, task_extras(t))
        d = s.refresh()
        out[t["id"]] = {"delta_tokens": d.tokens if d else 0, "changed_files": len(d.changed_files) if d else 0,
                        "base_tokens": s.base_tokens, "compaction_threshold": COMPACTION_THRESHOLD_TOKENS,
                        "arm_c_compacts": (d.tokens if d else 0) > COMPACTION_THRESHOLD_TOKENS}
        log(f"  {t['id']}: diff tail {out[t['id']]['delta_tokens']:,} tokens over "
            f"{out[t['id']]['changed_files']} files (prefix {s.base_tokens:,})")
    return out


# --------------------------------------------------------------------------------------
# Offline harness self-check (no API): the real runner + grader with scripted executors
# --------------------------------------------------------------------------------------
class _ScriptedExecutor:
    """Calls one search tool, optionally applies the upstream fix to the checkout, then finishes."""

    def __init__(self, task: dict[str, Any], arm: str, apply_fix: bool, search: tuple[str, dict[str, Any]]) -> None:
        self.task, self.arm, self.apply_fix, self.search = task, arm, apply_fix, search
        self.provider, self.model = "selfcheck", "oracle" if apply_fix else "noop"
        self.n = 0

    def start(self, system: str, user: str, tools: list[Any]) -> None:
        self.n = 0

    def step(self) -> Any:
        from benchmarks.rg_agent import ExecTurn, ToolCall

        self.n += 1
        if self.n == 1:
            return ExecTurn([ToolCall("c1", self.search[0], self.search[1])], "", "tool_use")
        if self.apply_fix:
            wt = checkout_path(self.task, self.arm)
            for f in self.task["source_files"]:
                if self.task["file_status"].get(f) == "D":
                    (wt / f).unlink(missing_ok=True)
                else:
                    git(wt, "checkout", self.task["commit"], "--", f)
        return ExecTurn([ToolCall("c2", "finish", {"summary": "self-check"})], "", "tool_use")

    def add_results(self, results: list[Any]) -> None:
        self.last_results = results

    def nudge(self, text: str) -> None:
        pass


def checkout_path(task: dict[str, Any], arm: str) -> Path:
    from benchmarks.common import WORKTREES_DIR

    return WORKTREES_DIR / f"{FASTAPI.name}@p3-{task['id']}-{arm}"


def harness_selfcheck(task: dict[str, Any]) -> dict[str, Any]:
    """No-op agent (with rag_search) must FAIL the hidden tests; oracle agent (upstream fix) must PASS."""
    out: dict[str, Any] = {"task_id": task["id"]}
    for name, arm, fix, search in (("noop_B", "B", False, ("rag_search", {"query": task["subject"]})),
                                   ("oracle_A", "A", True, ("rg", {"pattern": "def ", "path": "fastapi"}))):
        t0 = time.perf_counter()
        rec = run_one(task, arm, lambda n=name, a=arm, f=fix, s=search: _ScriptedExecutor(task, a, f, s), {},
                      "high", write_trace=False)
        out[name] = {k: rec[k] for k in ("passed", "f2p_passed", "f2p_total", "p2p_passed", "p2p_total",
                                         "broken_tests", "tool_calls", "bookkeeping_calls", "retrieval_calls",
                                         "setup_s", "error")}
        out[name]["seconds"] = round(time.perf_counter() - t0, 1)
        log(f"  self-check {name}: passed={rec['passed']} F2P {rec['f2p_passed']}/{rec['f2p_total']} "
            f"P2P {rec['p2p_passed']}/{rec['p2p_total']}")
    out["ok"] = (out["noop_B"]["passed"] is False and out["oracle_A"]["passed"] is True)
    return out


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--quick", action="store_true", help=f"tasks {', '.join(QUICK_TASKS)} only")
    mode.add_argument("--full", action="store_true")
    ap.add_argument("--validate", action="store_true", help="rebuild + verify the task set (offline)")
    ap.add_argument("--selfcheck", action="store_true",
                    help="offline harness self-check on the first task (no-op agent fails, oracle passes)")
    ap.add_argument("--offline", action="store_true", help="never call any API")
    ap.add_argument("--arms", default=",".join(ARMS + V2_ARMS))
    ap.add_argument("--tasks", default="", help="comma-separated task ids (default: all / quick set)")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--zg-effort", default="auto", choices=["auto", "low", "high", "max"])
    ap.add_argument("--executor-provider", default=None, choices=[None, "anthropic", "openai", "subq"])
    ap.add_argument("--executor-model", default=None)
    args = ap.parse_args(argv)

    if args.validate or not TASKS_FILE.is_file():
        build_tasks()
    tasks = load_tasks()
    primary, extras = flagship_checkout()
    if args.quick:
        tasks = [t for t in tasks if t["id"] in QUICK_TASKS]
    if args.tasks:
        keep = set(args.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
    arms = [a for a in args.arms.split(",") if a in ARMS + V2_ARMS]
    mode_name = "quick" if args.quick else "full"
    config = {"max_turns": MAX_TURNS, "arms": list(ARMS + V2_ARMS), "base_tools": BASE_TOOLS,
              "structural_tools": STRUCTURAL_TOOLS,
              "v2_arms": {"E": "A + zerogrep_locate (v0.2, Snap only, function-ranked + disk-hydrated bodies + "
                               "related_tests, no warm prefix). Added and run after arms A-D, under the same harness fingerprint."},
              "arm_c_rev": ARM_C_REV,
              "arm_e_rev": ARM_E_REV,
              "arm_c_note": "Arm C uses fixed Gate 2 adjudicator, AST-hydrated function snippets (context=20, 6K token "
                            "budget), low-effort surgical_brief, explicit separation of one-time cold rebase warmup cost "
                            "from steady-state warm query cost, and pytest --dist loadgroup matching FastAPI's scripts/test.sh "
                            "(verified across all failed A/B/D/C worktrees).",
              "harness_fingerprint": harness_fingerprint(), "zg_effort": args.zg_effort,
              "savant_model": SAVANT_MODEL, "snap_model": SNAP_MODEL,
              "test_runtime": "per-task venv from fastapi's uv.lock at the task base (see tasks[].runtime)",
              "system_prompt": SYSTEM}
    corpus = {"repos": corpus_info(primary, extras)}

    from zerogrep.config import Settings

    s = Settings.from_env(REPO_ROOT)
    live = not args.offline and require_key()
    if not live:
        log("SUBQ_API_KEY not set (or --offline): writing the validated task set only; no agent runs.")
        deltas = offline_delta_sizes(tasks, primary, extras)
        check = harness_selfcheck(tasks[0]) if args.selfcheck and tasks else None
        data = envelope(3, "offline_only", mode_name, corpus, config)
        data.update({"executor": None, "tasks": [_task_public(t) for t in tasks], "runs": [], "summary": {},
                     "offline_diff_tail": deltas, "harness_selfcheck": check,
                     "note": "Agent runs need SUBQ_API_KEY (Arm C, and the executor unless ANTHROPIC_API_KEY or "
                             "OPENAI_API_KEY is set). Task validity (F2P/P2P) above is measured locally."})
        write_result("pillar3_live_agent.json", data)
        return

    from benchmarks.rg_agent import make_executor
    from zerogrep.clients.savant import SavantClient
    from zerogrep.clients.snap import SnapClient
    from zerogrep.telemetry.ledger import Ledger

    ledger = Ledger(CACHE_DIR / "ledgers" / "pillar3.jsonl")
    shared: dict[str, Any] = {"ledger": ledger, "savant": SavantClient(s, ledger=ledger),
                              "snap": SnapClient(s, ledger=ledger)}

    def make_exec() -> Any:
        return make_executor(args.executor_provider, args.executor_model)

    probe = make_exec()
    exec_meta = _exec_meta(probe)
    ck = Checkpoint(f"pillar3_{exec_meta['provider']}_{exec_meta['model']}_{harness_fingerprint()}".replace("/", "_"),
                    resume=args.resume)
    setup: dict[str, Any] = {}
    prior = RESULTS_DIR / "pillar3_live_agent.json"
    if "C" in arms and all(ck.get(_ck_key(t["id"], "C")) is not None for t in tasks):
        # every Arm C run is in the checkpoint: no warm-up call; keep the setup the earlier run recorded
        setup = json.loads(prior.read_text()).get("setup", {}) if prior.is_file() else {}
    elif "C" in arms:
        shared["base_state"] = ensure_base_state(primary, extras)
        from zerogrep.cache.delta_tail import RepoRAMSession
        from zerogrep.tools.primitives import ZeroGrepEngine

        warm_session = RepoRAMSession.load(shared["base_state"])
        eng = ZeroGrepEngine(primary, extras, state_dir=STATE_DIR / "_warm", savant=shared["savant"],
                             session=warm_session, pack_config=warm_session.config, ledger=ledger, use_snap=False,
                             stream=True)
        log("warming Savant prefix cache with the pinned corpus ...")
        w = eng.warm()
        setup = {"warm_prompt_tokens": w.usage.prompt_tokens, "warm_cached_tokens": w.usage.cached_tokens,
                 "warm_cost_usd": round(w.cost_usd, 6), "warm_latency_s": round(w.latency_s, 2),
                 "prefix_sha256": warm_session.prefix_sha256()}
    elif prior.is_file():
        setup = json.loads(prior.read_text()).get("setup", {})

    runs: list[dict[str, Any]] = []
    for t in tasks:
        for arm in arms:
            key = _ck_key(t["id"], arm)
            got = ck.get(key)
            if got is None:
                log(f"{t['id']} [{t['kind']}] arm {arm}: {t['subject'][:70]}")
                try:
                    got = run_one(t, arm, make_exec, shared, args.zg_effort)
                except Exception as e:  # recorded, never silently dropped
                    got = {"task_id": t["id"], "arm": arm, "passed": False, "f2p_pass": False, "p2p_pass": False,
                           "turns": 0, "tool_calls": 0, "bookkeeping_calls": 0, "retrieval_calls": 0,
                           "execution_calls": 0, "wall_clock_s": 0.0, "setup_s": 0.0, "executor_input_tokens": 0,
                           "executor_cached_input_tokens": 0, "executor_output_tokens": 0,
                           "executor_cost_usd": None, "modeled_sonnet_cost_usd": 0.0,
                           "modeled_sonnet_total_usd": 0.0, "modeled_sonnet_total_incl_cold_setup_usd": 0.0,
                           "savant_prompt_tokens": 0, "savant_cached_tokens": 0, "savant_cached_pct": None,
                           "savant_cost_usd": 0.0, "snap_cost_usd": 0.0, "cold_setup_cost_usd": 0.0,
                           "steady_state_warm_cost_usd": 0.0, "total_cost_incl_cold_setup_usd": 0.0,
                           "total_cost_usd": 0.0, "unverified_citations_delivered": None,
                           "error": f"{type(e).__name__}: {e}"[:500]}
                ck.put(key, got)
                log(f"  -> passed={got['passed']} turns={got['turns']} read_calls={got['bookkeeping_calls']} "
                    f"warm=${got.get('steady_state_warm_cost_usd', got['total_cost_usd']):.4f} "
                    f"cold_setup=${got.get('cold_setup_cost_usd', 0.0):.4f} err={got.get('error')}")
            runs.append(got)
    # Merge untouched checkpointed runs for any other arms so `--arms C` preserves A, B, D, E baselines.
    seen = {(r["task_id"], r["arm"]) for r in runs}
    for t in tasks:
        for arm in ARMS + V2_ARMS:
            if (t["id"], arm) in seen:
                continue
            hit = ck.get(_ck_key(t["id"], arm))
            if hit is not None:
                runs.append(hit)
                seen.add((t["id"], arm))
    order = {t["id"]: i for i, t in enumerate(tasks)}
    arm_order = {a: i for i, a in enumerate(ARMS + V2_ARMS)}
    runs.sort(key=lambda r: (order.get(r["task_id"], 999), arm_order.get(r["arm"], 999)))
    present_arms = [a for a in ARMS + V2_ARMS if any(r["arm"] == a for r in runs)]
    config["arms"] = present_arms
    summary = summarize(runs, present_arms)
    complete = len(runs) == len(tasks) * len(present_arms) and not any(r.get("error") for r in runs)
    data = envelope(3, "measured" if complete else "partial", mode_name, corpus, config)
    data.update({"executor": exec_meta, "setup": setup, "tasks": [_task_public(t) for t in tasks], "runs": runs,
                 "summary": summary, "ledger": str(ledger.path)})
    write_result("pillar3_live_agent.json", data)
    log(f"wrote results/pillar3_live_agent.json ({data['status']})")
    for arm in present_arms:
        sm = summary.get(arm)
        if sm:
            log(f"  {arm}: pass@1={sm['pass_at_1']} read_calls={sm['mean_read_tool_calls']} "
                f"warm_cost=${sm['steady_state_warm_cost_usd']} incl_cold=${sm['total_cost_incl_cold_setup_usd']} "
                f"sonnet_total=${sm['modeled_sonnet_total_usd']}")


if __name__ == "__main__":
    main()
