"""Live SubQ smoke test (requires SUBQ_API_KEY). Used by `zerogrep smoke` and tests/test_live_smoke.py.

Checks:
  1. Savant 1.4 strict JSON-schema response (temperature omitted, max_tokens >= 20000)
  2. Prefix-cache hit: two calls with an identical ~prefix + appended delta -> cached_tokens > 0
  3. Snap 1.3 /v1/systemone returns valid noul / choice / score answers
  4. Two-point tokenizer calibration succeeds
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from zerogrep.cache.delta_tail import RepoRAMSession
from zerogrep.clients.savant import SavantClient
from zerogrep.clients.snap import ChoiceAnswer, NoulAnswer, ScoreAnswer, SnapClient, choice, noul, score
from zerogrep.config import MIN_MAX_TOKENS, Settings
from zerogrep.packer.canonical import PackConfig
from zerogrep.telemetry.ledger import Ledger


@dataclass
class SmokeCheck:
    name: str
    ok: bool
    detail: dict[str, Any] = field(default_factory=dict)
    error: str = ""


def _schema() -> tuple[str, dict[str, Any]]:
    return ("smoke_answer", {
        "type": "object",
        "properties": {"answer": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}}},
        "required": ["answer", "files"], "additionalProperties": False,
    })


def run_smoke(root: Path, settings: Settings | None = None, ledger: Ledger | None = None,
              state_dir: Path | None = None) -> list[SmokeCheck]:
    settings = settings or Settings.from_env(root)
    ledger = ledger or Ledger(None)
    checks: list[SmokeCheck] = []
    savant = SavantClient(settings, ledger=ledger)
    snap = SnapClient(settings, ledger=ledger)

    # 1 + 2: structured output and prefix caching over a real packed snapshot (this repo).
    try:
        cfg = PackConfig(root=root, max_tokens=settings.max_context_tokens)
        sd = state_dir or (root / ".zerogrep" / "smoke")
        session = RepoRAMSession.create(cfg, sd, persist=True)
        q1 = "<query>List up to 3 source files that implement the HTTP client for SubQ Savant.</query>"
        r1 = savant.complete(session.build_messages(q1), schema=_schema(), reasoning_effort="low",
                             max_tokens=MIN_MAX_TOKENS, tag="smoke-1")
        checks.append(SmokeCheck("savant_strict_json", isinstance(r1.parsed, dict) and "answer" in r1.parsed, {
            "prompt_tokens": r1.usage.prompt_tokens, "completion_tokens": r1.usage.completion_tokens,
            "reasoning_tokens": r1.usage.reasoning_tokens, "finish_reason": r1.finish_reason,
            "max_tokens": r1.max_tokens_used, "latency_s": round(r1.latency_s, 2)}))
        prefix_before = session.prefix_sha256()
        # Simulate a live edit via an in-memory override and append a delta.
        some_file = next(iter(sorted(session.base_files)))
        session.refresh(overrides={some_file: session.base_files[some_file] + "\n# zerogrep smoke edit\n"})
        assert session.prefix_sha256() == prefix_before, "prefix mutated by delta"
        time.sleep(2)
        q2 = "<query>Which file did delta rev 1 change? Return it in files.</query>"
        r2 = savant.complete(session.build_messages(q2), schema=_schema(), reasoning_effort="low",
                             max_tokens=MIN_MAX_TOKENS, tag="smoke-2")
        checks.append(SmokeCheck("savant_prefix_cache_hit", r2.usage.cached_tokens > 0, {
            "prompt_tokens": r2.usage.prompt_tokens, "cached_tokens": r2.usage.cached_tokens,
            "cache_hit_pct": round(r2.cache_hit_pct, 2), "prefix_sha256": prefix_before[:16],
            "delta_aware": some_file in (r2.parsed or {}).get("files", []), "edited_file": some_file}))
    except Exception as e:
        checks.append(SmokeCheck("savant", False, error=f"{type(e).__name__}: {e}"))

    # 3: Snap 1.3 noul / choice / score.
    try:
        resp = snap.decide(
            "Task: rename a misspelled local variable inside one function of utils.py.",
            {"is_relevant": noul("Is utils.py directly required to fix the task?", "Direct edit target", "Unrelated"),
             "route": choice("Which retrieval strategy should handle this query?",
                             {"local_rg": "Single-file literal lookup or typo fix",
                              "savant_ram": "Multi-file, architectural or history question"}),
             "severity": score("How severe is the risk of this change?", ["Low", "Medium", "High", "Critical"])},
            tag="smoke-snap")
        a = resp.answers
        ok = isinstance(a["is_relevant"], NoulAnswer) and isinstance(a["route"], ChoiceAnswer) \
            and isinstance(a["severity"], ScoreAnswer)
        checks.append(SmokeCheck("snap_decisions", ok, {
            "is_relevant": a["is_relevant"].model_dump(), "route": a["route"].model_dump(),
            "severity": a["severity"].model_dump(), "input_tokens": resp.input_tokens,
            "latency_s": round(resp.latency_s, 3)}))
    except Exception as e:
        checks.append(SmokeCheck("snap_decisions", False, error=f"{type(e).__name__}: {e}"))

    # 4: two-point tokenizer calibration on real repo text.
    try:
        sample = "".join(p.read_text(errors="replace") for p in sorted((root / "zerogrep").rglob("*.py")))
        cal = savant.calibrate(sample)
        checks.append(SmokeCheck("tokenizer_calibration", 0.5 <= cal.multiplier <= 3.0, cal.to_dict()))
    except Exception as e:
        checks.append(SmokeCheck("tokenizer_calibration", False, error=f"{type(e).__name__}: {e}"))
    return checks
