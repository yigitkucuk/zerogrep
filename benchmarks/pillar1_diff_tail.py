"""Pillar 1 - Append-Only Diff-Tail cache stability: Naive Repack vs ZeroGrep Diff Tail.

Protocol
  * Base: the pinned ~2.6M-token flagship corpus (fastapi + starlette + pydantic + git history).
  * 10 sequential, deterministic behavioural edits spread over files packed early (docs_src),
    middle (fastapi/) and late (T5 starlette / pydantic) in the snapshot.
  * After edit k ask a question whose ground-truth answer changed because of edit k
    (turns 5 and 10 ask about ALL edits so far -> last-write-wins over several revs).
  * Naive Repack: re-pack the full tree after each edit (prefix busts at the first edited byte).
    Diff Tail: messages[0..1] byte-identical (SHA asserted), `<delta rev="k">` appended.
  * Offline (no API): longest-common-prefix analysis of consecutive requests -> the upper bound
    on what any prefix cache could serve. Live (SUBQ_API_KEY): measured cached_tokens, TTFT,
    latency, list-price cost and exact-match edit awareness.

Usage: python -m benchmarks.pillar1_diff_tail [--quick|--full] [--resume/--no-resume] [--offline]
"""

from __future__ import annotations

import argparse
import hashlib
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.common import (
    CACHE_DIR,
    EXTRAS,
    PRIMARY,
    Checkpoint,
    checkout,
    corpus_info,
    corpus_pack_config,
    envelope,
    log,
    mean,
    require_key,
    write_result,
)
from zerogrep.cache.delta_tail import SYSTEM_PROMPT, RepoRAMSession
from zerogrep.config import SAVANT_MODEL, savant_cost_usd
from zerogrep.packer.canonical import PackConfig, pack
from zerogrep.tokens import TokenCounter

ANSWER_SCHEMA = ("edit_awareness_answer", {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "description": "Short natural-language answer."},
        "values": {"type": "array", "items": {"type": "string"},
                   "description": "The exact current literal value(s) asked for, in the order asked."},
    },
    "required": ["answer", "values"], "additionalProperties": False,
})


@dataclass(frozen=True)
class Edit:
    k: int
    repo: str  # "fastapi" | "starlette" | "pydantic"
    replacements: tuple[tuple[str, str, str], ...]  # (relpath, old, new) - every occurrence replaced
    position: str
    description: str
    question: str
    expected: tuple[str, ...]
    stale: tuple[str, ...]


EDITS: tuple[Edit, ...] = (
    Edit(1, "fastapi", (("docs_src/first_steps/tutorial001_py310.py", '"Hello World"', '"Hello Repo RAM"'),),
         "early", "first-steps tutorial root message",
         "What JSON message does the root path operation of the first-steps tutorial app (docs_src/first_steps/tutorial001_py310.py) return right now? Put the message string in values.",
         ("Hello Repo RAM",), ("Hello World",)),
    Edit(2, "fastapi", (("fastapi/exception_handlers.py", "status_code=422,", "status_code=409,"),
                        ("fastapi/openapi/utils.py", 'http422 = "422"', 'http422 = "409"')),
         "middle", "validation-error status code (handler + OpenAPI)",
         "When request validation fails, which HTTP status code does FastAPI's default request-validation exception handler send, and which response status key does the generated OpenAPI document use for validation errors? Put the status code(s) in values.",
         ("409",), ("422",)),
    Edit(3, "fastapi", (("fastapi/openapi/constants.py", '"#/components/schemas/', '"#/components/zg_models/'),),
         "middle", "OpenAPI $ref prefix",
         "What prefix does FastAPI currently use for `$ref` references to model schemas in the generated OpenAPI document? Put the exact prefix in values.",
         ("#/components/zg_models/",), ("#/components/schemas/",)),
    Edit(4, "fastapi", (("fastapi/security/api_key.py", 'detail="Not authenticated"', 'detail="Credentials required"'),
                        ("fastapi/security/http.py", 'detail="Not authenticated"', 'detail="Credentials required"')),
         "middle", "not-authenticated error detail (api_key + http security)",
         "What `detail` message does FastAPI's API-key / HTTP security dependency put in the HTTPException when a request has no credentials? Put the exact message in values.",
         ("Credentials required",), ("Not authenticated",)),
    Edit(5, "fastapi", (("fastapi/applications.py", '] = "/openapi.json",', '] = "/schema/openapi.json",'),),
         "middle", "default openapi_url (combined question over edits 1-5)",
         "Report the CURRENT value of each of the following, in this order, as the five entries of values: (a) the root message returned by the first-steps tutorial app, (b) the default HTTP status code of FastAPI's request-validation error handler, (c) the OpenAPI schema `$ref` prefix, (d) the security dependencies' not-authenticated `detail` message, (e) the default `openapi_url` of a FastAPI application.",
         ("Hello Repo RAM", "409", "#/components/zg_models/", "Credentials required", "/schema/openapi.json"),
         ("Hello World", "422", "#/components/schemas/", "Not authenticated")),
    Edit(6, "fastapi", (("fastapi/openapi/docs.py", '"dom_id": "#swagger-ui"', '"dom_id": "#zerogrep-ui"'),),
         "middle", "Swagger UI dom_id default",
         "Which `dom_id` does FastAPI's default Swagger UI configuration (swagger_ui_default_parameters) mount into? Put the exact value in values.",
         ("#zerogrep-ui",), ("#swagger-ui",)),
    Edit(7, "starlette", (("starlette/middleware/cors.py", "max_age: int = 600,", "max_age: int = 1800,"),),
         "late", "CORS preflight max_age (cross-repo)",
         "When a FastAPI app adds `fastapi.middleware.cors.CORSMiddleware` without specifying max_age, what Access-Control-Max-Age value is sent on preflight responses? Put the number in values.",
         ("1800",), ("600",)),
    Edit(8, "starlette", (("starlette/middleware/gzip.py", "minimum_size: int = 500", "minimum_size: int = 4096"),),
         "late", "GZip minimum_size (cross-repo)",
         "What is the default `minimum_size` (in bytes) below which the GZip middleware used by FastAPI will not compress responses? Put the number in values.",
         ("4096",), ("500",)),
    Edit(9, "starlette", (("starlette/requests.py", "max_files: int | float = 1000,", "max_files: int | float = 64,"),),
         "late", "multipart max_files default (cross-repo)",
         "By default, how many files may a multipart form parsed by `Request.form()` contain before Starlette rejects it? Put the number in values.",
         ("64",), ("1000",)),
    Edit(10, "pydantic", (("pydantic/networks.py", "MAX_EMAIL_LENGTH = 2048", "MAX_EMAIL_LENGTH = 320"),),
         "late", "pydantic MAX_EMAIL_LENGTH (combined question over edits 1-10)",
         "Report the CURRENT value of each of the following, in this order, as the ten entries of values: (a) first-steps tutorial root message, (b) default request-validation error status code, (c) OpenAPI `$ref` prefix, (d) security not-authenticated detail message, (e) default `openapi_url`, (f) Swagger UI default `dom_id`, (g) default CORS preflight max_age, (h) default GZip minimum_size, (i) default multipart max_files, (j) the maximum email length pydantic's email validation allows.",
         ("Hello Repo RAM", "409", "#/components/zg_models/", "Credentials required", "/schema/openapi.json",
          "#zerogrep-ui", "1800", "4096", "64", "320"),
         ("Hello World", "422", "#/components/schemas/", "Not authenticated", "#swagger-ui", "2048")),
)

QUICK_KS = (1, 2, 7)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().strip("`'\"").lower())


def grade(edit: Edit, parsed: dict[str, Any] | None) -> bool:
    """Exact deterministic check: every expected value present in `values`, no stale value present."""
    if not parsed:
        return False
    vals = [_norm(str(v)) for v in parsed.get("values") or []]
    blob = " | ".join(vals)
    if not all(_norm(e) in blob for e in edit.expected):
        return False
    # A stale value only counts against the answer when it stands alone as a reported value.
    return not any(_norm(s) == v for s in edit.stale for v in vals)


def apply_edits(dirs: dict[str, Path], upto: int, edits: tuple[Edit, ...] = EDITS) -> None:
    for e in edits:
        if e.k > upto:
            break
        for rel, old, new in e.replacements:
            p = dirs[e.repo] / rel
            text = p.read_text()
            if old not in text:
                if new in text:
                    continue  # already applied (resume)
                raise RuntimeError(f"edit {e.k}: {old!r} not found in {e.repo}/{rel} at the pinned ref")
            p.write_text(text.replace(old, new))


def fresh_dirs() -> dict[str, Path]:
    dirs = {PRIMARY.name: checkout(PRIMARY, label="p1", fresh=True)}
    for p in EXTRAS:
        dirs[p.name] = checkout(p, label="p1", fresh=True)
    return dirs


def query_block(edit: Edit) -> str:
    return f'<query primitive="edit_awareness" k="{edit.k}">\n{edit.question}\n</query>'


def _lcp(a: str, b: str) -> int:
    lo, hi = 0, min(len(a), len(b))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _serialize(messages: list[dict[str, str]]) -> str:
    return "".join(f"<|{m['role']}|>{m['content']}<|end|>" for m in messages)


def _sha(messages: list[dict[str, str]]) -> str:
    return hashlib.sha256(_serialize(messages[:2]).encode()).hexdigest()


def naive_messages(cfg: PackConfig, counter: TokenCounter, edit_k: Edit | None) -> list[dict[str, str]]:
    """Fair naive baseline: same packer and framing, but no content hash in the leading tag, so its
    prefix only diverges at the first edited byte (a hash up front would bust it at token ~500)."""
    res = pack(cfg, counter)
    q = query_block(edit_k) if edit_k else '<query primitive="warm">Acknowledge.</query>'
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"<base_snapshot>\n{res.body}</base_snapshot>"},
            {"role": "user", "content": "<deltas/>\n\n" + q}]


def offline_analysis(ks: list[int], counter: TokenCounter) -> dict[str, Any]:
    """Longest-common-prefix of consecutive requests (no API): upper bound on cacheable prefix."""
    out: dict[str, list[dict[str, Any]]] = {"naive_repack": [], "diff_tail": []}
    for method in ("naive_repack", "diff_tail"):
        dirs = fresh_dirs()
        cfg = corpus_pack_config(dirs[PRIMARY.name], {p.name: dirs[p.name] for p in EXTRAS})
        session = RepoRAMSession.create(cfg, CACHE_DIR / "p1_offline_state", counter, persist=False) \
            if method == "diff_tail" else None
        prev = _serialize(session.build_messages('<query primitive="warm">Acknowledge.</query>')) if session \
            else _serialize(naive_messages(cfg, counter, None))
        for k in ks:
            edit = EDITS[k - 1]
            apply_edits(dirs, k)
            if session:
                session.refresh()
                cur = _serialize(session.build_messages(query_block(edit)))
            else:
                cur = _serialize(naive_messages(cfg, counter, edit))
            n = _lcp(prev, cur)
            total = counter.count(cur)
            stable = counter.count(cur[:n])
            out[method].append({"k": k, "prompt_tokens_est": total, "stable_prefix_tokens_est": stable,
                                "max_cacheable_pct": round(100.0 * stable / total, 3) if total else 0.0,
                                "first_divergence_char": n})
            log(f"offline {method} k={k}: stable {stable:,}/{total:,} ({100.0 * stable / max(1, total):.2f}%)")
            prev = cur
    return out


def run_live(ks: list[int], counter: TokenCounter, resume: bool, effort: str, max_tokens: int,
             stream: bool) -> list[dict[str, Any]]:
    from zerogrep.clients.savant import SavantClient
    from zerogrep.telemetry.ledger import Ledger

    ledger = Ledger(CACHE_DIR / "ledgers" / "pillar1.jsonl")
    client = SavantClient(ledger=ledger)
    # Cache hits depend on the previous request, so a checkpoint is only valid for the same edit sequence:
    # the full run (1..10) never reuses calls measured in the quick run (1, 2, 7).
    ck = Checkpoint("pillar1_k" + "-".join(map(str, ks)), resume=resume)
    turns: list[dict[str, Any]] = []
    for method in ("naive_repack", "diff_tail"):
        dirs = fresh_dirs()
        cfg = corpus_pack_config(dirs[PRIMARY.name], {p.name: dirs[p.name] for p in EXTRAS})
        session = RepoRAMSession.create(cfg, CACHE_DIR / "p1_state", counter, persist=False) \
            if method == "diff_tail" else None
        base_prefix_sha = _sha(session.build_messages("")) if session else None
        for k in [0, *ks]:
            edit = EDITS[k - 1] if k else None
            if k:
                apply_edits(dirs, k)
            if session:
                if k:
                    session.refresh()
                msgs = session.build_messages(query_block(edit) if edit else
                                              '<query primitive="warm">Acknowledge.</query>')
                assert _sha(msgs) == base_prefix_sha, "diff-tail prefix mutated!"
            else:
                msgs = naive_messages(cfg, counter, edit)
            key = f"{method}:{k}"
            cached = ck.get(key)
            if cached:
                if k:
                    turns.append(cached)
                continue
            t0 = time.perf_counter()
            schema = ANSWER_SCHEMA
            res = client.complete(msgs, schema=schema, reasoning_effort=effort, max_tokens=max_tokens,
                                  stream=stream, est_input_tokens=counter.count(_serialize(msgs)),
                                  tag=f"pillar1:{key}")
            wall_s = time.perf_counter() - t0
            total_s = res.latency_s  # the answered call itself; waiting for other runs' in-flight calls is in wall_s
            rec = {
                "k": k, "method": method, "question": edit.question if edit else "warm-up",
                "expected": list(edit.expected) if edit else [], "answer": res.parsed,
                "correct": grade(edit, res.parsed) if edit else None,
                "prompt_tokens": res.usage.prompt_tokens, "cached_tokens": res.usage.cached_tokens,
                "completion_tokens": res.usage.completion_tokens, "reasoning_tokens": res.usage.reasoning_tokens,
                "cache_hit_pct": round(res.cache_hit_pct, 3), "ttft_s": round(res.ttft_s, 3) if res.ttft_s else None,
                "total_s": round(total_s, 3), "wall_s": round(wall_s, 3), "cost_usd": round(res.cost_usd, 6),
                "prefix_sha256": _sha(msgs),
                "attempts": res.attempts, "streamed": res.streamed,
            }
            ck.put(key, rec)
            log(f"live {method} k={k}: cache {rec['cache_hit_pct']:.1f}% ttft={rec['ttft_s']} "
                f"total={rec['total_s']:.1f}s ${rec['cost_usd']:.4f} correct={rec['correct']}")
            if k:
                turns.append(rec)
    return turns


def summarize(turns: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for method in ("naive_repack", "diff_tail"):
        ts = [t for t in turns if t["method"] == method]
        if not ts:
            continue
        correct = sum(1 for t in ts if t["correct"])
        out[method] = {
            "n": len(ts),
            "mean_cache_hit_pct": round(mean([t["cache_hit_pct"] for t in ts]) or 0, 3),
            "mean_ttft_s": round(m, 3) if (m := mean([t["ttft_s"] for t in ts if t["ttft_s"] is not None])) else None,
            "mean_total_s": round(mean([t["total_s"] for t in ts]) or 0, 3),
            "total_cost_usd": round(sum(t["cost_usd"] for t in ts), 6),
            "total_cost_check_usd": round(sum(savant_cost_usd(t["prompt_tokens"], t["cached_tokens"],
                                                              t["completion_tokens"]) for t in ts), 6),
            "correct": correct, "edit_awareness_accuracy": round(correct / len(ts), 4),
        }
    if "naive_repack" in out and "diff_tail" in out and out["diff_tail"]["total_cost_usd"]:
        out["cost_reduction_x"] = round(out["naive_repack"]["total_cost_usd"] / out["diff_tail"]["total_cost_usd"], 2)
    dt = [t["prefix_sha256"] for t in turns if t["method"] == "diff_tail"]
    out["prefix_sha_identical_all_turns"] = bool(dt) and len(set(dt)) == 1
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--quick", action="store_true", help=f"edits {QUICK_KS} only")
    g.add_argument("--full", action="store_true", help="all 10 edits (default)")
    ap.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--offline", action="store_true", help="skip live API calls even if SUBQ_API_KEY is set")
    ap.add_argument("--effort", default="low", choices=["low", "high", "max"])
    ap.add_argument("--max-tokens", type=int, default=20_000)
    ap.add_argument("--no-stream", action="store_true", help="disable streaming (no TTFT measurement)")
    args = ap.parse_args(argv)
    mode = "quick" if args.quick else "full"
    ks = list(QUICK_KS) if args.quick else [e.k for e in EDITS]
    counter = TokenCounter()

    dirs = fresh_dirs()
    base = pack(corpus_pack_config(dirs[PRIMARY.name], {p.name: dirs[p.name] for p in EXTRAS}), counter)
    corpus = {"repos": corpus_info(dirs[PRIMARY.name], {p.name: dirs[p.name] for p in EXTRAS}),
              "base_sha256": base.sha256, "base_tokens_est": base.manifest.est_tokens,
              "token_multiplier": counter.multiplier, "tiers": base.manifest.tiers}
    log(f"corpus: {base.manifest.est_tokens:,} est tokens, sha {base.sha256[:12]}")
    config = {"model": SAVANT_MODEL, "reasoning_effort": args.effort, "max_tokens": args.max_tokens,
              "n_edits": len(ks), "edit_ks": ks, "stream": not args.no_stream}
    edits = [{"k": e.k, "repo": e.repo, "files": [f"{e.repo}/{r[0]}" if e.repo != PRIMARY.name else r[0]
                                                    for r in e.replacements],
              "position": e.position, "description": e.description, "question": e.question,
              "expected": list(e.expected)} for e in EDITS if e.k in ks]

    offline = offline_analysis(ks, counter)
    live = require_key() and not args.offline
    data = envelope(1, "measured" if live else "offline_only", mode, corpus, config)
    data["edits"] = edits
    data["offline_prefix_analysis"] = offline
    if live:
        turns = run_live(ks, counter, args.resume, args.effort, args.max_tokens, not args.no_stream)
        data["turns"] = turns
        data["summary"] = summarize(turns)
        if len(turns) < 2 * len(ks):
            data["status"] = "partial"
    else:
        log("SUBQ_API_KEY not set (or --offline): writing offline prefix-stability analysis only")
    path = write_result("pillar1_diff_tail.json", data)
    log(f"wrote {path}")


if __name__ == "__main__":
    main()
