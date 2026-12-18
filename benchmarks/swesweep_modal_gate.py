"""Regression-free visible-test bisection gate inside a single warm offline Modal Sandbox.

Invoked via `.bench_cache/eval_repos/swe-sweep/.venv/bin/python benchmarks/swesweep_modal_gate.py`.
Reuses the exact same `modal.Image.from_dockerfile(task_dir/environment/Dockerfile, context_dir=...)`
as Harbor so the image is built once and shared with official grading.

Strict zero-leak & fairplay:
  - Runs with `block_network=True`.
  - Never touches `tasks/*/tests/` or `tasks/*/solution/` — only runs the repo's own visible
    pre-existing test suite detected from `environment/Dockerfile` (or passed via `--test-cmd`).
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
import tomllib
from pathlib import Path
from typing import Any

import modal


def detect_test_cmd(task_dir: Path, ws_has_pkg_json: bool = False) -> tuple[str, str]:
    df_path = task_dir / "environment" / "Dockerfile"
    df = df_path.read_text(errors="replace") if df_path.is_file() else ""
    if "pytest" in df:
        return "pytest", "python -m pytest -q -p no:cacheprovider -o addopts="
    if "npm " in df or "yarn " in df or "jest" in df or "mocha" in df or "vitest" in df or ws_has_pkg_json:
        return (
            "npm",
            "if [ -x node_modules/.bin/jest ]; then "
            "rm -f /tmp/zg_jest.json && node_modules/.bin/jest --ci --json --outputFile=/tmp/zg_jest.json; "
            "rc=$?; if [ -s /tmp/zg_jest.json ]; then node -e '"
            "const r=require(\"/tmp/zg_jest.json\");"
            "for(const s of r.testResults||[]){"
            "if(s.assertionResults&&s.assertionResults.length){"
            "for(const a of s.assertionResults) if(a.status===\"failed\") console.log(\"ZG_FAIL::\"+(a.fullName||a.title));"
            "} else if(s.status===\"failed\") console.log(\"ZG_FAIL::\"+s.name);"
            "}' ; fi; exit $rc; "
            "elif [ -x node_modules/.bin/vitest ]; then node_modules/.bin/vitest run; "
            "elif [ -x node_modules/.bin/mocha ]; then node_modules/.bin/mocha; "
            "else npm test; fi",
        )
    if "cargo test" in df or "rust" in df.lower():
        return "cargo", "cargo test --no-fail-fast"
    if "go test" in df or "FROM golang" in df:
        return "go", "go test ./..."
    if "rspec" in df or "bundle " in df:
        return "ruby", "bundle exec rspec"
    if "phpunit" in df or "composer" in df:
        return "php", "if [ -x vendor/bin/phpunit ]; then vendor/bin/phpunit; else phpunit; fi"
    if "mix " in df or "elixir" in df.lower():
        return "elixir", "mix test"
    return "unknown", ""


def parse_failed_tests(kind: str, output: str) -> set[str]:
    failed: set[str] = set()
    # Structured per-assertion markers emitted by our JSON wrappers (highest fidelity)
    for m in re.finditer(r"^ZG_FAIL::(.+)$", output, re.MULTILINE):
        failed.add(m.group(1).strip()[:240])
    if failed:
        return failed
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
        # Prefer individual failing test/assertion lines over coarse file-level `FAIL path` headers
        # so adding a new failure inside a file that already has a pre-existing failure is still caught.
        for m in re.finditer(r"^\s*(?:✕|×|✗|●|not ok)\s+(.+)$", output, re.MULTILINE):
            failed.add(m.group(1).strip()[:200])
        if not failed:
            for m in re.finditer(r"^\s*FAIL\s+(.+)$", output, re.MULTILINE):
                failed.add(m.group(1).strip()[:200])
    return failed


def bisect_regression_free(
    ids: list[str],
    baseline_failed: set[str],
    run_subset_fn: Any,
) -> tuple[list[str], list[str], int]:
    if not ids:
        return [], [], 0
    runs = 0
    dropped: list[str] = []

    def is_clean(sub: list[str]) -> bool:
        nonlocal runs
        runs += 1
        res = run_subset_fn(sub)
        if res is None:
            return False
        return len(res - baseline_failed) == 0

    def filter_rec(sub: list[str]) -> list[str]:
        if not sub:
            return []
        if is_clean(sub):
            return list(sub)
        if len(sub) == 1:
            dropped.append(sub[0])
            return []
        mid = len(sub) // 2
        return filter_rec(sub[:mid]) + filter_rec(sub[mid:])

    kept = filter_rec(ids)
    if len(kept) > 1 and runs > 1 and not is_clean(kept):
        acc: list[str] = []
        for bid in kept:
            if is_clean([*acc, bid]):
                acc.append(bid)
            else:
                dropped.append(bid)
        kept = acc
    return kept, dropped, runs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task-dir", required=True, type=Path)
    ap.add_argument("--manifest", required=True, type=Path, help="JSON list of {bug_id, patch_path}")
    ap.add_argument("--final-patch", required=True, type=Path)
    ap.add_argument("--test-cmd", default="")
    ap.add_argument("--kind", default="")
    ap.add_argument("--cpus", type=int, default=4)
    ap.add_argument("--memory-mb", type=int, default=8192)
    ap.add_argument("--timeout-s", type=int, default=3600)
    ap.add_argument("--per-run-timeout-s", type=int, default=600)
    ap.add_argument("--app-name", default="harbor-sandbox")
    args = ap.parse_args(argv)

    task_toml = tomllib.loads((args.task_dir / "task.toml").read_text())
    workdir = str(task_toml.get("environment", {}).get("workdir") or task_toml.get("metadata", {}).get("container_repo") or "/")
    entries: list[dict[str, str]] = json.loads(args.manifest.read_text())
    if not entries:
        args.final_patch.write_text("", encoding="utf-8")
        print(json.dumps({"gate": "modal", "status": "ok_empty", "kept": [], "dropped": [], "n_runs": 0}))
        return 0

    det_kind, det_cmd = detect_test_cmd(args.task_dir)
    kind = args.kind or det_kind
    test_cmd = args.test_cmd or det_cmd
    if not test_cmd:
        print(json.dumps({"gate": "modal", "status": "skipped_unknown_runner", "kept": [e["bug_id"] for e in entries], "dropped": []}))
        return 0

    env_dir = args.task_dir / "environment"
    dockerfile = env_dir / "Dockerfile"
    image = modal.Image.from_dockerfile(dockerfile, context_dir=env_dir)
    app = modal.App.lookup(args.app_name, create_if_missing=True)

    sb = modal.Sandbox.create(
        "sh", "-c", "sleep infinity",
        app=app,
        image=image,
        workdir=workdir,
        cpu=args.cpus,
        memory=args.memory_mb,
        timeout=args.timeout_s,
        block_network=True,
    )
    try:
        def sb_exec(script: str, timeout: int = args.per_run_timeout_s) -> tuple[int, str]:
            p = sb.exec("sh", "-c", script, timeout=timeout)
            out = p.stdout.read()
            err = p.stderr.read()
            rc = p.wait()
            return int(rc), (out or "") + "\n" + (err or "")

        # Upload all candidate atomic patches into /tmp/zg_patches/ via Modal 1.7 filesystem API
        sb_exec("rm -rf /tmp/zg_patches && mkdir -p /tmp/zg_patches", timeout=60)
        for e in entries:
            bid = e["bug_id"]
            sb.filesystem.copy_from_local(e["patch_path"], f"/tmp/zg_patches/{bid}.patch")

        def run_subset(sub: list[str] | None) -> set[str] | None:
            parts = ["set -e", "git reset --hard -q baseline", "git clean -fdq"]
            if sub:
                for bid in sub:
                    parts.append(f"git apply --whitespace=nowarn /tmp/zg_patches/{shlex.quote(bid)}.patch")
            parts.append("set +e")
            parts.append(test_cmd)
            rc, out = sb_exec("\n".join(parts))
            if rc == 0:
                return set()
            failed = parse_failed_tests(kind, out)
            if not failed:
                # Try once to see if `pytest` / test suite had an error before collecting
                print(f"[modal-gate] unparseable rc={rc} sub={len(sub) if sub else 0}: {out[-400:]}", file=sys.stderr, flush=True)
                return None
            return failed

        baseline_failed = run_subset(None)
        if baseline_failed is None:
            print(json.dumps({"gate": "modal", "status": "baseline_parse_failed", "runner": kind, "kept": [], "dropped": [e["bug_id"] for e in entries]}))
            return 0

        ids = [e["bug_id"] for e in entries]
        kept, dropped, n_runs = bisect_regression_free(ids, baseline_failed, run_subset)

        # Note: caller combines the kept local patches via git diff baseline for byte-clean output;
        # still write stdout-only diff if --final-patch was requested directly.
        parts = ["set -e", "git reset --hard -q baseline", "git clean -fdq"]
        for bid in kept:
            parts.append(f"git apply --whitespace=nowarn /tmp/zg_patches/{shlex.quote(bid)}.patch")
        parts.append("git diff --binary baseline")
        p_diff = sb.exec("sh", "-c", "\n".join(parts), timeout=120)
        diff_out = p_diff.stdout.read() or ""
        diff_err = p_diff.stderr.read() or ""
        rc = int(p_diff.wait())
        if rc != 0:
            raise RuntimeError(f"Failed to export kept diff: {diff_err[-500:]}")
        args.final_patch.parent.mkdir(parents=True, exist_ok=True)
        args.final_patch.write_text(diff_out, encoding="utf-8")

        print(json.dumps({
            "gate": "modal",
            "status": "ok",
            "runner": kind,
            "baseline_failed": sorted(baseline_failed),
            "n_runs": n_runs,
            "kept": kept,
            "dropped": dropped,
        }))
        return 0
    finally:
        try:
            sb.terminate()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
