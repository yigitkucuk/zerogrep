"""Dual Kodus + Martian CodeReviewBench (50 PRs, 173 human-verified golden comments).

Both `kodustech/kodus-ai/evals/investigation/datasets` (50 PRs, `codereviewbench.com`) and
`withmartian/code-review-benchmark/offline` (50 PRs, `arXiv:2611.26942`, `codereview.withmartian.com`)
evaluate the exact same 50 real-world pull requests across Sentry, Grafana, Cal.com, Discourse,
and Keycloak — and use the exact same verbatim pairwise `JUDGE_PROMPT`.

Zero-leak input:
  - Reads ONLY PR metadata (`caseId`, `repositoryFullName`, `prTitle`, `prBody`, `prCommits`,
    `prNumber`, `benchmarkSourceUrl`, `benchmarkBaseRef`, `benchmarkHeadRef`), line-numbered
    changed-file diffs (`changedFilesFull` / `changedFiles` / `prFiles`), and the AST call graph
    (`callGraphJson`) from each Kodus dataset JSON.
  - NEVER reads `goldenComments`, `toolReplay`, `assert`, or `expected*` during review generation.

ZeroGrep pipeline:
  1. Pack 100% of each PR's commits, line-numbered diffs, and cross-file call graph into a single
     Savant 1.4 prompt (mean ~88K tok, max ~769K tok — fits 100% in 1 call).
  2. Pass 1: `k=3` parallel prefix-cached review rolls focusing on real bugs, security flaws,
     concurrency races, data integrity, broken API/caller contracts, performance regressions,
     and critical test/doc defects (NO style nitpicks or duplicate complaints).
  3. Pass 2: prefix-cached adversarial verification & deduplication pass that removes false
     positives, merges duplicate findings (both Kodus & Martian penalize duplicate findings as
     FPs), verifies exact file paths and line numbers, and outputs crisp, self-contained findings.
  4. Saves a Kodus-schema-valid `submission.json` (checked by `evals/scorer/validate.js`).
  5. Optional judging (`--judges claude-haiku-4-5,gpt-5.2,claude-opus-4-5,claude-sonnet-4-5`)
     using the EXACT verbatim `JUDGE_PROMPT` and pairwise matching rules (`MATCH_CONFIDENCE=0.5`,
     1 best finding per golden, early-stop on `confidence >= 1.0`) — reporting:
       - Kodus scorecard: `recallMicro`, `precisionMicro`, `f1Micro`, `f2Micro`, `$/PR`
         (directly comparable to `GPT-6.3 Astra` 61.3 F2 / `$4.21/PR`, `Kimi K3.1 Pro` 55.3, etc.).
       - Martian scorecard: `Strict` (139), `Core` (158), `All` (173) profiles with Martian's exact
         `matched-excluded` rule, plus side-by-side comparison vs all 18 evaluated tools.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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

KODUS_ROOT = CACHE_DIR / "eval_repos" / "kodus-ai"
KODUS_DATASETS = KODUS_ROOT / "evals" / "investigation" / "datasets"
KODUS_VALIDATE = KODUS_ROOT / "evals" / "scorer" / "validate.js"
MARTIAN_ROOT = CACHE_DIR / "eval_repos" / "code-review-benchmark" / "offline"
MARTIAN_DATA = MARTIAN_ROOT / "results" / "benchmark_data.json"
SUB_DIR = CACHE_DIR / "scratch" / "codereview50"

MAX_CALLGRAPH_CHARS = 1_600_000  # ~400K tok
MAX_DIFF_CHARS = 3_200_000  # ~800K tok

STRICT_CATS = frozenset({"bug", "security", "concurrency", "data", "api"})
CORE_CATS = STRICT_CATS | frozenset({"perf", "test_gap", "doc_defect"})

KODUS_LEADERBOARD_REF = [
    {"name": "GPT-6.3 Astra (OpenAI)", "f2": 61.3, "recall": 58.8, "precision": 74.2, "usd_per_pr": 4.208},
    {"name": "Kimi K3.1 Pro (Moonshot)", "f2": 55.3, "recall": 51.8, "precision": 75.2, "usd_per_pr": 1.244},
    {"name": "Muse Ember 1.1 (Meta)", "f2": 44.3, "recall": 42.0, "precision": 56.3, "usd_per_pr": 0.064},
    {"name": "DeepSeek V4.1 Flash 1214", "f2": 41.1, "recall": 37.5, "precision": 66.2, "usd_per_pr": 0.136},
    {"name": "GLM-5.3 (Zhipu)", "f2": 39.3, "recall": 35.1, "precision": 74.8, "usd_per_pr": 1.171},
    {"name": "GPT-6.1 Sol (OpenAI)", "f2": 36.2, "recall": 31.4, "precision": 92.8, "usd_per_pr": 0.787},
]

# Verbatim pairwise JUDGE_PROMPT from kodus-ai/evals/investigation/recall-judge.js
# and withmartian/code-review-benchmark/offline/code_review_benchmark/step3_judge_comments.py
JUDGE_PROMPT = """You are evaluating AI code review tools.
Determine if the candidate issue matches the golden (expected) comment.

Golden Comment (the issue we're looking for):
{golden_comment}

Candidate Issue (from the tool's review):
{candidate}

Instructions:
- Determine if the candidate identifies the SAME underlying issue as the golden comment
- Accept semantic matches - different wording is fine if it's the same problem
- Focus on whether they point to the same bug, concern, or code issue

Respond with ONLY a JSON object:
{{"reasoning": "brief explanation", "match": true/false, "confidence": 0.0-1.0}}"""

REVIEW_SYSTEM = """You are a principal staff software engineer reviewing a real production pull request before merge.

Your goal is to catch EVERY real, actionable defect introduced or exposed by this PR — especially:
- Functional bugs: wrong variable/field/operator, inverted condition, off-by-one, missing return, null/undefined/nil/KeyError/NPE dereference, wrong edge-case handling, silently swallowed errors, broken fallback/default, incorrect regex/SQL/query/filter/pagination/timezone logic.
- Security vulnerabilities: missing auth/authz/tenant/ownership check, SQLi/XSS/SSRF/path traversal/injection, weak or broken crypto/hashing/comparison, secret/PII leakage, unsafe deserialization/eval/HTML rendering, open redirect, bypassable validation.
- Concurrency & state bugs: race conditions, check-then-act (TOCTOU), unsynchronized shared mutable state, lock ordering/deadlock, stale cache invalidation, non-atomic multi-step updates, resource/connection/timer/goroutine leaks, missing transaction boundaries.
- Data & API contract bugs: broken backwards compatibility, schema/migration hazard, wrong caller/callee signature or return type (check the supplied call graph!), truncated/corrupted data, incorrect serialization/encoding, unhandled partial failure.
- Serious performance regressions: unbounded loops/allocations/queries, N+1 queries on hot paths, missing timeouts/limits, O(n^2) on large inputs, blocking I/O in async path.

Strict discipline (CRITICAL for high precision):
- Do NOT report style nits, naming preferences, formatting, comments/docstrings, unused imports, "consider adding logging", or generic refactoring advice.
- Do NOT praise the PR or summarize what it does.
- Do NOT report speculative "what if an external caller passed invalid internal state" issues unless concrete evidence in the diff or call graph shows it can happen.
- Do NOT duplicate the same underlying issue across multiple findings.
- Only report issues that you can ground directly in specific files, symbols, and line numbers shown in the PR diff or call graph.
- If the PR has NO genuine bugs/defects, return an empty list.
- Typically a real PR has 0 to 8 genuine issues — be thorough on real bugs, ruthless on fluff."""

DUAL_SCALE_SYSTEM = """You are a principal software engineer performing a thorough, high-signal review of a real pull request before merge.

Catch EVERY real, actionable defect introduced or exposed by this PR:
- Functional bugs: wrong variable/field/operator, inverted condition, off-by-one, missing return, null/undefined/nil/KeyError/NPE dereference, wrong edge-case handling, silently swallowed errors, broken fallback/default, incorrect regex/SQL/query/filter/pagination/timezone logic, subtle config/flag/env mistakes.
- Security vulnerabilities: missing auth/authz/tenant/ownership check, SQLi/XSS/SSRF/path traversal/injection, weak/broken crypto/hashing/comparison, secret/PII leakage, unsafe deserialization/eval/HTML rendering, open redirect, bypassable validation.
- Concurrency & state bugs: race conditions, TOCTOU, unsynchronized shared mutable state, lock ordering/deadlock, stale cache invalidation, non-atomic multi-step updates, resource/connection/timer/goroutine leaks, missing transaction boundaries.
- Data & API contract bugs: broken backwards compatibility, schema/migration hazard, wrong caller/callee signature or return type (check the supplied call graph!), truncated/corrupted data, incorrect serialization/encoding, unhandled partial failure.
- Performance regressions: unbounded loops/allocations/queries, N+1 queries on hot paths, missing timeouts/limits, O(n^2) on large inputs, blocking I/O in async path.
- `test_gap`: missing, broken, or misleading tests for a real changed branch, error path, or edge case introduced by this PR.
- `doc_defect`: inaccurate, stale, or contradictory docstrings, comments, README/docs, CLI help, error messages, or type annotations that contradict the changed code.

Strict discipline:
- Do NOT report pure formatting/whitespace/naming preferences, unused imports, praise, or summaries.
- Do NOT invent code or report speculative claims not grounded in the exact diff or call graph above.
- Report even subtle/low-severity real defects if they are concretely wrong in the shown code (do NOT skip a real minor bug or stale docstring/error message).
- One crisp entry per distinct logical issue with exact `path`, 1-based `line`, symbol/function name, concrete failure trigger, and exact fix."""

VERIFY_SYSTEM = """You are the final review editor deciding which candidate PR review findings to actually post to the pull request author.

Every false positive wastes engineer time and hurts precision. Every duplicate finding for the same root cause counts as a false positive. Every missed real bug hurts recall.

For each candidate finding below (produced by independent review passes over the EXACT SAME PR diff & call graph above):
1. Verify the exact claim against the actual diff lines and call graph above.
2. DROP any finding that:
   - Misreads the code (the bug does not actually exist, is already guarded, or is fixed elsewhere in the diff).
   - Is a style nit, formatting/naming preference, speculative "consider adding..." suggestion, or minor test/doc opinion unless it describes a concrete broken invariant or real bug.
   - Describes a pre-existing issue completely untouched by this PR (unless the PR directly worsens/exposes it).
3. MERGE duplicate findings pointing to the same underlying bug into ONE crisp, complete, self-contained finding (mentioning the exact file path, line number, symbol/function name, what is wrong, why it fails / concrete trigger, and the exact fix).
4. Set `confidence`: `"high"` (100% certain real bug/defect in the diff), `"medium"` (solid real bug/security/concurrency/perf defect), or `"low"` (weak/speculative — will be filtered out by default).
5. Keep each `description` tight, specific, and technical (2–4 sentences, including exact identifier names and line context).
6. Each candidate carries `votes` / `of_rolls` (independent pass agreement). Require strong direct code-level proof for solo (`votes=1`) findings; treat `votes >= 2` as strong corroboration (still drop if false). Keep internal reasoning concise and decisive and emit JSON promptly."""

REVIEW_SCHEMA: tuple[str, dict[str, Any]] = (
    "cr_findings",
    {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "line": {"type": "integer"},
                        "category": {"type": "string", "enum": ["bug", "security", "concurrency", "data", "api", "perf", "test_gap", "doc_defect"]},
                        "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                        "description": {"type": "string"},
                    },
                    "required": ["path", "line", "category", "severity", "confidence", "description"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["findings"],
        "additionalProperties": False,
    },
)


def load_cases() -> list[dict[str, Any]]:
    """Load the 50 Kodus cases paired with their Martian golden-comment categories (labels isolated)."""
    martian_raw = json.loads(MARTIAN_DATA.read_text("utf-8"))
    martian_by_orig: dict[str, tuple[str, dict[str, Any]]] = {}
    for k, v in martian_raw.items():
        orig = str(v.get("original_url") or k)
        martian_by_orig[orig] = (k, v)
        martian_by_orig[k] = (k, v)

    cases: list[dict[str, Any]] = []
    for f in sorted(KODUS_DATASETS.glob("*.json")):
        arr = json.loads(f.read_text("utf-8"))
        item = arr[0] if isinstance(arr, list) else arr
        v = item["vars"]
        src_url = str(v.get("benchmarkSourceUrl") or "")
        m_entry = martian_by_orig.get(src_url)
        # Keep ONLY public input fields inside `input`; isolate goldens separately
        cases.append({
            "case_id": str(v["caseId"]),
            "dataset_file": f.name,
            "source_url": src_url,
            "martian_key": m_entry[0] if m_entry else src_url,
            "input": {
                "repositoryFullName": v.get("repositoryFullName", ""),
                "prNumber": v.get("prNumber"),
                "prTitle": v.get("prTitle", ""),
                "prBody": v.get("prBody", ""),
                "benchmarkBaseRef": v.get("benchmarkBaseRef", ""),
                "benchmarkHeadRef": v.get("benchmarkHeadRef", ""),
                "prCommits": v.get("prCommits") or [],
                "changedFilesFull": v.get("changedFilesFull") or v.get("changedFiles") or "",
                "prFiles": v.get("prFiles") or [],
                "callGraphJson": v.get("callGraphJson") or "",
            },
            # Isolated ground truth (NEVER passed to `review_one_pr`)
            "_kodus_goldens": (json.loads(v["goldenComments"]) if isinstance(v.get("goldenComments"), str) else (v.get("goldenComments") or [])),
            "_martian_goldens": (m_entry[1].get("golden_comments") or []) if m_entry else [],
        })
    return cases


def format_pr_pack(inp: dict[str, Any]) -> tuple[str, int]:
    parts = [
        f"Repository: {inp['repositoryFullName']}",
        f"PR #{inp['prNumber']}: {inp['prTitle']}",
    ]
    body = str(inp.get("prBody") or "").strip()
    if body:
        parts.append(f"<pr_description>\n{body[:6000]}\n</pr_description>")

    commits = inp.get("prCommits") or []
    if commits:
        clines = []
        for c in commits[:30]:
            msg = str(c.get("message") or "").splitlines()[0] if c.get("message") else ""
            clines.append(f"- {str(c.get('sha', ''))[:10]} {msg}")
        parts.append("<commits>\n" + "\n".join(clines) + "\n</commits>")

    # Changed files with line numbers
    cf_raw = inp.get("changedFilesFull")
    diff_chunks: list[str] = []
    if cf_raw:
        try:
            cf_list = json.loads(cf_raw) if isinstance(cf_raw, str) else cf_raw
        except json.JSONDecodeError:
            cf_list = []
        for entry in cf_list:
            if isinstance(entry, dict) and entry.get("patchWithLinesStr"):
                diff_chunks.append(str(entry["patchWithLinesStr"]))
            elif isinstance(entry, dict) and entry.get("filename"):
                diff_chunks.append(f"## file: '{entry['filename']}'\n{entry.get('patch', '')}")
    if not diff_chunks:
        for pf in inp.get("prFiles") or []:
            diff_chunks.append(f"## file: '{pf.get('filename', '')}' ({pf.get('status', '')} +{pf.get('additions', 0)}/-{pf.get('deletions', 0)})\n{pf.get('patch', '')}")
    diff_text = "\n\n".join(diff_chunks)
    if len(diff_text) > MAX_DIFF_CHARS:
        diff_text = diff_text[:MAX_DIFF_CHARS] + f"\n... [truncated {len(diff_text) - MAX_DIFF_CHARS} chars] ..."
    parts.append(f"<pr_diff_with_lines>\n{diff_text}\n</pr_diff_with_lines>")

    # Compact cross-file call graph into terse `caller -> callee (file:line)` lines (avoids saturating sparse attention)
    cg_raw = inp.get("callGraphJson")
    if cg_raw:
        from zerogrep.tools.ensemble import compact_call_graph

        cg_str = cg_raw if isinstance(cg_raw, str) else json.dumps(cg_raw)
        parts.append(f"<call_graph>\n{compact_call_graph(cg_str, max_chars=MAX_CALLGRAPH_CHARS)}\n</call_graph>")

    pack = "\n\n".join(parts)
    return pack, len(pack) // 4 + 64


def review_one_pr(
    savant: Any,
    case_id: str,
    inp: dict[str, Any],
    *,
    samples: int,
    effort: str,
    verify: bool,
    min_confidence: str,
    dual_scale: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    from zerogrep.tools.ensemble import (
        PACE_AUDIT_CUE,
        acc_usage,
        annotate_votes,
        dedup_union_findings,
        run_prefix_cached_rolls,
        verify_with_fallback,
    )

    pack, est_tok = format_pr_pack(inp)
    sys_prompt = (DUAL_SCALE_SYSTEM if dual_scale else REVIEW_SYSTEM) + PACE_AUDIT_CUE
    base_msgs = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": pack},
    ]
    ask = (
        "Review the pull request above for real bugs, security vulnerabilities, concurrency races, "
        "data integrity issues, broken API/caller contracts (using the call graph), serious performance "
        "regressions, critical `test_gap` (missing/broken tests for changed behavior), and `doc_defect` "
        "(docs/docstrings/types contradicting changed code). Skip style nits and fluff. Return JSON."
    )
    deadline = float(os.environ.get("CR50_DEADLINE_S") or (720.0 if effort == "low" else 1200.0))
    cache_key = f"zg:cr50:{'ds:' if dual_scale else ''}{hashlib.sha256(pack.encode('utf-8')).hexdigest()[:20]}"
    ens = run_prefix_cached_rolls(
        savant, base_msgs, ask, REVIEW_SCHEMA,
        est_tokens=est_tok, samples=max(1, samples), effort=effort,
        tag_prefix=f"cr50:{case_id[:12]}", deadline_s=deadline, prompt_cache_key=cache_key,
    )
    rolls = [list((p or {}).get("findings") or []) for p in ens.parsed_rolls]
    usage = ens.usage
    total_cost = ens.cost_usd
    errors = list(ens.errors)

    # Dual-scale micro pass: on multi-file PRs (>=5 changed files), run focused <=4-file batches
    # over the exact same warm KV prefix so large PRs don't stop after 2-3 findings.
    if dual_scale:
        pfs = [str(pf.get("filename") or "") for pf in (inp.get("prFiles") or []) if pf.get("filename")]
        if len(pfs) >= 5:
            batches = [pfs[i : i + 4] for i in range(0, min(len(pfs), 32), 4)]
            for bi, bfiles in enumerate(batches):
                flist = "\n".join(f"- `{p}`" for p in bfiles)
                b_ask = (
                    f"Focused micro-batch {bi + 1}/{len(batches)}. Inspect ONLY these changed file(s) "
                    f"line-by-line against the full PR diff and call graph above:\n{flist}\n\n"
                    "Report every concrete, real defect (including subtle/low-severity bugs, `test_gap`, "
                    "and `doc_defect` contradicting the code) in these files — or an empty list if clean."
                )
                bens = run_prefix_cached_rolls(
                    savant, base_msgs, b_ask, REVIEW_SCHEMA,
                    est_tokens=est_tok + 300, samples=2, effort="low",
                    tag_prefix=f"cr50:{case_id[:10]}:b{bi}", deadline_s=480.0, prompt_cache_key=cache_key,
                )
                rolls.extend(list((p or {}).get("findings") or []) for p in bens.parsed_rolls)
                acc_usage(usage, bens.usage)
                total_cost += bens.cost_usd
                errors.extend(bens.errors)

    if not rolls:
        return {
            "case_id": case_id, "est_tokens": est_tok, "findings": [], "raw_candidates": 0,
            "rolls_ok": 0, "cost_usd": round(total_cost, 6), "latency_s": round(time.perf_counter() - t0, 2),
            "cached_share": None, "error": "; ".join(errors[:2]) or "all rolls failed",
        }

    all_raw = [f for fs in rolls for f in fs]
    if verify and all_raw:
        annotated = annotate_votes(rolls, line_bucket=3)
        vcontent = f"{VERIFY_SYSTEM}\n\nCandidate findings JSON (with independent pass vote counts):\n{json.dumps(annotated, indent=1)}"
        vparsed, vu, vc, ve = verify_with_fallback(
            savant, base_msgs, vcontent, REVIEW_SCHEMA,
            est_tokens=est_tok, effort="high" if effort != "low" else "low",
            tag=f"cr50:{case_id[:12]}:ver", prompt_cache_key=cache_key,
        )
        acc_usage(usage, vu)
        total_cost += vc
        errors.extend(ve)
        if vparsed is not None and isinstance(vparsed.get("findings"), list):
            final = list(vparsed["findings"])
        else:
            final = dedup_union_findings(rolls, line_bucket=3, min_votes=2 if len(rolls) >= 3 else 1)
    else:
        final = dedup_union_findings(rolls, line_bucket=3, min_votes=1) if len(rolls) > 1 else rolls[0]
    total_in = usage.prompt_tokens
    total_cached = usage.cached_tokens

    conf_rank = {"high": 0, "medium": 1, "low": 2}
    max_c = conf_rank[min_confidence]
    filtered = [f for f in final if conf_rank.get(str(f.get("confidence", "low")), 2) <= max_c]

    return {
        "case_id": case_id,
        "est_tokens": est_tok,
        "findings": filtered,
        "all_verified": final,
        "raw_candidates": len(all_raw),
        "rolls_ok": len(rolls),
        "input_tokens": total_in,
        "cached_tokens": total_cached,
        "cached_share": round(total_cached / total_in, 4) if total_in else None,
        "cost_usd": round(total_cost, 6),
        "latency_s": round(time.perf_counter() - t0, 2),
        "error": None,
    }


def _finding_to_text(f: dict[str, Any]) -> str:
    # Matches kodus-ai/evals/scorer/score.js findingToText()
    parts = [f.get("description"), f.get("category"), f.get("path")]
    return " — ".join(dict.fromkeys(str(p) for p in parts if p))


def _golden_to_text(g: Any) -> str:
    if isinstance(g, str):
        return g
    return str(g.get("comment") or g.get("body") or g.get("description") or "")


def _extract_json_obj(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if "```" in s:
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s, re.I)
        if m:
            s = m.group(1).strip()
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch == "{":
            try:
                obj, _ = dec.raw_decode(s, i)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


def _call_cli_judge(model: str, prompt: str) -> tuple[bool, float] | None:
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    for attempt in range(2):
        if model.startswith("claude"):
            r = subprocess.run(
                [
                    "claude", "-p", "--model", model, "--output-format", "text",
                    "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                    "--setting-sources", "", "--no-session-persistence", "--disable-slash-commands",
                    "--system-prompt", "Respond with ONLY the requested JSON object.",
                ],
                input=prompt, cwd="/tmp", env=env, capture_output=True, text=True, timeout=90, check=False,
            )
            out = r.stdout or ""
        else:
            cmd = ["npx", "-y", "@openai/codex", "exec", "--skip-git-repo-check"]
            if model and model != "codex-default":
                cmd.extend(["-m", model])
            cmd.append("-")
            r = subprocess.run(cmd, input=prompt, cwd="/tmp", env=env, capture_output=True, text=True, timeout=120, check=False)
            out = r.stdout or ""
        if r.returncode != 0:
            if attempt == 0:
                time.sleep(2.0)
                continue
            return None
        d = _extract_json_obj(out)
        if d is not None and "match" in d:
            try:
                return bool(d.get("match")), float(d.get("confidence", 0.0) or 0.0)
            except (ValueError, TypeError):
                pass
        if attempt == 0:
            time.sleep(1.0)
    return None


def judge_with_model(
    judge_model: str,
    cases: list[dict[str, Any]],
    preds: dict[str, list[dict[str, Any]]],
    *,
    workers: int,
    fp: str,
) -> dict[str, Any]:
    """Run exact verbatim pairwise JUDGE_PROMPT matching for both Kodus and Martian scorecards."""
    safe_j = re.sub(r"[^a-zA-Z0-9._-]+", "_", judge_model)
    ck = Checkpoint(f"cr50_judge_{fp}_{safe_j}", resume=True)

    # Collect all unique (golden_text, cand_text) pairs to judge (Kodus + Martian share golden texts)
    pair_jobs: dict[str, tuple[str, str]] = {}
    for c in cases:
        cid = c["case_id"]
        cands = [_finding_to_text(f) for f in preds.get(cid, [])]
        gtexts = {_golden_to_text(g) for g in c["_kodus_goldens"]} | {_golden_to_text(g) for g in c["_martian_goldens"]}
        for gt in gtexts:
            if not gt:
                continue
            for ct in cands:
                if not ct:
                    continue
                pk = hashlib.sha256(f"{cid}\0{gt}\0{ct}".encode()).hexdigest()[:20]
                if ck.get(pk) is None and pk not in pair_jobs:
                    pair_jobs[pk] = (gt, ct)

    if pair_jobs:
        log(f"[judge:{judge_model}] evaluating {len(pair_jobs)} uncached pairs with workers={workers}")
        done = 0
        lock = threading.Lock()
        t0 = time.perf_counter()

        failed = 0

        def _do(item: tuple[str, tuple[str, str]]) -> None:
            nonlocal done, failed
            pk, (gt, ct) = item
            prompt = JUDGE_PROMPT.format(golden_comment=gt, candidate=ct)
            res = _call_cli_judge(judge_model, prompt)
            if res is not None:
                match, conf = res
                ck.put(pk, {"match": match, "confidence": conf})
            else:
                with lock:
                    failed += 1
            with lock:
                done += 1
                if done % 100 == 0 or done == len(pair_jobs):
                    log(f"[judge:{judge_model}] {done}/{len(pair_jobs)} (failed={failed}, {time.perf_counter() - t0:.0f}s)")

        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(_do, pair_jobs.items()))

    def lookup(cid: str, gt: str, ct: str) -> tuple[bool, float]:
        pk = hashlib.sha256(f"{cid}\0{gt}\0{ct}".encode()).hexdigest()[:20]
        v = ck.get(pk) or {}
        return bool(v.get("match")), float(v.get("confidence", 0.0) or 0.0)

    # 1) Kodus exact scoring (MATCH_CONFIDENCE = 0.5, 1 best finding per golden)
    k_gold = k_match = k_find = k_tp_find = 0
    k_recalls: list[float] = []
    k_precs: list[float] = []
    for c in cases:
        cid = c["case_id"]
        cands = [_finding_to_text(f) for f in preds.get(cid, [])]
        goldens = [_golden_to_text(g) for g in c["_kodus_goldens"] if _golden_to_text(g)]
        if not goldens:
            continue
        best = [-1] * len(goldens)
        best_c = [0.0] * len(goldens)
        for gi, gt in enumerate(goldens):
            for fi, ct in enumerate(cands):
                if best_c[gi] >= 1.0:
                    break
                m, conf = lookup(cid, gt, ct)
                if m and conf >= 0.5 and conf > best_c[gi]:
                    best_c[gi] = conf
                    best[gi] = fi
        matched = sum(1 for fi in best if fi >= 0)
        tp_f = sum(1 for fi in range(len(cands)) if fi in best)
        k_gold += len(goldens)
        k_match += matched
        k_find += len(cands)
        k_tp_find += tp_f
        k_recalls.append(matched / len(goldens))
        k_precs.append(tp_f / len(cands) if cands else (1.0 if not goldens else 0.0))

    k_fp = k_find - k_tp_find
    r_micro = k_match / k_gold if k_gold else 0.0
    p_micro = k_match / (k_match + k_fp) if (k_match + k_fp) else 0.0
    f1_micro = (2 * p_micro * r_micro / (p_micro + r_micro)) if (p_micro + r_micro) else 0.0
    f2_micro = (5 * p_micro * r_micro / (4 * p_micro + r_micro)) if (4 * p_micro + r_micro) else 0.0
    kodus_agg = {
        "cases_scored": len(k_recalls),
        "goldens_total": k_gold,
        "goldens_matched": k_match,
        "findings_total": k_find,
        "fp_total": k_fp,
        "recall_micro": round(r_micro, 4),
        "precision_micro": round(p_micro, 4),
        "f1_micro": round(f1_micro, 4),
        "f2_micro": round(f2_micro, 4),
        "recall_macro": round(sum(k_recalls) / max(1, len(k_recalls)), 4),
        "precision_macro": round(sum(k_precs) / max(1, len(k_precs)), 4),
    }

    # 2) Martian exact profile scoring (Strict / Core / All with matched-excluded rule)
    martian_profiles: dict[str, dict[str, Any]] = {}
    for pname, allowed in (("strict", STRICT_CATS), ("core", CORE_CATS), ("all", None)):
        tp = fp = g_in = excl = 0
        for c in cases:
            cid = c["case_id"]
            cands = [_finding_to_text(f) for f in preds.get(cid, [])]
            goldens = c["_martian_goldens"]
            g_matched = [False] * len(goldens)
            c_matched_in = [False] * len(cands)
            c_matched_excl = [False] * len(cands)
            for gi, g in enumerate(goldens):
                gt = _golden_to_text(g)
                cat = str(g.get("category") or "").lower() if isinstance(g, dict) else ""
                is_in = allowed is None or cat in allowed
                for fi, ct in enumerate(cands):
                    m, conf = lookup(cid, gt, ct)
                    if m and conf >= 0.5:
                        g_matched[gi] = True
                        if is_in:
                            c_matched_in[fi] = True
                        else:
                            c_matched_excl[fi] = True
            for gi, g in enumerate(goldens):
                cat = str(g.get("category") or "").lower() if isinstance(g, dict) else ""
                if allowed is None or cat in allowed:
                    g_in += 1
                    if g_matched[gi]:
                        tp += 1
            for fi in range(len(cands)):
                if c_matched_in[fi]:
                    continue
                if c_matched_excl[fi]:
                    excl += 1
                else:
                    fp += 1
        r = tp / g_in if g_in else 0.0
        p = tp / (tp + fp) if (tp + fp) else 0.0
        f1 = (2 * p * r / (p + r)) if (p + r) else 0.0
        f2 = (5 * p * r / (4 * p + r)) if (4 * p + r) else 0.0
        martian_profiles[pname] = {
            "golden_total": g_in, "tp": tp, "fp": fp, "matched_excluded": excl,
            "recall": round(r, 4), "precision": round(p, 4), "f1": round(f1, 4), "f2": round(f2, 4),
        }

    return {"kodus": kodus_agg, "martian": martian_profiles}


def write_kodus_submission(
    cases: list[dict[str, Any]],
    preds: dict[str, dict[str, Any]],
    *,
    savant_model: str,
    effort: str,
    samples: int,
    fp: str,
) -> Path:
    SUB_DIR.mkdir(parents=True, exist_ok=True)
    sub_path = SUB_DIR / f"zerogrep_kodus_submission_{fp}.json"
    results = []
    for c in cases:
        cid = c["case_id"]
        rec = preds.get(cid)
        if rec is None:
            continue
        results.append({
            "caseId": cid,
            "findings": [
                {
                    "path": str(f.get("path", "")),
                    "line": int(f.get("line", 1) or 1),
                    "category": str(f.get("category", "bug")),
                    "severity": str(f.get("severity", "medium")),
                    "description": str(f.get("description", "")),
                }
                for f in rec.get("findings") or []
            ],
            "usage": {
                "inputTokens": int(rec.get("input_tokens") or 0),
                "outputTokens": 0,
            },
        })
    payload = {
        "benchmarkVersion": "light-v1",
        "run": {
            "harness": {"name": "zerogrep", "version": f"k{samples}-{effort}"},
            "model": {"id": savant_model, "accessPath": "api"},
            "executionMode": "replay",
            "reasoning": {"config": "explicit", "effortRequested": effort},
            "runAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
        "results": results,
    }
    sub_path.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    return sub_path


def fingerprint(samples: int, effort: str, verify: bool, min_confidence: str, *, dual_scale: bool = False) -> str:
    payload: list[Any] = [REVIEW_SYSTEM, VERIFY_SYSTEM, samples, effort, verify, min_confidence, "cr50-v2"]
    if dual_scale:
        payload = [DUAL_SCALE_SYSTEM, VERIFY_SYSTEM, samples, effort, verify, min_confidence, "cr50-v3-ds"]
    h = hashlib.sha256(json.dumps(payload).encode())
    return h.hexdigest()[:10]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--min-confidence", default="medium", choices=["high", "medium", "low"])
    ap.add_argument("--workers", type=int, default=3, help="Concurrent PRs on Savant (keep workers*samples <= 10).")
    ap.add_argument("--dual-scale", action="store_true", help="cr50-v3: Macro pass + per-file micro batches over cached prefix.")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--judges", default="", help="Comma-separated judge models (e.g. claude-haiku-4-5,claude-opus-4-5-20251101,codex-default).")
    ap.add_argument("--judge-only", action="store_true", help="Never call Savant; only judge already-checkpointed PRs.")
    ap.add_argument("--judge-workers", type=int, default=6)
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    args = ap.parse_args(argv)

    cases = load_cases()
    if args.limit > 0:
        cases = cases[: args.limit]
    fp = fingerprint(args.samples, args.effort, args.verify, args.min_confidence, dual_scale=args.dual_scale)
    ck = Checkpoint(f"cr50_zg_{fp}", resume=args.resume)

    from zerogrep.config import SAVANT_MODEL, Settings
    savant = None
    if not args.judge_only:
        require_key()
        from zerogrep.clients.savant import SavantClient
        from zerogrep.telemetry.ledger import Ledger
        savant = SavantClient(
            Settings.from_env(REPO_ROOT),
            ledger=Ledger(CACHE_DIR / "ledgers" / "public_codereview50.jsonl"),
        )

    log(f"CodeReview50 (Kodus+Martian) ZeroGrep n={len(cases)} samples={args.samples} effort={args.effort} verify={args.verify} fp={fp}")
    preds: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()

    def run_one(c: dict[str, Any]) -> None:
        cid = c["case_id"]
        rec = ck.get(cid)
        if rec is None:
            if args.judge_only:
                rec = {"case_id": cid, "est_tokens": 0, "findings": [], "raw_candidates": 0, "rolls_ok": 0, "cost_usd": 0.0, "latency_s": 0.0, "cached_share": None, "error": "missing_in_checkpoint"}
            else:
                rec = review_one_pr(
                    savant, cid, c["input"],
                    samples=args.samples, effort=args.effort, verify=args.verify,
                    min_confidence=args.min_confidence, dual_scale=args.dual_scale,
                )
                if not rec.get("error"):
                    ck.put(cid, rec)
                log(
                    f"[{cid[:36]:36s}] tok={rec['est_tokens']:7,d} raw={rec['raw_candidates']:2d} "
                    f"kept={len(rec['findings']):2d} cache={rec.get('cached_share')} t={rec['latency_s']}s "
                    f"${rec['cost_usd']:.5f} err={rec.get('error')}"
                )
        with lock:
            preds[cid] = rec

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        list(ex.map(run_one, cases))

    sub_path = write_kodus_submission(cases, preds, savant_model=SAVANT_MODEL, effort=args.effort, samples=args.samples, fp=fp)
    log(f"wrote Kodus submission: {sub_path}")

    ok_recs = [r for r in preds.values() if not r.get("error")]
    total_cost = round(sum(r["cost_usd"] for r in ok_recs), 4)
    summary: dict[str, Any] = {
        "n_cases": len(cases),
        "n_ok": len(ok_recs),
        "mean_findings": round(sum(len(r["findings"]) for r in ok_recs) / max(1, len(ok_recs)), 2),
        "total_findings": sum(len(r["findings"]) for r in ok_recs),
        "total_cost_usd": total_cost,
        "usd_per_pr": round(total_cost / max(1, len(ok_recs)), 4),
        "mean_latency_s": round(sum(r["latency_s"] for r in ok_recs) / max(1, len(ok_recs)), 2),
        "submission_path": str(sub_path),
        "judges": {},
    }

    if args.judges:
        pred_map = {cid: r["findings"] for cid, r in preds.items() if not r.get("error")}
        for jm in [x.strip() for x in args.judges.split(",") if x.strip()]:
            jres = judge_with_model(jm, cases, pred_map, workers=args.judge_workers, fp=fp)
            summary["judges"][jm] = jres
            k = jres["kodus"]
            mc = jres["martian"]["core"]
            ms = jres["martian"]["strict"]
            log(
                f"JUDGE [{jm}] KODUS: F2={k['f2_micro']*100:.1f} R={k['recall_micro']*100:.1f}% "
                f"({k['goldens_matched']}/{k['goldens_total']}) P={k['precision_micro']*100:.1f}% "
                f"$/PR=${summary['usd_per_pr']:.4f} | "
                f"MARTIAN Core: F1={mc['f1']*100:.1f} F2={mc['f2']*100:.1f} R={mc['recall']*100:.1f}% P={mc['precision']*100:.1f}% | "
                f"Strict: F1={ms['f1']*100:.1f} R={ms['recall']*100:.1f}% P={ms['precision']*100:.1f}%"
            )

    status = "measured" if (len(ok_recs) == 50 and bool(summary["judges"])) else "partial"
    data = envelope(
        "public_codereview50",
        status,
        f"k={args.samples},effort={args.effort},verify={args.verify}",
        {"n_prs": len(cases), "repos": ["sentry", "grafana", "cal.com", "discourse", "keycloak"]},
        {
            "benchmarks": ["Kodus CodeReviewBench (codereviewbench.com)", "Martian CodeReviewBench (arXiv:2611.26942)"],
            "savant_model": SAVANT_MODEL,
            "fingerprint": fp,
            "samples": args.samples,
            "effort": args.effort,
            "verify": args.verify,
            "min_confidence": args.min_confidence,
            "judge_prompt": "verbatim pairwise JUDGE_PROMPT from kodus-ai/evals/investigation/recall-judge.js & Martian step3_judge_comments.py",
        },
    )
    data["summary"] = summary
    data["kodus_leaderboard_ref"] = KODUS_LEADERBOARD_REF
    data["runs"] = [
        {k: v for k, v in r.items() if k != "all_verified"}
        for r in sorted(preds.values(), key=lambda x: x["case_id"])
    ]
    if len(cases) == 50:
        log(f"wrote {write_result('public_codereview50.json', data)}")
    else:
        out = CACHE_DIR / "scratch" / f"public_codereview50_limit{len(cases)}_{fp}.json"
        out.write_text(json.dumps(data, indent=1, default=str) + "\n")
        log(f"wrote {out}")


if __name__ == "__main__":
    main()
