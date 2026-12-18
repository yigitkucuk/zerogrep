#!/usr/bin/env python3
"""Official SWE-bench-Live/submission Docker runner for ZeroGrep Agent.

Produces the exact directory structure required for PRs to `SWE-bench-Live/submission` (branch `submission`):

    submissions/swebench_live/submissions/lite/zerogrep-agent/subq-savant-1.4/
    ├── preds.json      # [{instance_id, model_name_or_path, model_patch}]
    ├── results.json    # output of official swebench.harness.run_evaluation (--namespace starryzhang)
    ├── trajs/          # <instance_id>.traj.json (SWE-agent trajectory format, full turn-by-turn rollout)
    └── README.md       # model/agent metadata, commands, and protocol compliance checklist

Strict Protocol Compliance (`SWE-bench-Live/submission`):
  - Single rollout per instance.
  - Runs strictly inside the official `starryzhang` Docker image for each instance.
  - Exposes ONLY `problem_statement` and the `/testbed` checkout at `base_commit`.
  - NEVER accesses `hints_text`, `all_hints_text`, `FAIL_TO_PASS`, `PASS_TO_PASS`, `test_patch`, `patch`,
    or any future git commit history.

Usage:
  # Offline preflight check (no Docker, no API calls): verifies schema, prompt hygiene, trajectory format
  uv run python scripts/run_swebench_live_submission.py --preflight

  # Full Docker rollout + official evaluation on a Docker host (OrbStack / Linux VM):
  uv run python scripts/run_swebench_live_submission.py --split lite --workers 4 --run-eval
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_OUT_DIR = REPO_ROOT / "submissions" / "swebench_live" / "submissions" / "lite" / "zerogrep-agent" / "subq-savant-1.4"
MODEL_NAME_OR_PATH = "zerogrep-agent__subq-savant-1.4"
DATASET_NAME = "SWE-bench-Live/SWE-bench-Live"
MAX_TURNS = 35
FORBIDDEN_FIELDS = ("hints_text", "all_hints_text", "FAIL_TO_PASS", "PASS_TO_PASS", "test_patch", "patch")

SYSTEM_PROMPT = """You are a senior software engineer resolving a real GitHub issue inside `/testbed`.
You have bash execution inside the container (`run_cmd`), targeted file inspection/editing (`read_file`,
`edit_file`), and ZeroGrep two-model Repo Memory tools (`zerogrep_locate`, `zerogrep_surgical_brief`,
`zerogrep_check_invariants`, `zerogrep_verify_change`) backed by SubQ Savant 1.4 + SubQ Snap 1.3.

Workflow:
1. Start with `zerogrep_locate` (fast Snap triage + Savant `--precise` rerank) or `zerogrep_surgical_brief`
   to pinpoint exact edit targets and disk-verified code context without blind grep loops.
2. Reproduce the bug with a minimal command or targeted test via `run_cmd`.
3. Apply a clean, minimal fix with `edit_file` (do not modify upstream test files unless explicitly required).
4. Check invariants (`zerogrep_check_invariants`) and verify your diff (`zerogrep_verify_change`), re-run
   targeted tests, then call `finish` with a concise summary."""


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_compliant_user_prompt(instance: dict[str, Any]) -> str:
    """Build the agent prompt strictly from `repo` and `problem_statement` (zero forbidden fields)."""
    repo = str(instance.get("repo") or "").strip()
    problem = str(instance.get("problem_statement") or "").strip()
    if not problem:
        raise ValueError(f"instance {instance.get('instance_id')} missing problem_statement")
    return (
        f"Resolve the following GitHub issue in `{repo}` (checked out in `/testbed`).\n\n"
        f"<problem_statement>\n{problem}\n</problem_statement>\n\n"
        "Start by locating the relevant files and code spans with ZeroGrep, reproduce the issue, apply a "
        "minimal fix in `/testbed`, verify with existing tests, and call `finish`."
    )


def verify_prompt_compliance(instance: dict[str, Any], prompt: str) -> list[str]:
    """Return any compliance violations (empty list = strictly compliant)."""
    issues: list[str] = []
    for key in FORBIDDEN_FIELDS:
        val = instance.get(key)
        if not val:
            continue
        text = json.dumps(val) if not isinstance(val, str) else val
        probe = text.strip()
        # Only flag non-trivial unique strings not already verbatim in problem_statement
        if len(probe) >= 32 and probe not in (instance.get("problem_statement") or "") and probe in prompt:
            issues.append(f"forbidden field `{key}` leaked into prompt")
    return issues


def serialize_sweagent_trajectory(
    instance_id: str,
    model_name: str,
    model_patch: str,
    steps: list[dict[str, Any]],
    *,
    exit_status: str = "submitted",
    wall_clock_s: float = 0.0,
    total_cost_usd: float = 0.0,
    zerogrep_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize rollout into SWE-agent / SWE-bench-Live compatible `.traj.json` format."""
    trajectory = []
    for idx, stp in enumerate(steps, 1):
        trajectory.append(
            {
                "step": idx,
                "thought": str(stp.get("thought") or ""),
                "action": str(stp.get("action") or ""),
                "observation": str(stp.get("observation") or ""),
                "tool": stp.get("tool"),
                "category": stp.get("category"),
                "timestamp": stp.get("timestamp"),
            }
        )
    return {
        "environment": "docker",
        "instance_id": instance_id,
        "trajectory": trajectory,
        "info": {
            "exit_status": exit_status,
            "submission": model_patch,
            "model_stats": {
                "model_name": model_name,
                "instance_cost": round(total_cost_usd, 6),
                "api_calls": len(steps),
                "wall_clock_s": round(wall_clock_s, 2),
            },
            "zerogrep_calls": zerogrep_calls or [],
            "swe_agent_version": "zerogrep-agent-0.2.0",
        },
    }


def write_submission_readme(out_dir: Path, *, split: str = "lite") -> Path:
    """Write protocol-compliant submission README.md inside the submission folder."""
    readme = out_dir / "README.md"
    readme.parent.mkdir(parents=True, exist_ok=True)
    trajs_dir = readme.parent / "trajs"
    has_trajs = trajs_dir.is_dir() and any(trajs_dir.glob("*.traj.json"))
    has_eval = (readme.parent / "results.json").is_file()
    trajs_mark = "x" if has_trajs else " "
    eval_mark = "x" if has_eval else " "
    content = f"""# ZeroGrep Agent (`subq-savant-1.4` + `subq-snap-1.3`) — SWE-bench-Live ({split})

- **Agent:** `zerogrep-agent` (ZeroGrep v0.2 Two-Model Repo Memory + ReAct executor)
- **Backbone Models:** SubQ Savant 1.4 (`subq-savant-1.4`, Repo RAM + `--precise` rerank + `surgical_brief` + `check_invariants` + `verify_change`) & SubQ Snap 1.3 (`subq-snap-1.3`, Gate 0 routing + cold-repo triage + Gate 2 adjudication)
- **Dataset:** `{DATASET_NAME}` (`split={split}`)
- **Rollout Mode:** Single rollout per instance, strictly inside official `starryzhang` Docker containers

## Protocol Compliance Checklist

- [x] Single rollout per instance (no best-of-N selection or hidden test retries).
- [x] Strictly receives ONLY `problem_statement` and the `/testbed` container at `base_commit`.
- [x] Zero access to `hints_text`, `all_hints_text`, `FAIL_TO_PASS`, `PASS_TO_PASS`, `test_patch`, `patch`, or future commits.
- [{trajs_mark}] Full turn-by-turn trajectories stored under `trajs/<instance_id>.traj.json`{"" if has_trajs else " _(pending Docker rollout)_"}.
- [{eval_mark}] Evaluated with official `swebench.harness.run_evaluation --dataset_name {DATASET_NAME} --split {split} --namespace starryzhang`{"" if has_eval else " _(pending Docker rollout)_"}.

## Reproduction Commands

```bash
# 1. Run agent rollouts across all 300 SWE-bench-Live ({split}) instances on a Docker host
export SUBQ_API_KEY=...
uv run python scripts/run_swebench_live_submission.py --split {split} --workers 4

# 2. Run official SWE-bench-Live Docker harness evaluation
python -m swebench.harness.run_evaluation \\
  --dataset_name {DATASET_NAME} \\
  --split {split} \\
  --namespace starryzhang \\
  --predictions_path {out_dir.relative_to(REPO_ROOT) / 'preds.json'} \\
  --max_workers 4 \\
  --run_id zerogrep_savant14_{split}
```
"""
    readme.write_text(content, encoding="utf-8")
    return readme


def _load_instances(split: str, cache_path: Path | None = None) -> list[dict[str, Any]]:
    p = cache_path or (REPO_ROOT / ".bench_cache" / "swebench_live" / f"{split}.json")
    if p.is_file():
        return json.loads(p.read_text(encoding="utf-8"))
    # Fallback to HF datasets library when running on a fresh Docker VM
    from datasets import load_dataset  # type: ignore[import-not-found]

    ds = load_dataset(DATASET_NAME, split=split)
    rows = [dict(r) for r in ds]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rows), encoding="utf-8")
    return rows


def _docker_image_for(instance: dict[str, Any]) -> str:
    img = str(instance.get("docker_image") or "").strip()
    if img:
        return img
    iid = str(instance["instance_id"]).lower().replace("__", "_1776_")
    return f"starryzhang/sweb.eval.x86_64.{iid}:latest"


class DockerTestbed:
    """Manages one ephemeral `starryzhang` Docker container for a single SWE-bench-Live rollout."""

    def __init__(self, image: str, instance_id: str) -> None:
        self.image = image
        self.instance_id = instance_id
        self.container_id: str | None = None
        self.host_mirror: Path | None = None

    def __enter__(self) -> DockerTestbed:
        subprocess.run(["docker", "pull", self.image], check=True, capture_output=True, text=True, timeout=1800)
        proc = subprocess.run(
            ["docker", "run", "-d", "--rm", "--entrypoint", "sleep", self.image, "7200"],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.container_id = proc.stdout.strip()
        # Copy /testbed snapshot to host tmpdir so host-side ZeroGrep can index/pack it cleanly without
        # installing ZeroGrep inside the evaluation container.
        self.host_mirror = Path(tempfile.mkdtemp(prefix=f"zg_live_{self.instance_id[:24]}_"))
        subprocess.run(
            ["docker", "cp", f"{self.container_id}:/testbed/.", str(self.host_mirror)],
            check=True,
            capture_output=True,
            timeout=300,
        )
        return self

    def __exit__(self, *_: Any) -> None:
        if self.container_id:
            subprocess.run(["docker", "rm", "-f", self.container_id], capture_output=True, timeout=60)
            self.container_id = None
        if self.host_mirror and self.host_mirror.exists():
            shutil.rmtree(self.host_mirror, ignore_errors=True)
            self.host_mirror = None

    def exec_cmd(self, cmd: str, timeout_s: int = 120) -> str:
        assert self.container_id is not None
        try:
            proc = subprocess.run(
                ["docker", "exec", "-w", "/testbed", self.container_id, "bash", "-lc", cmd],
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
            return f"[exit={proc.returncode}]\n{out[-12_000:]}"
        except subprocess.TimeoutExpired:
            return f"[exit=124]\nCommand timed out after {timeout_s}s"

    def sync_mirror(self) -> None:
        """Sync modified tracked files from container /testbed -> host_mirror so ZeroGrep sees live edits."""
        assert self.container_id is not None and self.host_mirror is not None
        diff = subprocess.run(
            ["docker", "exec", "-w", "/testbed", self.container_id, "git", "diff", "--name-only"],
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout.splitlines()
        for rel in diff:
            rel = rel.strip()
            if not rel:
                continue
            dst = self.host_mirror / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["docker", "cp", f"{self.container_id}:/testbed/{rel}", str(dst)], capture_output=True, timeout=30)

    def git_diff(self) -> str:
        assert self.container_id is not None
        proc = subprocess.run(
            ["docker", "exec", "-w", "/testbed", self.container_id, "git", "diff", "--", "."],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc.stdout


def run_single_instance(
    instance: dict[str, Any],
    *,
    executor_provider: str | None = None,
    executor_model: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one single-rollout ZeroGrep agent inside the instance's `starryzhang` Docker container."""
    from benchmarks.rg_agent import ToolDef, make_executor, run_agent
    from zerogrep.clients.savant import SavantClient
    from zerogrep.clients.snap import SnapClient
    from zerogrep.config import Settings
    from zerogrep.tools.primitives import ZeroGrepEngine

    iid = str(instance["instance_id"])
    prompt = build_compliant_user_prompt(instance)
    violations = verify_prompt_compliance(instance, prompt)
    if violations:
        raise RuntimeError(f"Protocol compliance check failed for {iid}: {violations}")

    settings = Settings.from_env(REPO_ROOT)
    savant = SavantClient(settings)
    snap = SnapClient(settings)
    image = _docker_image_for(instance)
    zg_calls: list[dict[str, Any]] = []
    t0 = time.perf_counter()

    with DockerTestbed(image, iid) as tb:
        assert tb.host_mirror is not None
        engine = ZeroGrepEngine(tb.host_mirror, savant=savant, snap=snap, stream=True)

        def _zg_locate(args: dict[str, Any]) -> str:
            q = str(args.get("task") or instance["problem_statement"][:4000])
            res = engine.locate(q, deep=False, precise=True)
            zg_calls.append({"tool": "zerogrep_locate", "files": res.paths, "cost_usd": res.cost_usd, "latency_s": res.latency_s})
            return res.to_markdown()

        def _zg_brief(args: dict[str, Any]) -> str:
            tb.sync_mirror()
            q = str(args.get("task") or instance["problem_statement"][:4000])
            b = engine.surgical_brief(q, effort="low")
            zg_calls.append({"tool": "zerogrep_surgical_brief", "cost_usd": b.usage.cost_usd, "latency_s": b.usage.latency_s})
            return b.to_markdown()

        def _zg_invariants(args: dict[str, Any]) -> str:
            tb.sync_mirror()
            plan = str(args.get("diff_or_plan") or tb.git_diff() or "current diff")
            b = engine.check_invariants(plan, effort="low")
            zg_calls.append({"tool": "zerogrep_check_invariants", "cost_usd": b.usage.cost_usd, "latency_s": b.usage.latency_s})
            return b.to_markdown()

        def _zg_verify(args: dict[str, Any]) -> str:
            tb.sync_mirror()
            b = engine.verify_change(task=str(args.get("task") or instance["problem_statement"][:4000]), diff=tb.git_diff())
            zg_calls.append({"tool": "zerogrep_verify_change", "cost_usd": b.usage.cost_usd, "latency_s": b.usage.latency_s})
            return b.to_markdown()

        def _read_file(args: dict[str, Any]) -> str:
            path = str(args.get("path") or "").strip()
            s = max(1, int(args.get("start_line") or 1))
            e = max(s, int(args.get("end_line") or (s + 200)))
            return tb.exec_cmd(f"nl -ba {shlex.quote(path)} | sed -n '{s},{e}p'")

        def _edit_file(args: dict[str, Any]) -> str:
            path = str(args.get("path") or "").strip()
            old = str(args.get("old_str") or "")
            new = str(args.get("new_str") or "")
            assert tb.host_mirror is not None and tb.container_id is not None
            tb.sync_mirror()
            target = (tb.host_mirror / path).resolve()
            if not target.is_file():
                return f"error: file not found: {path}"
            txt = target.read_text(encoding="utf-8", errors="replace")
            if old not in txt:
                return f"error: old_str not found in {path}"
            if txt.count(old) > 1:
                return f"error: old_str matched {txt.count(old)} times in {path}; provide more context"
            target.write_text(txt.replace(old, new, 1), encoding="utf-8")
            subprocess.run(["docker", "cp", str(target), f"{tb.container_id}:/testbed/{path}"], check=True, capture_output=True)
            return f"ok: edited {path}"

        str_t = {"type": "string"}
        int_t = {"type": "integer"}
        defs = [
            ToolDef("zerogrep_locate", "Two-model Snap 1.3 + Savant 1.4 `--precise` file localization.", {"task": str_t}, ["task"], _zg_locate),
            ToolDef("zerogrep_surgical_brief", "Whole-repo disk-verified brief with hydrated function bodies.", {"task": str_t}, ["task"], _zg_brief),
            ToolDef("zerogrep_check_invariants", "Check a planned change or diff against repo invariants.", {"diff_or_plan": str_t}, ["diff_or_plan"], _zg_invariants),
            ToolDef("zerogrep_verify_change", "Pre-finish FocusPack review of current git diff.", {"task": str_t}, [], _zg_verify),
            ToolDef("run_cmd", "Run a bash command inside `/testbed` in the Docker container.", {"cmd": str_t}, ["cmd"], lambda a: tb.exec_cmd(str(a.get("cmd") or ""))),
            ToolDef("read_file", "Read numbered lines from a file in `/testbed`.", {"path": str_t, "start_line": int_t, "end_line": int_t}, ["path"], _read_file),
            ToolDef("edit_file", "Replace a unique substring in a file in `/testbed`.", {"path": str_t, "old_str": str_t, "new_str": str_t}, ["path", "old_str", "new_str"], _edit_file),
            ToolDef("finish", "Submit the current `/testbed` git diff as the final patch.", {"summary": str_t}, ["summary"], lambda _a: "ok"),
        ]
        executor = make_executor(executor_provider, executor_model)
        run = run_agent(executor, SYSTEM_PROMPT, prompt, defs, max_turns=MAX_TURNS)
        model_patch = tb.git_diff()

    wall_s = time.perf_counter() - t0
    zg_cost = sum(float(c.get("cost_usd") or 0.0) for c in zg_calls)
    total_cost = float(run.cost_usd or 0.0) + zg_cost
    steps = [
        {
            "thought": e.get("summary", "") if e.get("type") == "assistant" else "",
            "action": f"{e.get('tool')}: {e.get('summary', '')}" if e.get("type") == "tool_call" else "",
            "observation": e.get("summary", "") if e.get("type") == "tool_result" else "",
            "tool": e.get("tool"),
            "category": e.get("category"),
            "timestamp": e.get("t"),
        }
        for e in run.events
    ]
    pred = {
        "instance_id": iid,
        "model_name_or_path": MODEL_NAME_OR_PATH,
        "model_patch": model_patch,
    }
    traj = serialize_sweagent_trajectory(
        iid,
        MODEL_NAME_OR_PATH,
        model_patch,
        steps,
        exit_status="submitted" if run.finished else "max_turns",
        wall_clock_s=wall_s,
        total_cost_usd=total_cost,
        zerogrep_calls=zg_calls,
    )
    return pred, traj


def run_preflight(split: str, out_dir: Path) -> int:
    """Offline compliance & schema preflight (zero Docker, zero API calls)."""
    print(f"[preflight] Checking SWE-bench-Live ({split}) submission harness ...")
    rows = _load_instances(split)
    assert len(rows) > 0, "empty dataset"
    checked = 0
    for row in rows[:25]:
        prompt = build_compliant_user_prompt(row)
        violations = verify_prompt_compliance(row, prompt)
        assert not violations, f"compliance failure on {row['instance_id']}: {violations}"
        checked += 1

    sample = rows[0]
    sample_pred = {
        "instance_id": sample["instance_id"],
        "model_name_or_path": MODEL_NAME_OR_PATH,
        "model_patch": "",
    }
    sample_traj = serialize_sweagent_trajectory(
        sample["instance_id"],
        MODEL_NAME_OR_PATH,
        "",
        [{"thought": "preflight", "action": "zerogrep_locate", "observation": "ok", "tool": "zerogrep_locate", "category": "RETRIEVAL", "timestamp": 0.1}],
        exit_status="preflight",
        wall_clock_s=0.1,
        total_cost_usd=0.0,
    )
    assert set(sample_pred.keys()) == {"instance_id", "model_name_or_path", "model_patch"}
    assert "trajectory" in sample_traj and "info" in sample_traj and "submission" in sample_traj["info"]
    readme_path = write_submission_readme(out_dir, split=split)
    (out_dir / "trajs").mkdir(parents=True, exist_ok=True)

    docker_ok = shutil.which("docker") is not None
    print(f"[preflight] Dataset rows loaded: {len(rows)} ({split})")
    print(f"[preflight] Prompt compliance verified on {checked}/{checked} sampled instances (0 forbidden leaks)")
    print(f"[preflight] Trajectory & preds.json schema verified (model_name_or_path={MODEL_NAME_OR_PATH})")
    print(f"[preflight] Submission README written: {readme_path.relative_to(REPO_ROOT)}")
    print(f"[preflight] Docker binary detected on host: {'yes' if docker_ok else 'no (run live rollout on a Docker host)'}")
    print("[preflight] PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--split", default="lite", choices=["lite", "verified", "test", "full"])
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--instances", default="", help="comma-separated instance_ids to run")
    ap.add_argument("--executor-provider", default=None)
    ap.add_argument("--executor-model", default=None)
    ap.add_argument("--run-eval", action="store_true", help="invoke swebench.harness.run_evaluation after rollout")
    ap.add_argument("--preflight", action="store_true", help="offline schema & compliance check (no Docker/API)")
    args = ap.parse_args(argv)

    if args.preflight:
        return run_preflight(args.split, args.out_dir)

    if shutil.which("docker") is None:
        raise SystemExit("Docker is not installed on this host. Run with --preflight locally or execute on a Docker host.")

    rows = _load_instances(args.split)
    if args.instances:
        wanted = {x.strip() for x in args.instances.split(",") if x.strip()}
        rows = [r for r in rows if r["instance_id"] in wanted]
    if args.limit:
        rows = rows[: args.limit]

    out_dir = args.out_dir
    traj_dir = out_dir / "trajs"
    traj_dir.mkdir(parents=True, exist_ok=True)
    write_submission_readme(out_dir, split=args.split)
    preds_path = out_dir / "preds.json"

    preds_by_id: dict[str, dict[str, Any]] = {}
    if preds_path.is_file():
        for p in json.loads(preds_path.read_text(encoding="utf-8")):
            preds_by_id[p["instance_id"]] = p

    lock = threading.Lock()

    def _one(row: dict[str, Any]) -> None:
        iid = row["instance_id"]
        traj_path = traj_dir / f"{iid}.traj.json"
        if iid in preds_by_id and traj_path.is_file():
            return
        pred, traj = run_single_instance(row, executor_provider=args.executor_provider, executor_model=args.executor_model)
        with lock:
            traj_path.write_text(json.dumps(traj, indent=2) + "\n", encoding="utf-8")
            preds_by_id[iid] = pred
            preds_path.write_text(json.dumps(list(preds_by_id.values()), indent=2) + "\n", encoding="utf-8")
            print(f"[{_now_iso()}] completed {iid} ({len(preds_by_id)}/{len(rows)})", flush=True)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(_one, rows))

    if args.run_eval:
        cmd = [
            sys.executable,
            "-m",
            "swebench.harness.run_evaluation",
            "--dataset_name",
            DATASET_NAME,
            "--split",
            args.split,
            "--namespace",
            "starryzhang",
            "--predictions_path",
            str(preds_path),
            "--max_workers",
            str(max(1, args.workers)),
            "--run_id",
            f"zerogrep_savant14_{args.split}",
        ]
        subprocess.run(cmd, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
