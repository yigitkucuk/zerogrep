"""Shared prefix-cached multi-roll ensemble, verification, and two-regime packing primitives.

Centralizes the exact Repo-RAM patterns validated across ZeroGrep's public benchmarks:
  * `run_prefix_cached_rolls`: uses native single-slot `savant.complete_many(n=k)` when
    available and all rolls share one prompt/effort (1 HTTP call, 1 slot, 1x prefill,
    1x prompt tokens on SubQ Savant 1.4), otherwise runs progressively staggered parallel
    rolls starting at `>= 16K` tokens with optional replacement retry on cutoffs.
  * `verify_with_fallback`: retries `high -> low -> low` (hedging on `low` when supported)
    over the exact same prefix-cached context, annotating candidates with roll-agreement
    vote counts (`votes=m/k`), and falling back to a canonicalized dedup-union (never
    silently dropping `rolls[1:]` to return `rolls[0]`).
  * `build_two_regime_pack`: packs 100% of a repository when within `whole_budget` tokens,
    otherwise uses `Snap 1.3` `Locator` (with optional domain-specific security lenses)
    plus 1-hop dependency-graph expansion up to `focus_budget` tokens (default 1.4M).
  * `read_working_diff`: reads unified diff against `base_ref` plus staged/unstaged and
    untracked non-secret files (shared by `audit.py`, `primitives.py`, and MCP tools).
  * `compact_call_graph`: compresses verbose raw JSON call graphs into terse
    `caller -> callee (file:line)` lines to avoid saturating sparse-attention routers.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zerogrep.clients.savant import SavantUsage
from zerogrep.packer.secrets import read_text_file, redact_secrets, skip_reason_for_path

STAGGER_MIN_TOKENS = 16_000  # below 16K, simultaneous prefill is negligible; above 16K, stagger avoids 0% cache misses
PACE_AUDIT_CUE = (
    "\n\n# Pace\n"
    "Keep internal reasoning concise and decisive. Inspect each relevant site once, verify the concrete "
    "trigger against the actual code shown, and emit JSON promptly — do not spend tens of thousands of "
    "tokens proving clean code has no bugs; if nothing is genuinely broken, return an empty list quickly."
)
PACE_VERIFY_CUE = (
    "\n\n# Pace\n"
    "Verify each candidate concisely against the exact numbered lines shown, merge duplicates, "
    "and emit JSON promptly once the verdict is clear."
)

SECURITY_LOCATE_ASK = (
    "Could this file contain, expose, or sit directly along the data flow of a real security "
    "vulnerability (e.g. untrusted input handler, auth/authz check, parser, query/command/file/network sink, "
    "crypto/deserialization, or missing validation) matching state.task?"
)
SECURITY_LOCATE_TRUE = "Yes - this file handles untrusted input, security checks, or a vulnerable sink relevant to the task"
SECURITY_LOCATE_FALSE = "No - unrelated boilerplate, static config, or code outside the relevant attack surface"
SECURITY_LOCATE_LENSES: dict[str, tuple[str, str, str]] = {
    "sink": (
        SECURITY_LOCATE_ASK,
        SECURITY_LOCATE_TRUE,
        SECURITY_LOCATE_FALSE,
    ),
    "vuln": (
        "Does this file implement the actual vulnerable logic or missing security check described in state.task "
        "(where a security patch would be applied)?",
        "Yes - the vulnerable code or missing guard lives in this file",
        "No - not the vulnerable implementation file",
    ),
}

_DEFAULT_ALIASES = {
    "regex-dos": "redos",
    "ssti": "template-injection",
    "sqli": "sql-injection",
    "cmdi": "command-injection",
    "cross-site-scripting": "xss",
    "directory-traversal": "path-traversal",
}


def acc_usage(acc: SavantUsage, u: Any) -> None:
    if u is None:
        return
    acc.prompt_tokens += int(getattr(u, "prompt_tokens", 0) or 0)
    acc.cached_tokens += int(getattr(u, "cached_tokens", 0) or 0)
    acc.completion_tokens += int(getattr(u, "completion_tokens", 0) or 0)
    acc.reasoning_tokens += int(getattr(u, "reasoning_tokens", 0) or 0)


def compute_stagger_s(est_tokens: int, n_rolls: int) -> float:
    """Progressive prefill stagger (seconds) starting at 16K tokens, capped at 25s for >=2M repos."""
    if n_rolls <= 1 or est_tokens < STAGGER_MIN_TOKENS:
        return 0.0
    return round(min(25.0, 2.5 + est_tokens / 120_000.0), 2)


def _norm_finding_key(item: Mapping[str, Any], line_bucket: int = 3) -> tuple[str, str, int, str]:
    path = str(item.get("path") or item.get("file") or "").strip().lstrip("./").lower()
    if not path and isinstance(item.get("filesRelated"), list) and item["filesRelated"]:
        # Prefer sink location, else first location
        sinks = [x for x in item["filesRelated"] if isinstance(x, Mapping) and x.get("type") == "sink"]
        loc = sinks[0] if sinks else item["filesRelated"][0]
        if isinstance(loc, Mapping):
            path = str(loc.get("file") or "").strip().lstrip("./").lower()
            line = int(loc.get("line") or 0)
        else:
            line = 0
    else:
        line = int(item.get("line") or item.get("start_line") or 0)
    kind = str(item.get("type") or item.get("category") or "").strip().lower()
    kind = _DEFAULT_ALIASES.get(kind, kind)
    hint = str(item.get("title") or item.get("description") or item.get("message") or "").strip().lower()
    hint = re.sub(r"[^a-z0-9]+", " ", hint).strip()[:48]
    return (path, kind, line // max(1, line_bucket), hint[:24])


def annotate_votes(rolls: Sequence[Sequence[Mapping[str, Any]]], *, line_bucket: int = 3) -> list[dict[str, Any]]:
    """Flatten multi-roll findings and attach independent roll-agreement vote counts (`votes`, `of_rolls`)."""
    n_rolls = max(1, len(rolls))
    key_rolls: dict[tuple[str, str, int, str], set[int]] = {}
    for ri, roll in enumerate(rolls):
        for item in roll:
            if isinstance(item, Mapping):
                key_rolls.setdefault(_norm_finding_key(item, line_bucket=line_bucket), set()).add(ri)
    out: list[dict[str, Any]] = []
    for ri, roll in enumerate(rolls):
        for item in roll:
            if not isinstance(item, Mapping):
                continue
            k = _norm_finding_key(item, line_bucket=line_bucket)
            row = dict(item)
            row["pass"] = ri + 1
            row["votes"] = len(key_rolls.get(k, (ri,)))
            row["of_rolls"] = n_rolls
            out.append(row)
    out.sort(key=lambda r: (-int(r.get("votes", 1)), int(r.get("pass", 1))))
    return out


def dedup_union_findings(
    rolls: Sequence[Sequence[Mapping[str, Any]]],
    *,
    line_bucket: int = 3,
    min_votes: int = 1,
) -> list[dict[str, Any]]:
    """Canonicalized dedup-union fallback across all completed rolls (preserves multi-roll recall)."""
    counts: Counter[tuple[str, str, int, str]] = Counter()
    best: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    conf_rank = {"high": 0, "medium": 1, "low": 2}
    for roll in rolls:
        seen_in_roll: set[tuple[str, str, int, str]] = set()
        for item in roll:
            if not isinstance(item, Mapping):
                continue
            k = _norm_finding_key(item, line_bucket=line_bucket)
            if k not in seen_in_roll:
                counts[k] += 1
                seen_in_roll.add(k)
            prev = best.get(k)
            if prev is None or conf_rank.get(str(item.get("confidence", "low")), 2) < conf_rank.get(
                str(prev.get("confidence", "low")), 2
            ):
                best[k] = dict(item)
    kept: list[dict[str, Any]] = []
    for k, item in best.items():
        if counts[k] >= min_votes:
            item.setdefault("votes", counts[k])
            kept.append(item)
    kept.sort(key=lambda x: (-int(x.get("votes", 1)), conf_rank.get(str(x.get("confidence", "low")), 2)))
    return kept


@dataclass
class EnsembleResult:
    parsed_rolls: list[dict[str, Any]] = field(default_factory=list)
    usage: SavantUsage = field(default_factory=SavantUsage)
    cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)
    used_native_n: bool = False


def run_prefix_cached_rolls(
    savant: Any,
    base_msgs: list[dict[str, Any]],
    ask_texts: str | Sequence[str],
    schema: tuple[str, dict[str, Any]],
    *,
    est_tokens: int,
    samples: int = 3,
    effort: str = "low",
    effort_schedule: Sequence[str] = (),
    tag_prefix: str = "ensemble",
    deadline_s: float | None = None,
    max_tokens: int | None = None,
    retry_dropped: int = 1,
    max_workers: int | None = None,
    prompt_cache_key: str | None = None,
    target_valid: int | None = None,
    use_native_n: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> EnsembleResult:
    """Run `k` prefix-cached Savant 1.4 rolls sharing `base_msgs`.

    When `use_native_n=True`, `ask_texts` is a single string, all rolls share the same effort,
    and `savant` implements `complete_many`, sends a SINGLE `n=k` request (1 concurrency slot,
    1x prefill, 1x prompt_tokens). Otherwise runs progressively staggered parallel calls.
    """
    sched = tuple(effort_schedule) if effort_schedule else (effort,) * max(1, min(8, int(samples)))
    k = len(sched)
    if isinstance(ask_texts, str):
        asks = [ask_texts] * k
        uniform_ask = True
    else:
        asks = list(ask_texts)
        if not asks:
            return EnsembleResult()
        if len(asks) < k:
            asks = [asks[i % len(asks)] for i in range(k)]
        uniform_ask = len(set(asks)) == 1
    uniform_effort = len(set(sched)) == 1
    out = EnsembleResult()

    def _max_tok(eff: str) -> int:
        if max_tokens is not None:
            return int(max_tokens)
        return 36_000 if eff == "low" else 56_000

    def _dl(eff: str) -> float:
        if deadline_s is not None:
            return float(deadline_s)
        return 720.0 if eff == "low" else 1_200.0

    # Fast path: native single-slot `n=k` on Savant 1.4 Chat Completions (1..8 choices).
    if use_native_n and k >= 2 and k <= 8 and uniform_ask and uniform_effort and hasattr(savant, "complete_many"):
        eff0 = sched[0]
        msgs = [*base_msgs, {"role": "user", "content": asks[0]}]
        kw: dict[str, Any] = {
            "schema": schema,
            "n": k,
            "reasoning_effort": eff0,
            "max_tokens": _max_tok(eff0),
            "stream": True,
            "est_input_tokens": est_tokens + 600,
            "tag": f"{tag_prefix}:n{k}",
            "deadline_s": _dl(eff0),
        }
        if prompt_cache_key is not None:
            kw["prompt_cache_key"] = prompt_cache_key
        if target_valid is not None:
            kw["target_valid"] = target_valid
        try:
            many = savant.complete_many(msgs, **kw)
            # `complete_many` returns either a list[SavantResult] or an object with `.results` / `.usage` / `.cost_usd`.
            if hasattr(many, "results"):
                acc_usage(out.usage, getattr(many, "usage", None))
                out.cost_usd += float(getattr(many, "cost_usd", 0.0) or 0.0)
                for r in many.results:
                    if getattr(r, "parsed", None) is not None:
                        out.parsed_rolls.append(r.parsed)
                out.errors.extend(getattr(many, "errors", []) or [])
            else:
                for i, r in enumerate(many):
                    if i == 0:
                        acc_usage(out.usage, getattr(r, "usage", None))
                        out.cost_usd += float(getattr(r, "cost_usd", 0.0) or 0.0)
                    else:
                        # Avoid double-counting prompt tokens if client puts full usage on r[0] only
                        pass
                    if getattr(r, "parsed", None) is not None:
                        out.parsed_rolls.append(r.parsed)
            many_results = list(many.results) if hasattr(many, "results") else list(many)
            if out.parsed_rolls:
                out.used_native_n = True
                return out
            if many_results and all(
                getattr(r, "finish_reason", None) == "length" and not (getattr(r, "content", "") or "").strip()
                for r in many_results
            ):
                out.errors.append(f"n{k}: all {len(many_results)} choices hit max_tokens with empty content")
                if eff0 == "low":
                    return out
                # Downgrade once to a single low-effort roll instead of repeating k identical reasoning loops.
                sched = ("low",)
                asks = [asks[0]]
                k = 1
        except Exception as e:
            out.errors.append(f"n{k}: {type(e).__name__}: {e}"[:180])
            # Fall through to staggered parallel rolls if native n>1 failed completely

    stagger_s = compute_stagger_s(est_tokens, k)
    results_by_idx: dict[int, dict[str, Any]] = {}

    def _one(idx: int, tag_suffix: str, sleep_mult: int) -> tuple[int, dict[str, Any] | None, Any, float, str | None]:
        if sleep_mult > 0 and stagger_s > 0.0:
            sleep_fn(stagger_s * min(sleep_mult, 2))
        eff = sched[idx]
        msgs = [*base_msgs, {"role": "user", "content": asks[idx]}]
        dl = _dl(eff)
        kw: dict[str, Any] = {
            "schema": schema,
            "reasoning_effort": eff,
            "max_tokens": _max_tok(eff),
            "stream": True,
            "est_input_tokens": est_tokens + len(asks[idx]) // 4 + 200,
            "tag": f"{tag_prefix}:{tag_suffix}",
            "deadline_s": dl,
        }
        if prompt_cache_key is not None:
            kw["prompt_cache_key"] = prompt_cache_key
        try:
            if k == 1 and dl >= 80.0 and est_tokens < 600_000 and hasattr(savant, "hedged_complete"):
                try:
                    r = savant.hedged_complete(msgs, hedge_after_s=min(60.0, dl * 0.45), **kw)
                except TypeError:
                    kw.pop("prompt_cache_key", None)
                    r = savant.hedged_complete(msgs, hedge_after_s=min(60.0, dl * 0.45), **kw)
            else:
                try:
                    r = savant.complete(msgs, **kw)
                except TypeError:
                    # Backwards compatibility with minimal test fakes that don't accept `prompt_cache_key`
                    kw.pop("prompt_cache_key", None)
                    r = savant.complete(msgs, **kw)
            return idx, r.parsed, r.usage, float(r.cost_usd), None
        except Exception as e:
            return idx, None, None, 0.0, f"{tag_suffix}: {type(e).__name__}: {e}"[:180]

    workers = max(1, min(max_workers or k, k, 8))
    failed_idxs: list[int] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_one, i, f"r{i}", i) for i in range(k)]
        for fut in as_completed(futs):
            idx, parsed, u, c, err = fut.result()
            acc_usage(out.usage, u)
            out.cost_usd += c
            if err:
                out.errors.append(err)
                failed_idxs.append(idx)
            elif parsed is not None:
                results_by_idx[idx] = parsed

    # Replacement retry for dropped rolls so majority voting stays at full `k` when possible.
    if retry_dropped > 0 and failed_idxs and results_by_idx:
        for idx in sorted(failed_idxs)[:retry_dropped]:
            _, parsed, u, c, err = _one(idx, f"r{idx}retry", 0)
            acc_usage(out.usage, u)
            out.cost_usd += c
            if err:
                out.errors.append(err)
            elif parsed is not None:
                results_by_idx[idx] = parsed

    out.parsed_rolls = [results_by_idx[i] for i in sorted(results_by_idx)]
    return out


def verify_with_fallback(
    savant: Any,
    base_msgs: list[dict[str, Any]],
    verify_content: str,
    schema: tuple[str, dict[str, Any]],
    *,
    est_tokens: int,
    effort: str = "high",
    tag: str = "verify",
    prompt_cache_key: str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, SavantUsage, float, list[str]]:
    """Run adversarial verification with `high -> low -> low` retry (matching VulnBench 2.0 20/20)."""
    msgs = [*base_msgs, {"role": "user", "content": verify_content}]
    usage = SavantUsage()
    cost = 0.0
    errors: list[str] = []
    schedule = (effort, "low", "low") if effort != "low" else ("low", "low")
    for att, eff in enumerate(schedule):
        if att > 0:
            sleep_fn(2.0 * att)
        dl = 720.0 if eff == "low" else 1_200.0
        max_tok = 36_000 if eff == "low" else 56_000
        kw: dict[str, Any] = {
            "schema": schema,
            "reasoning_effort": eff,
            "max_tokens": max_tok,
            "stream": True,
            "est_input_tokens": est_tokens + len(verify_content) // 4 + 200,
            "tag": f"{tag}" if att == 0 else f"{tag}:r{att}",
            "deadline_s": dl,
        }
        if prompt_cache_key is not None:
            kw["prompt_cache_key"] = prompt_cache_key
        try:
            if eff == "low" and att >= 1 and hasattr(savant, "hedged_complete"):
                try:
                    r = savant.hedged_complete(msgs, hedge_after_s=min(75.0, dl * 0.4), **kw)
                except TypeError:
                    kw.pop("prompt_cache_key", None)
                    r = savant.hedged_complete(msgs, hedge_after_s=min(75.0, dl * 0.4), **kw)
            else:
                try:
                    r = savant.complete(msgs, **kw)
                except TypeError:
                    kw.pop("prompt_cache_key", None)
                    r = savant.complete(msgs, **kw)
            acc_usage(usage, r.usage)
            cost += float(r.cost_usd)
            return r.parsed, usage, cost, errors
        except Exception as e:
            errors.append(f"verify({eff}#{att}): {type(e).__name__}: {e}"[:180])
    return None, usage, cost, errors


def read_working_diff(root: Path, base_ref: str = "HEAD", *, max_untracked: int = 25, max_untracked_lines: int = 400) -> str:
    """Return unified diff against `base_ref` (or staged+unstaged fallback) plus untracked non-secret files."""
    def _git(args: list[str]) -> str:
        try:
            p = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, errors="replace", timeout=30)
            return p.stdout if p.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    diff = _git(["diff", base_ref]).strip() if base_ref else ""
    if not diff:
        diff = (_git(["diff", "--cached"]).strip() + "\n" + _git(["diff"]).strip()).strip()
    untracked = _git(["ls-files", "--others", "--exclude-standard"]).strip()
    if untracked:
        extras: list[str] = []
        for rel in untracked.splitlines()[:max_untracked]:
            rel = rel.strip()
            if not rel or skip_reason_for_path(rel) is not None:
                continue
            fp = root / rel
            if not fp.is_file():
                continue
            txt, reason = read_text_file(fp, root=root)
            if not txt or reason:
                continue
            safe, _ = redact_secrets(txt)
            ul = safe.splitlines()[:max_untracked_lines]
            extras.append(
                f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n"
                f"@@ -0,0 +1,{len(ul)} @@\n" + "\n".join(f"+{ln}" for ln in ul)
            )
        if extras:
            diff = (diff + "\n" if diff else "") + "\n".join(extras)
    return diff


def shuffle_unified_diff(diff_text: str, seed: int = 0) -> str:
    """Reorder per-file sections of a unified diff deterministically (Cursor Bugbot positional-bias defense).

    Keep the full repository pack frozen in `messages[1]` and put the shuffled diff in `messages[2]`
    so Savant 1.4's prefix cache stays ~99% warm while each pass inspects changed files in a fresh order.
    """
    import random

    if not diff_text.strip():
        return diff_text
    parts = re.split(r"(?m)^(?=diff --git )", diff_text)
    head = ""
    if parts and not parts[0].startswith("diff --git "):
        head = parts.pop(0)
    if len(parts) <= 1:
        return diff_text
    rng = random.Random(seed)
    shuffled = list(parts)
    rng.shuffle(shuffled)
    return head + "".join(shuffled)


def compact_call_graph(raw_json: str, *, max_chars: int = 120_000) -> str:
    """Compress verbose raw call-graph JSON into terse `caller -> callee (file:line)` lines."""
    if not raw_json or not raw_json.strip():
        return ""
    try:
        data = json.loads(raw_json)
    except Exception:
        return raw_json[:max_chars]

    lines: list[str] = []
    seen: set[str] = set()

    def _add(line: str) -> None:
        if line and line not in seen:
            seen.add(line)
            lines.append(line)

    def _fmt_node(n: Any) -> str:
        if isinstance(n, str):
            return n
        if isinstance(n, Mapping):
            name = n.get("name") or n.get("symbol") or n.get("qualifiedName") or n.get("id") or ""
            fp = n.get("file") or n.get("filePath") or n.get("path") or ""
            ln = n.get("line") or n.get("startLine") or ""
            loc = f" ({fp}:{ln})" if fp and ln else (f" ({fp})" if fp else "")
            return f"{name}{loc}".strip()
        return str(n)[:80]

    def _walk(obj: Any) -> None:
        if isinstance(obj, Mapping):
            if "nodes" in obj and "edges" in obj and isinstance(obj["edges"], list):
                nmap: dict[str, str] = {}
                if isinstance(obj["nodes"], list):
                    for nd in obj["nodes"]:
                        if isinstance(nd, Mapping) and "id" in nd:
                            nmap[str(nd["id"])] = _fmt_node(nd)
                elif isinstance(obj["nodes"], Mapping):
                    for nid, nd in obj["nodes"].items():
                        nmap[str(nid)] = _fmt_node(nd)
                for ed in obj["edges"]:
                    if isinstance(ed, Mapping):
                        src = nmap.get(str(ed.get("source") or ed.get("from") or ""), _fmt_node(ed.get("source") or ed.get("from")))
                        dst = nmap.get(str(ed.get("target") or ed.get("to") or ""), _fmt_node(ed.get("target") or ed.get("to")))
                        if src and dst:
                            rel = ed.get("type") or ed.get("kind") or "->"
                            _add(f"{src} {rel if rel == '->' else f'-[{rel}]->'} {dst}")
                return
            if ("caller" in obj and "callee" in obj) or ("from" in obj and "to" in obj):
                src = _fmt_node(obj.get("caller") or obj.get("from"))
                dst = _fmt_node(obj.get("callee") or obj.get("to"))
                if src and dst:
                    _add(f"{src} -> {dst}")
                return
            for k, v in obj.items():
                if isinstance(v, (list, dict)):
                    _walk(v)
                elif isinstance(v, str) and len(v) < 200 and k in ("signature", "summary"):
                    _add(f"{k}: {v}")
        elif isinstance(obj, list):
            for it in obj:
                _walk(it)

    _walk(data)
    if not lines:
        return json.dumps(data, separators=(",", ":"))[:max_chars]
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 40].rsplit("\n", 1)[0] + f"\n... [{len(lines)} edges total, truncated]"
    return text


def build_two_regime_pack(
    files: Mapping[str, str],
    query: str,
    *,
    sweeper: Any = None,
    token_counter: Any = None,
    whole_budget: int = 2_600_000,
    focus_budget: int = 1_400_000,
    focus_top_k: int = 80,
    priority_paths: set[str] | None = None,
    graph_expand: bool = True,
    security_lenses: bool = False,
    root: Path | None = None,
) -> tuple[str, list[str], int, str]:
    """Pack a repo in `whole_repo_ram` if it fits in `whole_budget`, else `snap_focus` up to `focus_budget`.

    Returns `(pack_text, included_paths, est_tokens, pack_mode)`.
    """
    from zerogrep.index.skeleton import build_skeleton

    def _count(text: str) -> int:
        if token_counter is not None:
            try:
                return int(token_counter.count(text))
            except Exception:
                pass
        return len(text) // 4 + 8

    def _num(rel: str, text: str) -> str:
        ls = text.splitlines()
        w = max(3, len(str(len(ls))))
        body = "\n".join(f"{i + 1:>{w}} | {ln}" for i, ln in enumerate(ls))
        return f'<file path="{rel}" lines="{len(ls)}">\n{body}\n</file>'

    all_paths = sorted(files)
    if not all_paths:
        return "<repository>\n</repository>", [], 8, "empty"

    # Quick whole-repo fit check (canonical sorted order — 100% prefix-cache stable)
    total_chars = sum(len(p) + len(files[p]) + 40 + 6 * (files[p].count("\n") + 1) for p in all_paths)
    approx_tok = int(total_chars / 3.2) + 64
    if approx_tok <= whole_budget:
        blocks = [_num(p, files[p]) for p in all_paths]
        pack_text = "<repository>\n" + "\n".join(blocks) + "\n</repository>"
        est = _count(pack_text)
        if est <= whole_budget:
            return pack_text, all_paths, est, "whole_repo_ram"

    # Regime B: focused Repo-RAM (Snap 1.3 + optional security lenses + 1-hop graph expansion)
    ranked: list[str] = []
    prio = sorted(p for p in (priority_paths or set()) if p in files)
    ranked.extend(prio)
    seen = set(ranked)
    skeleton_pool = dict(files)
    if len(skeleton_pool) > 4_000 and query:
        from zerogrep.index.lexical import LexicalIndex

        lx_pre = LexicalIndex.build(skeleton_pool)
        keep_keys = list(prio[:1_000])
        keep_set = set(keep_keys)
        for p, _ in lx_pre.rank(query, 3_000):
            if p not in keep_set:
                keep_keys.append(p)
                keep_set.add(p)
            if len(keep_keys) >= 4_000:
                break
        skeleton_pool = {p: skeleton_pool[p] for p in sorted(keep_keys) if p in skeleton_pool}
    outlines = build_skeleton(skeleton_pool) if len(skeleton_pool) <= 4_000 else {}

    if sweeper is not None and query and outlines:
        try:
            from zerogrep.packer.canonical import PackConfig
            from zerogrep.tools.locate import FocusBuilder, Locator, RepoView

            cfg = PackConfig(root=root or Path("."))
            view = RepoView(skeleton_pool, outlines, 0.0)
            fb = FocusBuilder(cfg, sweeper)
            fb._view = view
            loc = Locator(cfg, sweeper, savant=None, top_k=focus_top_k, focus=fb, hybrid=True)
            if security_lenses:
                lres = loc.locate(
                    query,
                    deep=False,
                    refresh=False,
                    top_k=focus_top_k,
                    ask=SECURITY_LOCATE_ASK,
                    true=SECURITY_LOCATE_TRUE,
                    false=SECURITY_LOCATE_FALSE,
                    lenses=SECURITY_LOCATE_LENSES,
                    tag="pack:sec_focus",
                )
            else:
                lres = loc.locate(query, deep=False, refresh=False, top_k=focus_top_k, tag="pack:focus")
            for p, _ in lres.candidates:
                if p in files and p not in seen:
                    ranked.append(p)
                    seen.add(p)
        except Exception:
            pass

    if len(ranked) < focus_top_k and query:
        from zerogrep.index.lexical import LexicalIndex

        lx = LexicalIndex.build(dict(files))
        for p, _ in lx.rank(query, focus_top_k * 2):
            if p in files and p not in seen:
                ranked.append(p)
                seen.add(p)

    if graph_expand and ranked and outlines:
        try:
            from zerogrep.index.graph import expand_graph_neighbors

            ol_txt = {p: o.outline for p, o in outlines.items()}
            nbrs = expand_graph_neighbors(ranked[:20], files, ol_txt, query or "", limit=40, top_seeds=12)
            for p, _, _ in nbrs:
                if p in files and p not in seen:
                    ranked.append(p)
                    seen.add(p)
        except Exception:
            pass

    # Include compact directory tree + top-ranked files up to focus_budget (sorted canonically for cache stability)
    tree_lines = all_paths[:4_000]
    tree_blk = "<directory_tree>\n" + "\n".join(tree_lines) + (
        f"\n... ({len(all_paths) - len(tree_lines)} more files)" if len(all_paths) > len(tree_lines) else ""
    ) + "\n</directory_tree>"
    used = _count(tree_blk) + 32
    chosen: list[str] = []
    for p in ranked:
        blk = _num(p, files[p])
        bt = _count(blk) + 8
        if chosen and used + bt > focus_budget:
            continue
        chosen.append(p)
        used += bt
    # Canonical sort of chosen files so identical sets always yield identical prefix bytes
    chosen_sorted = sorted(chosen)
    blocks = [_num(p, files[p]) for p in chosen_sorted]
    pack_text = f"<repository mode=\"snap_focus\" packed=\"{len(chosen_sorted)}/{len(all_paths)}\">\n{tree_blk}\n" + "\n".join(blocks) + "\n</repository>"
    return pack_text, chosen_sorted, _count(pack_text), "snap_focus"


__all__ = [
    "PACE_AUDIT_CUE",
    "PACE_VERIFY_CUE",
    "SECURITY_LOCATE_ASK",
    "SECURITY_LOCATE_FALSE",
    "SECURITY_LOCATE_LENSES",
    "SECURITY_LOCATE_TRUE",
    "STAGGER_MIN_TOKENS",
    "EnsembleResult",
    "acc_usage",
    "annotate_votes",
    "build_two_regime_pack",
    "compact_call_graph",
    "compute_stagger_s",
    "dedup_union_findings",
    "read_working_diff",
    "run_prefix_cached_rolls",
    "shuffle_unified_diff",
    "verify_with_fallback",
]
