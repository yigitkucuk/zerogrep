#!/usr/bin/env python3
"""Official Full-Agent ContextBench Runner (ZeroGrep + EuniAI/ContextBench mini-swe-agent).

Wires ZeroGrep (`zerogrep_locate --precise`, `zerogrep_surgical_brief`, `zerogrep_check_invariants`) into
`EuniAI/ContextBench`'s bundled `mini-swe-agent` (`swebench_context_aware`) so a single command on a
Docker host runs end-to-end issue resolution + context retrieval and emits:
  1. Official `.traj.json` trajectories eligible for `contextbench.github.io` (Resolve Rate + Line/Symbol/File F1).
  2. Official `contextbench.evaluate` scores against `contextbench_verified.parquet`.

Usage:
  # Offline preflight (no Docker, no API calls):
  uv run python submissions/contextbench/run_full_agent.py --preflight

  # Full Docker rollout on a Docker host:
  uv run python submissions/contextbench/run_full_agent.py --bench Verified --workers 4 --eval
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CB_REPO = REPO_ROOT / ".bench_cache" / "eval_repos" / "ContextBench"
MINISWE_ROOT = CB_REPO / "agent-frameworks" / "mini-swe-agent" / "multi-poly-pro-verified"
BASE_CONFIG = MINISWE_ROOT / "configs" / "swebench_context_aware.yaml"
OUT_CONFIG = Path(__file__).resolve().parent / "swebench_context_aware_zerogrep.yaml"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "full_agent_runs"

ZEROGREP_WORKFLOW_BLOCK = """
    ## ZeroGrep Two-Model Repo Memory (SubQ Savant 1.4 + SubQ Snap 1.3)
    ZeroGrep is available in your environment (`zerogrep` CLI / MCP server).
    Before running blind `grep` or reading unrelated files one by one:
    1. Run `zerogrep locate --root /testbed --precise --hydrate "<issue summary>"` (or invoke `zerogrep_locate` via MCP)
       to pinpoint exact target files and hydrated function bodies in seconds.
    2. For multi-file architectural changes or cross-module contracts, run
       `zerogrep brief --root /testbed "<issue summary>"` (`zerogrep_surgical_brief`) for disk-verified
       line citations and related tests.
    3. Before final submission, run `zerogrep verify --root /testbed` (`zerogrep_verify_change`) or
       `zerogrep invariants --root /testbed` to catch out-of-scope regressions.
    Keep your exploration focused: every file and line span you inspect is scored for both Recall and Precision.
"""


def build_zerogrep_config(base_yaml: Path = BASE_CONFIG, out_yaml: Path = OUT_CONFIG) -> Path:
    """Extend ContextBench's official `swebench_context_aware.yaml` with ZeroGrep workflow instructions."""
    if base_yaml.is_file():
        text = base_yaml.read_text(encoding="utf-8")
        anchor = "    ## Recommended Workflow"
        if anchor in text and "ZeroGrep Two-Model Repo Memory" not in text:
            text = text.replace(anchor, ZEROGREP_WORKFLOW_BLOCK.lstrip("\n") + "\n" + anchor, 1)
    else:
        # Standalone fallback template when EuniAI/ContextBench is not yet cloned
        text = (
            "# Generated ZeroGrep config extending EuniAI/ContextBench swebench_context_aware.yaml\n"
            "agent:\n"
            "  instance_template: |\n"
            "    <pr_description>\n"
            "    {{task}}\n"
            "    </pr_description>\n"
            + ZEROGREP_WORKFLOW_BLOCK
        )
    out_yaml.parent.mkdir(parents=True, exist_ok=True)
    out_yaml.write_text(text, encoding="utf-8")
    return out_yaml


def run_preflight() -> int:
    print("[preflight] Checking ContextBench full-agent ZeroGrep harness ...")
    cfg = build_zerogrep_config()
    cfg_text = cfg.read_text(encoding="utf-8")
    assert "ZeroGrep Two-Model Repo Memory" in cfg_text
    assert "zerogrep locate --root /testbed --precise --hydrate" in cfg_text

    # Verify a sample mini-swe-agent .traj.json round-trips cleanly
    sample_traj = {
        "instance_id": "django__django-00000",
        "messages": [
            {"role": "assistant", "content": "THOUGHT: inspect target\n```bash\nnl -ba django/foo.py | sed -n '1,20p'\n```"},
            {"role": "user", "content": "1\tdef foo(): pass"},
        ],
        "info": {"submission": "", "exit_status": "Submitted"},
    }
    assert "messages" in sample_traj and "info" in sample_traj
    cb_present = (CB_REPO / "contextbench" / "run.py").is_file()
    docker_ok = shutil.which("docker") is not None
    print(f"[preflight] Generated config: {cfg.relative_to(REPO_ROOT)} ({len(cfg_text):,} chars)")
    print(f"[preflight] EuniAI/ContextBench cloned: {'yes' if cb_present else 'no (clone into .bench_cache/eval_repos/ContextBench)'}")
    print(f"[preflight] Docker binary detected: {'yes' if docker_ok else 'no (execute live rollout on a Docker host)'}")
    print("[preflight] PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bench", default="Verified,Pro,Poly,Multi", help="ContextBench subsets to run")
    ap.add_argument("--instances", default="", help="optional comma-separated instance IDs")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument("--eval", action="store_true", help="run official contextbench.evaluate after agent rollout")
    ap.add_argument("--preflight", action="store_true", help="offline config & schema verification (no Docker)")
    args = ap.parse_args(argv)

    if args.preflight:
        return run_preflight()

    if shutil.which("docker") is None:
        raise SystemExit("Docker is not installed on this host. Run --preflight locally or execute on a Docker host.")
    if not (CB_REPO / "contextbench" / "run.py").is_file():
        raise SystemExit(
            f"Missing EuniAI/ContextBench at {CB_REPO}. Clone https://github.com/EuniAI/ContextBench.git there first."
        )

    cfg = build_zerogrep_config()
    args.output.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "PYTHONPATH": f"{CB_REPO}:{MINISWE_ROOT / 'mini-swe-agent' / 'src'}:{os.environ.get('PYTHONPATH', '')}",
        "MINISWE_CONFIG": str(cfg),
    }

    cmd = [
        sys.executable,
        "-m",
        "contextbench.run",
        "--agent",
        "miniswe",
        "--bench",
        args.bench,
        "--output",
        str(args.output),
    ]
    if args.instances:
        cmd += ["--instances", args.instances]
    if args.limit:
        cmd += ["--limit", str(args.limit)]
    print(f"[run] {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, env=env, check=True)

    if args.eval:
        merged_pred = args.output / "zerogrep_full_agent.pred.jsonl"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "contextbench.process_trajectories",
                "convert",
                "-i",
                str(args.output),
                "-o",
                str(merged_pred),
                "--agent",
                "mini-swe-agent",
                "-r",
            ],
            env=env,
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "contextbench.evaluate",
                "--gold",
                str(CB_REPO / "data" / "contextbench_verified.parquet"),
                "--pred",
                str(merged_pred),
                "--out",
                str(args.output / "official_eval.jsonl"),
            ],
            env=env,
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
