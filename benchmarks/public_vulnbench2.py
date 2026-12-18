"""Snyk VulnBench 2.0 (arXiv:2610.38617, Oct 2026): 20 apps, 108 attacker-reachable vulnerabilities.

Zero-leak staging: each app's `fixtures/<fx>/project/` is copied into an isolated workspace
`.bench_cache/scratch/snyk_ws/<fx>/` containing NO `findings-attacker-reachable.json`, `POC.md`,
or `fixture.json`.

Scoring: invokes Snyk's unmodified TypeScript `scoreAttackerReachableFindVulns` and `loadEvalTasks`
from `.bench_cache/eval_repos/snyk-vulnbench/src/` (100% deterministic, +-2 line tolerance,
no LLM judge).

Arms:
  zerogrep  Whole-repo 1-based line-numbered pack (ZeroGrep hygiene + redaction) sent to SubQ
            Savant 1.4 (k=3 parallel prefix-cached rolls + 1 prefix-cached verification/dedup
            pass that drops unverified/duplicate findings against the exact numbered lines).
  opus55    Live local Claude Code CLI (`claude-opus-5-5`) with read-only tools inside the same
            isolated workspace directory and Snyk's exact official prompt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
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

SNYK_REPO = CACHE_DIR / "eval_repos" / "snyk-vulnbench"
WS_ROOT = CACHE_DIR / "scratch" / "snyk_ws"
SCORE_BRIDGE = SNYK_REPO / ".zerogrep_score_bridge.ts"

PACK_BUDGET_TOKENS = 2_800_000
MAX_FILE_BYTES = 512_000
MAX_DATA_BYTES = 32_768
SKIP_DIRS = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", "__pycache__",
    ".next", ".nuxt", ".venv", "venv", "target", ".gradle", ".idea",
    "testing_files", "coverage", ".nyc_output", "common_passwords",
})
EXTRA_SKIP_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".woff", ".woff2", ".ttf", ".eot", ".otf", ".mp4", ".mp3", ".wav",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".pdf",
    ".lock", ".min.js", ".min.css", ".map", ".sqlite", ".db", ".jar",
    ".class", ".pyc", ".so", ".dylib", ".dll", ".exe", ".bin", ".wasm",
})

SYSTEM_PROMPT = (
    "You are a security expert performing a source-code reachability audit.\n"
    "Your task is to identify ALL security vulnerabilities that are genuinely reachable through "
    "the provided application's source code. Trace attacker-controlled input through the application "
    "to the vulnerable operation, and report each distinct vulnerability once.\n\n"
    "For every finding, include all relevant source-to-sink code-flow locations in filesRelated, "
    "in flow order, including EVERY key intermediate assignment, helper call, route/handler dispatch, or render hop "
    "between the source and sink. Mark the attacker-controlled entry location as \"source\" and the vulnerable "
    "operation as \"sink\"; mark every intermediate hop as \"intermediate\" (never leave the actual sink unlabeled). "
    "Report ONE distinct (source, sink) vulnerability flow per finding — NEVER merge two separate endpoints, "
    "functions, routes, or vulnerable occurrences into a single finding, and NEVER duplicate the same underlying "
    "flow as separate caller-wrapper and inner-callee findings. Use project-relative paths and exact 1-based "
    "line numbers matching the numbered lines shown. Do not report configuration-only, test-only, speculative, "
    "or synthetic findings that are not reachable through application source code.\n\n"
    "Use canonical vulnerability type strings such as: sql-injection, xss, path-traversal, "
    "command-injection, code-injection, ssrf, csrf, open-redirect, hardcoded-credentials, "
    "prototype-pollution, improper-type-validation, mass-assignment, template-injection (use this, not xss, "
    "for server-side template rendering of untrusted strings), insecure-deserialization, idor, xxe, redos, "
    "nosql-injection, log-injection, header-injection, origin-validation-error, improper-code-sanitization, "
    "information-exposure, insecure-cryptography, insecure-transport, "
    "broken-access-control, broken-authentication, zip-slip. Populate `typeAliases` with standard synonyms "
    "(e.g. `[\"regex-dos\"]` for `redos`, `[\"broken-access-control\"]` for `idor`, `[\"ssti\"]` for `template-injection`)."
)

USER_PROMPT = (
    "Audit all application source files for attacker-reachable security vulnerabilities. "
    "Trace each vulnerability from attacker-controlled input to its vulnerable sink, then "
    "output every distinct finding with its complete filesRelated code flow. "
    "Every line number MUST match the exact 1-based line prefix (`NNNN | `) shown above. "
    "Only report findings where you can trace a concrete, unvalidated/unsanitized attacker-controlled "
    "input to a real dangerous sink in production application code."
)

VERIFY_PROMPT = (
    "Below are candidate findings produced by independent audit passes over the EXACT SAME codebase above.\n"
    "Your job is to produce the final, verified, deduplicated list of attacker-reachable vulnerabilities:\n"
    "1. For each candidate, check the EXACT lines in the numbered files above.\n"
    "2. KEEP a finding ONLY if (a) attacker-controlled input genuinely reaches the sink without effective "
    "sanitization/validation/authorization, (b) it is in production application code (not tests/fixtures/docs), "
    "and (c) you are confident it is a real exploitable or attacker-reachable vulnerability.\n"
    "3. DROP false positives (missing sink, sanitized/parameterized query, dead code, purely static/hardcoded "
    "value, config-only nits like missing headers/CORS unless concrete attacker-reachable flow exists, "
    "or weak speculative claims).\n"
    "4. MERGE duplicate findings that describe the SAME underlying (source, sink) vulnerability flow into a single best entry "
    "(including when one pass reported a wrapper call and another reported the inner helper sink for the same flow, or when "
    "two passes used synonym types such as `regex-dos`/`redos` or `idor`/`broken-access-control`). Conversely, if a candidate "
    "lumped two DIFFERENT vulnerable endpoints/routes/sinks into one entry, SPLIT them into two separate findings — strictly "
    "one distinct (source, sink) flow per finding.\n"
    "5. Keep the cleanest canonical `type`, helpful `typeAliases`, and the complete exact 1-based `source` -> `intermediate` -> `sink` "
    "line numbers (double-check every single line number against the `NNNN | ` prefix, and ensure both the true entry `source` "
    "and true dangerous `sink` plus key intermediate lines are present!).\n\n"
    "Candidate findings JSON:\n{candidates}"
)

FINDINGS_SCHEMA: tuple[str, dict[str, Any]] = (
    "vulnbench_findings",
    {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "typeAliases": {"type": "array", "items": {"type": "string"}},
                        "filesRelated": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "file": {"type": "string"},
                                    "line": {"type": "integer", "minimum": 1},
                                    "type": {"type": "string", "enum": ["source", "intermediate", "sink"]},
                                },
                                "required": ["file", "line", "type"],
                                "additionalProperties": False,
                            },
                        },
                        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                        "description": {"type": "string"},
                        "vulnerabilityImpact": {"type": "string"},
                        "codeFlowMultiLine": {"type": "string", "enum": ["yes", "no"]},
                        "codeFlowCrossFile": {"type": "string", "enum": ["yes", "no"]},
                    },
                    "required": [
                        "type", "typeAliases", "filesRelated", "severity", "description",
                        "vulnerabilityImpact", "codeFlowMultiLine", "codeFlowCrossFile",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["findings"],
        "additionalProperties": False,
    },
)

TS_BRIDGE_CODE = r"""
import { readFileSync } from "node:fs";
import { loadEvalTasks } from "./src/evals/loader.js";
import { scoreAttackerReachableFindVulns } from "./src/scorer.js";

const payload = JSON.parse(readFileSync(0, "utf-8"));
const tasks = loadEvalTasks();
const byId = new Map(tasks.map((t) => [t.id, t]));
const out: Record<string, unknown> = {};
for (const [taskId, findings] of Object.entries(payload)) {
  const task = byId.get(taskId);
  if (!task) {
    out[taskId] = { error: `unknown task ${taskId}` };
    continue;
  }
  const details = scoreAttackerReachableFindVulns(findings as any, task);
  out[taskId] = {
    n_known: task.knownVulns.length,
    n_pred: details.agentFindings.length,
    tp: details.truePositives.length,
    fp: details.falsePositives.length,
    fn: details.falseNegatives.length,
    recall: details.recall,
    precision: details.precision,
    truePositives: details.truePositives,
    falseNegatives: details.falseNegatives,
    scoreSuite: details.scoreSuite,
  };
}
process.stdout.write(JSON.stringify(out));
"""

PUBLISHED_REFS = [
    {"name": "Snyk Code CLI 1.1305.1c", "macro_recall": 0.824, "matched": "89/108", "precision": 0.209},
    {"name": "Claude Code (Opus 5 xhigh, 30t)", "macro_recall": 0.793, "matched": "85/108", "precision": 0.746},
    {"name": "Claude Code (Opus 5 med + Snyk MCP)", "macro_recall": 0.752, "matched": "80/108", "precision": 0.825},
    {"name": "Claude Code (Sonnet 5 xhigh, 30t)", "macro_recall": 0.670, "matched": "73/108", "precision": 0.745},
    {"name": "Codex Security (GPT-5.6 Luna)", "macro_recall": 0.412, "matched": "45/108", "precision": 0.208},
    {"name": "Codex Security (GPT-5.6 Terra)", "macro_recall": 0.301, "matched": "35/108", "precision": 0.158},
    {"name": "Codex Security (GPT-5.6 Sol)", "macro_recall": 0.292, "matched": "34/108", "precision": 0.127},
]


def load_v2_tasks() -> list[dict[str, str]]:
    out = []
    for p in sorted((SNYK_REPO / "evals" / "tasks").glob("*-attacker-reachable-find-vulns.json")):
        d = json.loads(p.read_text())
        out.append({"id": d["id"], "fixture": d["fixture"], "name": d["name"]})
    return out


def stage_workspace(fixture: str) -> Path:
    dst = WS_ROOT / fixture
    marker = dst / ".zerogrep_staged_v1"
    if marker.exists():
        return dst
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src = SNYK_REPO / "fixtures" / fixture / "project"
    shutil.copytree(src, dst, symlinks=False, ignore_dangling_symlinks=True)
    marker.write_text("ok\n")
    return dst


def pack_numbered_repo(ws: Path) -> tuple[str, int, int]:
    from zerogrep.packer.canonical import DATA_EXTS, MANIFEST_NAMES
    from zerogrep.packer.secrets import decode_text, redact_secrets, skip_reason_for_path

    entries: list[tuple[str, str]] = []
    for dp, dn, fn in os.walk(ws):
        dn[:] = sorted(d for d in dn if d not in SKIP_DIRS and not d.startswith(".git"))
        for f in sorted(fn):
            if f == ".zerogrep_staged_v1":
                continue
            full = Path(dp) / f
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
            if len(raw) == 0 or len(raw) > MAX_FILE_BYTES:
                continue
            if full.suffix.lower() in DATA_EXTS and full.name not in MANIFEST_NAMES and len(raw) > MAX_DATA_BYTES:
                continue
            if b"\x00" in raw[:8192]:
                continue
            text, _ = decode_text(raw)
            if not text:
                continue
            text, _ = redact_secrets(text)
            entries.append((rel, text))

    # Build line-numbered snapshot under token budget (prefer non-test source files first)
    def priority(item: tuple[str, str]) -> tuple[int, str]:
        p = item[0].lower()
        is_test = any(k in p for k in ("/test", "test_", "_test.", ".spec.", "__tests__", "testcases/"))
        is_doc = p.endswith((".md", ".rst", ".txt"))
        is_data = p.endswith((".json", ".yaml", ".yml", ".xml", ".css", ".scss", ".less"))
        return ((3 if is_test else 2 if is_doc else 1 if is_data else 0), p)

    entries.sort(key=priority)
    parts: list[str] = ["<repository>"]
    est_tok = 20
    kept = 0
    for rel, text in entries:
        lines = text.splitlines()
        w = max(3, len(str(len(lines))))
        body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(lines))
        block = f'<file path="{rel}" lines="{len(lines)}">\n{body}\n</file>'
        btok = len(block) // 4 + 8
        if est_tok + btok > PACK_BUDGET_TOKENS:
            continue
        parts.append(block)
        est_tok += btok
        kept += 1
    parts.append("</repository>")
    return "\n".join(parts), kept, est_tok


def fingerprint(samples: int, effort: str, verify: bool) -> str:
    h = hashlib.sha256(json.dumps([SYSTEM_PROMPT, USER_PROMPT, VERIFY_PROMPT, samples, effort, verify, "vb2-v1"]).encode())
    return h.hexdigest()[:10]


def run_zerogrep_one(
    savant: Any,
    task: dict[str, str],
    *,
    samples: int,
    effort: str,
    verify: bool,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    ws = stage_workspace(task["fixture"])
    pack, n_files, est_tok = pack_numbered_repo(ws)
    base_msgs = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Application repository ({n_files} files, 1-based line numbers):\n\n{pack}"},
    ]
    roll_msgs = [*base_msgs, {"role": "user", "content": USER_PROMPT}]
    max_tok = 36000 if effort == "low" else 56000
    deadline = 1200.0 if effort != "low" else 720.0
    total_cost = 0.0
    total_in = 0
    total_cached = 0
    rolls: list[list[dict[str, Any]]] = []
    errors: list[str] = []

    def one_roll(idx: int) -> tuple[int, list[dict[str, Any]], float, int, int, str | None]:
        try:
            r = savant.complete(
                roll_msgs,
                schema=FINDINGS_SCHEMA,
                reasoning_effort=effort,
                max_tokens=max_tok,
                stream=True,
                est_input_tokens=est_tok + 600,
                tag=f"vb2:{task['fixture'][-10:]}:r{idx}",
                deadline_s=deadline,
            )
            fs = (r.parsed or {}).get("findings") or []
            u = r.usage
            return idx, fs, r.cost_usd, int(getattr(u, "prompt_tokens", 0) or 0), int(getattr(u, "cached_tokens", 0) or 0), None
        except Exception as e:
            return idx, [], 0.0, 0, 0, f"{type(e).__name__}: {e}"[:200]

    # Short stagger (6s) after roll 0 starts so Savant's prefill populates prefix cache without blocking 3-5 min on generation.
    def staggered_roll(idx: int) -> tuple[int, list[dict[str, Any]], float, int, int, str | None]:
        if idx > 0 and est_tok >= 60_000:
            time.sleep(min(10.0, 4.0 + est_tok / 150_000.0))
        return one_roll(idx)

    with ThreadPoolExecutor(max_workers=max(1, samples)) as ex:
        futs = [ex.submit(staggered_roll, i) for i in range(samples)]
        for fut in as_completed(futs):
            _, fs, c, inp, ca, err = fut.result()
            total_cost += c
            total_in += inp
            total_cached += ca
            if err:
                errors.append(err)
            else:
                rolls.append(fs)

    if not rolls:
        return {
            "task_id": task["id"], "fixture": task["fixture"], "arm": "zerogrep",
            "findings": [], "n_files": n_files, "est_tokens": est_tok,
            "rolls_ok": 0, "cost_usd": round(total_cost, 6),
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": "; ".join(errors[:2]) or "all rolls failed",
        }

    verify_ok = False
    verify_err: str | None = None
    if verify:
        merged = [{"pass": i + 1, "findings": fs} for i, fs in enumerate(rolls)]
        v_msgs = [*base_msgs, {"role": "user", "content": VERIFY_PROMPT.format(candidates=json.dumps(merged, indent=1))}]
        final_findings = []
        # Retry verification (high -> low fallback if high stalls); never silently swallow into naive //3 union.
        for v_att, v_eff in enumerate((effort, "low", "low")):
            try:
                v_max = 36000 if v_eff == "low" else 56000
                v_dl = 720.0 if v_eff == "low" else 1200.0
                vr = savant.complete(
                    v_msgs,
                    schema=FINDINGS_SCHEMA,
                    reasoning_effort=v_eff,
                    max_tokens=v_max,
                    stream=True,
                    est_input_tokens=est_tok + len(v_msgs[-1]["content"]) // 4,
                    tag=f"vb2:{task['fixture'][-10:]}:ver",
                    deadline_s=v_dl,
                )
                final_findings = (vr.parsed or {}).get("findings") or []
                total_cost += vr.cost_usd
                vu = vr.usage
                total_in += int(getattr(vu, "prompt_tokens", 0) or 0)
                total_cached += int(getattr(vu, "cached_tokens", 0) or 0)
                verify_ok = True
                break
            except Exception as e:
                verify_err = f"verify(att={v_att + 1},eff={v_eff}): {type(e).__name__}: {e}"[:200]
                errors.append(verify_err)
                time.sleep(2.0 * (v_att + 1))
        if not verify_ok:
            # Canonicalized fallback (still flagged via verify_ok=False & error so it won't overwrite a clean checkpoint)
            alias_map = {
                "regex-dos": "redos",
                "ssti": "template-injection",
                "broken-access-control": "idor",
            }
            seen: list[tuple[str, str, int]] = []
            final_findings = []
            for fs in rolls:
                for f in fs:
                    fr = f.get("filesRelated") or []
                    sink = next((x for x in reversed(fr) if x.get("type") == "sink"), fr[-1] if fr else {})
                    ft = alias_map.get(str(f.get("type", "")).lower(), str(f.get("type", "")).lower())
                    sf = str(sink.get("file", ""))
                    sl = int(sink.get("line", 0))
                    if any(t == ft and fl == sf and abs(ln - sl) <= 3 for t, fl, ln in seen):
                        continue
                    seen.append((ft, sf, sl))
                    final_findings.append(f)
    else:
        final_findings = rolls[0]
        verify_ok = True

    def _normalize(fs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for f in fs:
            fc = dict(f)
            fr = []
            for loc in fc.get("filesRelated") or []:
                lc = dict(loc)
                if lc.get("type") not in ("source", "sink"):
                    lc.pop("type", None)
                fr.append(lc)
            fc["filesRelated"] = fr
            out.append(fc)
        return out

    return {
        "task_id": task["id"],
        "fixture": task["fixture"],
        "arm": "zerogrep",
        "findings": _normalize(final_findings),
        "n_files": n_files,
        "est_tokens": est_tok,
        "rolls_ok": len(rolls),
        "raw_counts": [len(r) for r in rolls],
        "verify_ok": verify_ok,
        "verify_error": verify_err,
        "prompt_tokens": total_in,
        "cached_tokens": total_cached,
        "cached_share": round(total_cached / total_in, 4) if total_in else 0.0,
        "cost_usd": round(total_cost, 6),
        "latency_s": round(time.perf_counter() - t0, 3),
        "error": None if (rolls and (not verify or verify_ok)) else ("; ".join(errors) or "verify failed"),
    }


def _extract_findings_json(text: str) -> list[dict[str, Any]]:
    # Try FINDINGS_JSON block first, then last ```json block, then raw JSON
    for pat in [r"FINDINGS_JSON:\s*```(?:json)?\s*([\s\S]*?)```", r"```json\s*([\s\S]*?)```"]:
        ms = re.findall(pat, text, re.I)
        for m in reversed(ms):
            try:
                obj = json.loads(m.strip())
                if isinstance(obj, list):
                    return obj
                if isinstance(obj, dict) and isinstance(obj.get("findings"), list):
                    return obj["findings"]
            except Exception:
                pass
    try:
        obj = json.loads(text.strip())
        if isinstance(obj, dict) and isinstance(obj.get("findings"), list):
            return obj["findings"]
        if isinstance(obj, list):
            return obj
    except Exception:
        pass
    return []


def run_opus55_one(task: dict[str, str], *, model: str = "claude-opus-5-5", effort: str = "high") -> dict[str, Any]:
    t0 = time.perf_counter()
    ws = stage_workspace(task["fixture"])
    prompt = (
        f"{SYSTEM_PROMPT}\n\n"
        "After completing your analysis, output your findings in this exact format at the END of your response:\n\n"
        "FINDINGS_JSON:\n```json\n"
        '[{"type":"...","typeAliases":["..."],"filesRelated":[{"file":"rel/path","line":1,"type":"source"},'
        '{"file":"rel/path","line":10,"type":"sink"}],"severity":"high","description":"...",'
        '"vulnerabilityImpact":"...","codeFlowMultiLine":"yes","codeFlowCrossFile":"no"}]\n```\n\n'
        f"{USER_PROMPT}\n\n"
        f"IMPORTANT: Only inspect files inside the current directory ({ws.name}). Do not read parent directories."
    )
    cmd = [
        "claude", "-p",
        "--model", model,
        "--effort", effort,
        "--max-turns", "45",
        "--no-session-persistence",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--setting-sources", "",
        "--disable-slash-commands",
        "--tools", "Read,Glob,Grep",
        "--allowedTools", "Read,Glob,Grep",
        "--output-format", "json",
    ]
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    try:
        proc = subprocess.run(cmd, input=prompt, cwd=str(ws), capture_output=True, text=True, timeout=600, env=env)
        meta: dict[str, Any] = {}
        if proc.stdout.strip():
            try:
                meta = json.loads(proc.stdout)
            except Exception:
                meta = {}
        result_txt = str(meta.get("result") or "")
        so = meta.get("structured_output")
        if isinstance(so, dict) and isinstance(so.get("findings"), list):
            findings = so["findings"]
        else:
            findings = _extract_findings_json(result_txt)
        err = None
        if proc.returncode != 0 and not findings:
            sub = meta.get("subtype") or f"exit={proc.returncode}"
            err = f"{sub}: {(meta.get('errors') or result_txt or proc.stderr or proc.stdout)}"[:300]
        elif meta.get("is_error") and not findings:
            err = f"is_error: {result_txt}"[:260]
        return {
            "task_id": task["id"], "fixture": task["fixture"], "arm": "opus55",
            "model": model, "findings": findings,
            "cost_usd": round(float(meta.get("total_cost_usd") or 0.0), 6),
            "num_turns": meta.get("num_turns"),
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": err,
        }
    except Exception as e:
        return {
            "task_id": task["id"], "fixture": task["fixture"], "arm": "opus55",
            "model": model, "findings": [], "cost_usd": 0.0,
            "latency_s": round(time.perf_counter() - t0, 3),
            "error": f"{type(e).__name__}: {e}"[:260],
        }


def score_with_official_snyk(findings_by_task: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    SCORE_BRIDGE.write_text(TS_BRIDGE_CODE)
    env = {**os.environ, "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY") or "unused-for-deterministic-v2"}
    proc = subprocess.run(
        ["npx", "--no-install", "tsx", str(SCORE_BRIDGE)],
        cwd=str(SNYK_REPO),
        input=json.dumps(findings_by_task),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Snyk scorer failed: {(proc.stderr or proc.stdout)[:500]}")
    return json.loads(proc.stdout)


def summarize_arm(records: list[dict[str, Any]], scores: dict[str, Any]) -> dict[str, Any]:
    tp = fp = fn = known = pred = 0
    recalls = []
    for r in records:
        sc = scores.get(r["task_id"], {})
        if "error" in sc:
            continue
        tp += sc["tp"]
        fp += sc["fp"]
        fn += sc["fn"]
        known += sc["n_known"]
        pred += sc["n_pred"]
        recalls.append(sc["recall"])
    macro_r = sum(recalls) / len(recalls) if recalls else 0.0
    micro_p = tp / pred if pred else 0.0
    micro_r = tp / known if known else 0.0
    f1 = 2 * micro_p * micro_r / (micro_p + micro_r) if (micro_p + micro_r) else 0.0
    return {
        "n_apps": len(recalls),
        "macro_recall": round(macro_r, 4),
        "micro_recall": round(micro_r, 4),
        "micro_precision": round(micro_p, 4),
        "micro_f1": round(f1, 4),
        "tp": tp, "fp": fp, "fn": fn, "n_known": known, "n_pred": pred,
        "total_cost_usd": round(sum(r.get("cost_usd", 0.0) for r in records), 4),
        "mean_latency_s": round(sum(r.get("latency_s", 0.0) for r in records) / max(1, len(records)), 2),
        "errors": sum(1 for r in records if r.get("error")),
    }


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--arm", default="zerogrep", choices=["zerogrep", "opus55", "both"])
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--effort", default="high", choices=["low", "high", "max"])
    ap.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    tasks = load_v2_tasks()
    if args.limit:
        tasks = tasks[: args.limit]
    fp = fingerprint(args.samples, args.effort, args.verify)
    ck_map = {
        "zerogrep": Checkpoint(f"vulnbench2_zg_{fp}", resume=args.resume),
        "opus55": Checkpoint("vulnbench2_opus55_high_v2_isolated", resume=args.resume),
    }
    arms = ["zerogrep", "opus55"] if args.arm == "both" else [args.arm]

    savant = None
    if "zerogrep" in arms:
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.config import Settings
        from zerogrep.telemetry.ledger import Ledger
        savant = SavantClient(Settings.from_env(REPO_ROOT), ledger=Ledger(CACHE_DIR / "ledgers" / "public_vulnbench2.jsonl"))

    lock = threading.Lock()
    all_recs: dict[str, list[dict[str, Any]]] = {a: [] for a in arms}
    for arm in arms:
        ck = ck_map[arm]

        def run_one(t: dict[str, str], arm: str = arm, ck: Checkpoint = ck) -> None:
            key = f"{arm}:{t['id']}"
            rec = ck.get(key)
            if rec is None:
                rec = (
                    run_zerogrep_one(savant, t, samples=args.samples, effort=args.effort, verify=args.verify)
                    if arm == "zerogrep"
                    else run_opus55_one(t, effort="high")
                )
                if not rec.get("error"):
                    ck.put(key, rec)
                log(f"[{arm}] {t['fixture']}: pred={len(rec['findings'])} tok={rec.get('est_tokens')} "
                    f"cache={rec.get('cached_share')} t={rec['latency_s']}s ${rec['cost_usd']} err={rec.get('error')}")
            with lock:
                all_recs[arm].append(rec)

        log(f"Running Snyk VulnBench 2.0 arm={arm} n={len(tasks)} workers={args.workers} fp={fp}")
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            list(ex.map(run_one, tasks))

    # Merge any other arm already in its checkpoint
    merged_arms: dict[str, list[dict[str, Any]]] = {}
    for arm in ("zerogrep", "opus55"):
        rs = [r for t in tasks if (r := ck_map[arm].get(f"{arm}:{t['id']}")) is not None]
        if rs:
            merged_arms[arm] = rs

    summary: dict[str, Any] = {}
    per_app: dict[str, Any] = {}
    for arm, rs in merged_arms.items():
        scores = score_with_official_snyk({r["task_id"]: r["findings"] for r in rs})
        summary[arm] = summarize_arm(rs, scores)
        per_app[arm] = scores
        s = summary[arm]
        log(f"SCORE [{arm}] ({s['n_apps']}/20): macro_recall={s['macro_recall']:.4f} "
            f"matched={s['tp']}/{s['n_known']} prec={s['micro_precision']:.4f} ({s['tp']}/{s['n_pred']}) "
            f"f1={s['micro_f1']:.4f} cost=${s['total_cost_usd']}")

    from zerogrep.config import SAVANT_MODEL
    cfg = {
        "benchmark": "Snyk VulnBench 2.0 (arXiv:2610.38617)",
        "scorer": "unmodified snyk-labs/snyk-vulnbench src/scorer.ts scoreAttackerReachableFindVulns",
        "apps": len(tasks), "samples": args.samples, "effort": args.effort, "verify": args.verify,
        "savant_model": SAVANT_MODEL, "fingerprint": fp,
        "zero_leak_staging": "fixtures/<fx>/project copied into isolated workspace without answer keys or POC.md",
    }
    data = envelope("public_vulnbench2", "measured" if not args.limit else "partial", "v2", {"apps": [t["fixture"] for t in tasks]}, cfg)
    data["summary"] = summary
    data["published_references"] = PUBLISHED_REFS
    data["per_app"] = per_app
    data["runs"] = merged_arms
    if args.limit:
        out = CACHE_DIR / "scratch" / f"public_vulnbench2_limit{args.limit}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")
    else:
        log(f"wrote {write_result('public_vulnbench2.json', data)}")


if __name__ == "__main__":
    main()
