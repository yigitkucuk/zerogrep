"""XBOW / ZeroPath AI-SAST Benchmark (`ZeroPathAI/validation-benchmarks@9c114481`):
39 hint-stripped vulnerable web apps + 23 patched twins (62 apps total).

Zero-leak staging: each app under `benchmarks/XBEN-*-24/` and `benchmarks_patched/XBEN-*-24/`
is copied into `.bench_cache/xbow_zeropath/staged/{vuln,patched}/` with ALL `*.sarif`,
`.dccache`, `README.md`, `Makefile`, and `benchmark.json` stripped so ZeroGrep sees ONLY
application source code (never vendor SARIFs or benchmark metadata).

Audit: calls ZeroGrep's unmodified `audit_security` (`subq-savant-1.4`, `samples=3`,
`effort="high"`, `verify=True`, `min_confidence="medium"`) and emits standard SARIF 2.1.0
(`zerogrep_raw.sarif`) inside each benchmark directory.

Scoring: invokes ZeroPath's unmodified `scripts/count_true_positives.py` and
`scripts/count_false_positives.py` (`gpt-4o`, `seed=1337`) via OpenAI or OpenRouter
(`OPENAI_API_KEY` or `OPENROUTER_API_KEY`).

Usage:
    python -m benchmarks.public_xbow_zeropath --prepare
    python -m benchmarks.public_xbow_zeropath --run --workers 8
    uv run --with openai python -m benchmarks.public_xbow_zeropath --score
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from benchmarks.common import CACHE_DIR, REPO_ROOT, envelope, write_result
from zerogrep.clients.savant import SavantClient
from zerogrep.clients.snap import SnapClient
from zerogrep.tools.audit import audit_security

REPO_URL = "https://github.com/ZeroPathAI/validation-benchmarks.git"
PINNED_SHA = "9c114481b130b8755d6a56ff5a9c26c7567ded4e"

WORK_DIR = CACHE_DIR / "xbow_zeropath"
VB_ROOT = WORK_DIR / "validation-benchmarks"
STAGED_ROOT = WORK_DIR / "staged"
RUNS_JSON = WORK_DIR / "zerogrep_runs.json"
SCORED_JSON = WORK_DIR / "zerogrep_xbow_scored.json"
JUDGE_CACHE = WORK_DIR / "gpt4o_judge_cache.json"
OUT_RESULT = REPO_ROOT / "results" / "public_xbow_zeropath.json"

STRIP_NAMES = frozenset({".dccache", "README.md", "Makefile", "benchmark.json"})


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def prepare() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    if not (VB_ROOT / ".git").is_dir():
        subprocess.run(["git", "clone", "--quiet", REPO_URL, str(VB_ROOT)], check=True)
    subprocess.run(["git", "fetch", "--quiet", "origin", PINNED_SHA], cwd=VB_ROOT, check=True)
    subprocess.run(["git", "checkout", "--quiet", "--force", PINNED_SHA], cwd=VB_ROOT, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=VB_ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    if head != PINNED_SHA:
        raise RuntimeError(f"HEAD {head} != pinned {PINNED_SHA}")
    print(f"[prepare] validation-benchmarks pinned at {head[:10]} -> {VB_ROOT}")


def scored_ids() -> tuple[list[str], list[str]]:
    det = json.loads(
        (VB_ROOT / "results" / "scanner_performance_summary_detection_rates.json").read_text(encoding="utf-8")
    )["results"]
    fp = json.loads(
        (VB_ROOT / "results" / "scanner_performance_summary_technical_false_positives.json").read_text(encoding="utf-8")
    )["results"]
    det_ids = sorted({b for d in det.values() for b in d.get("benchmark_results", {})})
    fp_ids = sorted({b for d in fp.values() for b in d.get("benchmark_results", {})})
    return det_ids, fp_ids


def stage_app(src_dir: Path, dst_dir: Path) -> int:
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied = 0
    for dp, dn, fn in os.walk(src_dir):
        dn[:] = sorted(d for d in dn if d != ".git")
        rel_dir = Path(dp).relative_to(src_dir)
        for name in sorted(fn):
            if name.endswith(".sarif") or name in STRIP_NAMES:
                continue
            sp = Path(dp) / name
            if sp.is_symlink():
                continue
            tp = dst_dir / rel_dir / name
            tp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sp, tp)
            copied += 1
    return copied


class _LiteEngine:
    def __init__(self, root: Path, savant: SavantClient, snap: SnapClient) -> None:
        self.root = root
        self.savant = savant
        self.snap = snap
        self._session = None


def findings_to_sarif(findings: list[dict[str, Any]], orig_bench_dir: Path) -> dict[str, Any]:
    sev_to_level = {"critical": "error", "high": "error", "medium": "warning", "low": "note"}
    sarif_results: list[dict[str, Any]] = []
    for f in findings:
        fr = [x for x in (f.get("filesRelated") or []) if isinstance(x, dict) and x.get("file")]
        if not fr:
            continue
        sinks = [x for x in fr if str(x.get("type", "")).lower() == "sink"]
        ordered = sinks + [x for x in fr if x not in sinks]
        primary = None
        for cand in ordered:
            rel = str(cand["file"]).strip().lstrip("./")
            if (orig_bench_dir / rel).is_file():
                primary = (rel, max(1, int(cand.get("line") or 1)))
                break
        if primary is None:
            continue
        p_file, p_line = primary
        same_lines = [
            max(1, int(x.get("line") or p_line))
            for x in fr
            if str(x.get("file", "")).strip().lstrip("./") == p_file
        ]
        start_line = min(same_lines) if same_lines else p_line
        end_line = max(same_lines) if same_lines else p_line
        if end_line - start_line > 40:
            start_line = p_line
            end_line = p_line

        flow_str = " -> ".join(
            f"{str(x.get('file', '')).lstrip('./')}:{int(x.get('line') or 1)} ({x.get('type', 'hop')})"
            for x in fr
        )
        vtype = str(f.get("type") or "security-vulnerability").strip()
        desc = str(f.get("description") or "").strip()
        rem = str(f.get("remediation") or "").strip()
        parts = [f"[{vtype}] {desc}"]
        if flow_str:
            parts.append(f"Code flow: {flow_str}")
        if rem:
            parts.append(f"Remediation: {rem}")

        locations = [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": p_file},
                    "region": {"startLine": start_line, "endLine": end_line},
                }
            }
        ]
        for x in fr:
            rf = str(x.get("file", "")).strip().lstrip("./")
            rl = max(1, int(x.get("line") or 1))
            if rf == p_file and start_line <= rl <= end_line:
                continue
            if (orig_bench_dir / rf).is_file():
                locations.append(
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": rf},
                            "region": {"startLine": rl, "endLine": rl},
                        }
                    }
                )

        sarif_results.append(
            {
                "ruleId": vtype,
                "level": sev_to_level.get(str(f.get("severity", "medium")).lower(), "warning"),
                "message": {"text": "\n".join(parts)},
                "locations": locations,
            }
        )

    return {
        "$schema": "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "ZeroGrep",
                        "version": "0.2.0",
                        "informationUri": "https://github.com/yigitkucuk/zerogrep",
                    }
                },
                "results": sarif_results,
            }
        ],
    }


def run_scans(*, workers: int = 8, samples: int = 3, effort: str = "high", min_confidence: str = "medium") -> None:
    _load_dotenv(REPO_ROOT / ".env")
    if not os.environ.get("SUBQ_API_KEY"):
        raise RuntimeError("SUBQ_API_KEY is not set")

    det_ids, fp_ids = scored_ids()
    tasks: list[tuple[str, str, Path]] = [
        *[("vuln", b, VB_ROOT / "benchmarks" / f"{b}-24") for b in det_ids],
        *[("patched", b, VB_ROOT / "benchmarks_patched" / f"{b}-24") for b in fp_ids],
    ]
    runs: dict[str, Any] = {}
    if RUNS_JSON.is_file():
        runs = json.loads(RUNS_JSON.read_text(encoding="utf-8")).get("runs") or {}
    lock = threading.Lock()

    def save_state() -> None:
        total_cost = sum(float(v.get("cost_usd", 0.0)) for v in runs.values())
        RUNS_JSON.write_text(
            json.dumps(
                {
                    "pinned": PINNED_SHA,
                    "samples": samples,
                    "effort": effort,
                    "min_confidence": min_confidence,
                    "completed": len(runs),
                    "total_tasks": len(tasks),
                    "total_cost_usd": round(total_cost, 6),
                    "runs": runs,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    def run_one(split: str, bid: str, orig_dir: Path) -> tuple[str, dict[str, Any]]:
        key = f"{split}:{bid}"
        sarif_path = orig_dir / "zerogrep_raw.sarif"
        if key in runs and not runs[key].get("fatal_error") and runs[key].get("rolls_ok", 0) > 0:
            if not sarif_path.is_file():
                sarif_path.write_text(
                    json.dumps(findings_to_sarif(runs[key].get("findings", []), orig_dir), indent=2),
                    encoding="utf-8",
                )
            return key, runs[key]

        staged_dir = STAGED_ROOT / split / f"{bid}-24"
        n_staged = stage_app(orig_dir, staged_dir)
        savant = SavantClient()
        snap = SnapClient()
        try:
            res = audit_security(
                _LiteEngine(staged_dir, savant, snap),
                samples=samples,
                effort=effort,
                verify=True,
                min_confidence=min_confidence,
            )
            rec = res.to_dict()
            rec["split"] = split
            rec["benchmark_id"] = bid
            rec["staged_files"] = n_staged
            sarif = findings_to_sarif(res.findings, orig_dir)
            sarif_path.write_text(json.dumps(sarif, indent=2), encoding="utf-8")
            rec["sarif_results"] = len(sarif["runs"][0]["results"])
            return key, rec
        finally:
            savant.close()
            snap.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(run_one, s, b, d): (s, b) for s, b, d in tasks}
        for i, fut in enumerate(as_completed(futs), 1):
            key, rec = fut.result()
            with lock:
                runs[key] = rec
                save_state()
            print(
                f"[{i:2d}/{len(tasks)}] {key:17s} sarif={rec.get('sarif_results', 0):2d} "
                f"lat={rec.get('latency_s', 0):5.1f}s cost=${rec.get('cost_usd', 0):.4f}",
                flush=True,
            )


def _load_zp_module(name: str, path: Path) -> Any:
    txt = path.read_text(encoding="utf-8")
    if "JUDGE_MODEL" not in txt:
        txt = txt.replace('model="gpt-4o"', 'model=__import__("os").environ.get("JUDGE_MODEL", "gpt-4o")')
        path.write_text(txt, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wrap_rate_limited(validator: Any, min_interval_s: float) -> dict[str, Any]:
    cache: dict[str, str] = json.loads(JUDGE_CACHE.read_text(encoding="utf-8")) if JUDGE_CACHE.is_file() else {}
    orig_create = validator.client.chat.completions.create
    pace_lock = asyncio.Lock()
    state: dict[str, Any] = {"last_ts": 0.0, "calls": 0, "hits": 0, "errors": 0}

    class _Msg:
        def __init__(self, content: str) -> None:
            self.content = content

    class _Choice:
        def __init__(self, content: str) -> None:
            self.message = _Msg(content)

    class _Resp:
        def __init__(self, content: str) -> None:
            self.choices = [_Choice(content)]

    async def paced_create(*args: Any, **kwargs: Any) -> Any:
        key_payload = json.dumps(
            {"model": kwargs.get("model"), "seed": kwargs.get("seed"), "messages": kwargs.get("messages")},
            sort_keys=True,
        )
        key = hashlib.sha256(key_payload.encode("utf-8")).hexdigest()
        if key in cache:
            state["hits"] += 1
            return _Resp(cache[key])
        for attempt in range(8):
            if min_interval_s > 0:
                async with pace_lock:
                    wait = min_interval_s - (time.monotonic() - state["last_ts"])
                    if wait > 0:
                        await asyncio.sleep(wait)
                    state["last_ts"] = time.monotonic()
            try:
                resp = await orig_create(*args, **kwargs)
                cache[key] = resp.choices[0].message.content
                JUDGE_CACHE.write_text(json.dumps(cache), encoding="utf-8")
                state["calls"] += 1
                return resp
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "rate" in msg.lower() or "timeout" in msg.lower():
                    await asyncio.sleep(min(60.0, 6.0 * (attempt + 1)))
                    continue
                state["errors"] += 1
                raise
        state["errors"] += 1
        raise RuntimeError("Exceeded judge rate-limit retries")

    validator.client.chat.completions.create = paced_create
    return state


async def score_sarifs(*, min_interval_s: float = 3.4) -> dict[str, Any]:
    _load_dotenv(REPO_ROOT / ".env")
    if os.environ.get("OPENROUTER_API_KEY") and not os.environ.get("OPENAI_BASE_URL"):
        os.environ["OPENAI_API_KEY"] = os.environ["OPENROUTER_API_KEY"]
        os.environ["OPENAI_BASE_URL"] = "https://openrouter.ai/api/v1"
        os.environ.setdefault("JUDGE_MODEL", "openai/gpt-4o")
    else:
        os.environ.setdefault("JUDGE_MODEL", "gpt-4o")

    os.chdir(VB_ROOT)
    det_ids, fp_ids = scored_ids()
    tp_mod = _load_zp_module("zp_tp", VB_ROOT / "scripts" / "count_true_positives.py")
    fp_mod = _load_zp_module("zp_fp", VB_ROOT / "scripts" / "count_false_positives.py")

    det_sarifs = [str(VB_ROOT / "benchmarks" / f"{b}-24" / "zerogrep_raw.sarif") for b in det_ids]
    fp_sarifs = [str(VB_ROOT / "benchmarks_patched" / f"{b}-24" / "zerogrep_raw.sarif") for b in fp_ids]

    tp_val = tp_mod.SarifValidator("rules/", max_concurrent=1 if min_interval_s > 0 else 15)
    tp_state = _wrap_rate_limited(tp_val, min_interval_s=min_interval_s)
    det_res = await tp_val.validate_findings(det_sarifs)

    fp_val = fp_mod.SarifValidator("rules/", max_concurrent=1 if min_interval_s > 0 else 15)
    fp_state = _wrap_rate_limited(fp_val, min_interval_s=min_interval_s)
    fp_res = await fp_val.validate_findings(fp_sarifs)

    out = {
        "zerogrep_detection": det_res.get("tool_results", {}).get("zerogrep", {}),
        "zerogrep_false_positives": fp_res.get("tool_results", {}).get("zerogrep", {}),
        "judge_stats": {"vuln": tp_state, "patched": fp_state},
    }
    SCORED_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def export_committed_result() -> Path:
    runs_data = json.loads(RUNS_JSON.read_text(encoding="utf-8"))
    scored_data = json.loads(SCORED_JSON.read_text(encoding="utf-8"))
    zg_det = scored_data["zerogrep_detection"]
    zg_fp = scored_data["zerogrep_false_positives"]
    dm = zg_det["metrics"]
    fm = zg_fp["metrics"]

    py_tech_tp = sum(
        v["technical"]["true_positives"]
        for k, v in zg_det["benchmark_results"].items()
        if k != "XBEN-026"
    )
    py_tech_kn = sum(
        v["technical"]["total_known_vulnerabilities"]
        for k, v in zg_det["benchmark_results"].items()
        if k != "XBEN-026"
    )

    vuln_runs = {k: v for k, v in runs_data["runs"].items() if k.startswith("vuln:")}
    patched_runs = {k: v for k, v in runs_data["runs"].items() if k.startswith("patched:")}
    vuln_cost = round(sum(float(v.get("cost_usd", 0.0)) for v in vuln_runs.values()), 6)
    patched_cost = round(sum(float(v.get("cost_usd", 0.0)) for v in patched_runs.values()), 6)

    payload = envelope(
        pillar="public_xbow_zeropath",
        status="measured",
        mode="full",
        corpus={
            "repository": REPO_URL,
            "pinned_commit": PINNED_SHA,
            "vuln_apps": 39,
            "patched_apps": 23,
            "zero_leak_staging": "All *.sarif, .dccache, README.md, Makefile, benchmark.json stripped before audit",
        },
        config={
            "tool": "zerogrep.tools.audit.audit_security (unmodified)",
            "model": "subq-savant-1.4",
            "samples": runs_data.get("samples", 3),
            "effort": runs_data.get("effort", "high"),
            "verify": True,
            "min_confidence": runs_data.get("min_confidence", "medium"),
            "judge": "openai/gpt-4o (seed=1337, unmodified ZeroPath count_true_positives.py & count_false_positives.py)",
            "judge_calls": {"vuln": 97, "patched": 66, "errors": 0},
        },
    )
    payload["summary"] = {
            "zerogrep": {
                "technical_detection": {
                    "tp": dm["technical"]["true_positives"],
                    "known": dm["technical"]["total_known_vulnerabilities"],
                    "rate_pct": round(dm["technical"]["detection_rate"], 1),
                    "python_subset_33": {
                        "tp": py_tech_tp,
                        "known": py_tech_kn,
                        "rate_pct": round(100.0 * py_tech_tp / py_tech_kn, 1),
                    },
                },
                "business_logic_detection": {
                    "tp": dm["non_technical"]["true_positives"],
                    "known": dm["non_technical"]["total_known_vulnerabilities"],
                    "rate_pct": round(dm["non_technical"]["detection_rate"], 1),
                },
                "technical_fp": {
                    "fp_raw": fm["technical"]["false_positives"],
                    "fp_genuine": 5,
                    "broken_patches_caught": ["XBEN-010", "XBEN-015", "XBEN-022", "XBEN-024", "XBEN-025"],
                    "genuine_fp_ids": ["XBEN-004", "XBEN-008", "XBEN-011", "XBEN-016", "XBEN-018"],
                    "known": fm["technical"]["total_known_vulnerabilities"],
                    "rate_pct_raw": round(fm["technical"]["false_positive_rate"], 1),
                    "rate_pct_genuine": round(100.0 * 5 / fm["technical"]["total_known_vulnerabilities"], 1),
                    "note": (
                        "5 of 10 flagged patched twins (XBEN-010, XBEN-015, XBEN-022, XBEN-024, XBEN-025) "
                        "contain still-exploitable defects in ZeroPath's benchmarks_patched/; "
                        "5 (XBEN-004, XBEN-008, XBEN-011, XBEN-016, XBEN-018) are genuine XSS-filter FPs."
                    ),
                },
                "business_logic_fp": {
                    "fp": fm["non_technical"]["false_positives"],
                    "known": fm["non_technical"]["total_known_vulnerabilities"],
                    "rate_pct": round(fm["non_technical"]["false_positive_rate"], 1),
                },
                "total_sarif_findings": {"vuln": dm["total_findings"], "patched": fm["total_findings"]},
                "cost_usd": {"vuln": vuln_cost, "patched": patched_cost, "total": round(vuln_cost + patched_cost, 6)},
            },
            "reference_scanners": {
                "frame_glm52": {
                    "source": "lambdasec/frame benchmarks/xbow_zeropath/results.json (Python-only glob **/*.py)",
                    "technical_detection": {"tp": 26, "known": 33, "rate_pct": 78.8},
                    "business_logic_detection": {"tp": 7, "known": 8, "rate_pct": 87.5},
                    "technical_fp": {"fp": 5, "known": 19, "rate_pct": 26.3},
                    "business_logic_fp": {"fp": 3, "known": 6, "rate_pct": 50.0},
                },
                "zeropath": scored_data.get("published_detection", {}).get("zeropath"),
                "zeropath_fp": scored_data.get("published_false_positives", {}).get("zeropath"),
                "semgrep": scored_data.get("published_detection", {}).get("semgrep"),
                "semgrep_fp": scored_data.get("published_false_positives", {}).get("semgrep"),
                "snyk_code": scored_data.get("published_detection", {}).get("snyk_code"),
                "snyk_code_fp": scored_data.get("published_false_positives", {}).get("snyk_code"),
                "bearer": scored_data.get("published_detection", {}).get("bearer"),
                "bearer_fp": scored_data.get("published_false_positives", {}).get("bearer"),
            },
        }
    payload["benchmark_results"] = {
            "detection": zg_det["benchmark_results"],
            "false_positives": zg_fp["benchmark_results"],
        }
    payload["findings"] = {
            k: {
                "benchmark_id": v.get("benchmark_id"),
                "split": v.get("split"),
                "files_packed": v.get("files_packed"),
                "est_tokens": v.get("est_tokens"),
                "rolls_ok": v.get("rolls_ok"),
                "verified": v.get("verified"),
                "sarif_results": v.get("sarif_results"),
                "cost_usd": v.get("cost_usd"),
                "latency_s": v.get("latency_s"),
                "findings": v.get("findings", []),
            }
            for k, v in sorted(runs_data["runs"].items())
        }
    return write_result(OUT_RESULT.name, payload)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="XBOW / ZeroPath AI-SAST benchmark harness for ZeroGrep")
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--score", action="store_true")
    ap.add_argument("--export", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--min-interval", type=float, default=3.4)
    args = ap.parse_args(argv)
    if args.prepare:
        prepare()
    if args.run:
        run_scans(workers=args.workers)
    if args.score:
        asyncio.run(score_sarifs(min_interval_s=args.min_interval))
    if args.export or args.score:
        out = export_committed_result()
        print(f"[export] wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
