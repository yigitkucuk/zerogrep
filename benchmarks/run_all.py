"""Run the whole benchmark suite in order, then rebuild the dashboard and the README tables.

    python -m benchmarks.run_all --quick            # cheap end-to-end pass
    python -m benchmarks.run_all --full --resume    # the published numbers (checkpointed, resumable)
    python -m benchmarks.run_all --offline          # no API calls: local measurements + task validation

Every pillar checkpoints finished trials under .bench_cache/checkpoints/, so `--resume` never pays
twice for the same trial. Without SUBQ_API_KEY each pillar writes an `offline_only` result that
contains only locally measured data - nothing is ever estimated or filled in.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

from benchmarks.common import REPO_ROOT, log, require_key


def _step(name: str, fn, *a) -> dict:
    t0 = time.perf_counter()
    log(f"=== {name} ===")
    try:
        fn(*a)
        ok, err = True, None
    except SystemExit as e:  # argparse / explicit exits
        ok, err = e.code in (0, None), None if e.code in (0, None) else f"exit {e.code}"
    except Exception as e:  # keep going: later pillars and the dashboard still run
        ok, err = False, f"{type(e).__name__}: {e}"
    log(f"=== {name}: {'ok' if ok else 'FAILED ' + str(err)} ({time.perf_counter() - t0:.0f}s) ===")
    return {"step": name, "ok": ok, "error": err}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--quick", action="store_true")
    mode.add_argument("--full", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--skip", default="", help="comma-separated: p1,p2,p3,p4,p5")
    args = ap.parse_args(argv)

    from benchmarks import (
        pillar1_diff_tail,
        pillar2_pr_localization,
        pillar3_live_agent,
        pillar4_fresh_repo,
        pillar5_sweep,
    )

    common = ["--quick" if args.quick else "--full"]
    if args.resume:
        common.append("--resume")
    if args.offline:
        common.append("--offline")
    if not args.offline and not require_key():
        log("SUBQ_API_KEY not set: pillars will write offline_only results (local measurements only).")
    skip = set(filter(None, args.skip.split(",")))
    steps = []
    if "p1" not in skip:
        steps.append(_step("Pillar 1 - diff-tail cache stability", pillar1_diff_tail.main, list(common)))
    if "p2" not in skip:
        steps.append(_step("Pillar 2 - held-out PR localization", pillar2_pr_localization.main, list(common)))
    if "p3" not in skip:
        steps.append(_step("Pillar 3 - live coding agent", pillar3_live_agent.main, list(common)))
    if "p4" not in skip:
        steps.append(_step("Pillar 4 - never-seen repo, wide changes", pillar4_fresh_repo.main, list(common)))
    if "p5" not in skip:
        steps.append(_step("Pillar 5 - sweep: one rule against every function", pillar5_sweep.main, list(common)))
    for name, script in (("dashboard", "dashboard/build_dashboard.py"),
                         ("README tables", "scripts/render_readme_tables.py")):
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, str(REPO_ROOT / script)], cwd=REPO_ROOT)
        steps.append({"step": name, "ok": proc.returncode == 0, "error": None if proc.returncode == 0 else
                      f"exit {proc.returncode}"})
        log(f"=== {name}: {'ok' if proc.returncode == 0 else 'FAILED'} ({time.perf_counter() - t0:.0f}s) ===")
    failed = [s for s in steps if not s["ok"]]
    log(f"done: {len(steps) - len(failed)}/{len(steps)} steps ok" + (f"; failed: {[s['step'] for s in failed]}"
                                                                       if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
