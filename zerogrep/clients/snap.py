"""SubQ Snap 1.3 Decisions API client (`POST /v1/systemone`).

Snap answers many calibrated questions about one `state` in a single ~136 ms call:
  * `noul`   -> probability in [0, 1] that the answer is "true"
  * `choice` -> chosen option + per-option probabilities + confidence
  * `score`  -> expected ordinal score + legend + probabilities + confidence
"""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from zerogrep.config import (
    FORBIDDEN_MODEL_ALIASES,
    NON_RETRYABLE_STATUS,
    RETRY_MAX_ATTEMPTS,
    RETRYABLE_STATUS,
    SNAP_MAX_CONCURRENCY,
    SNAP_MAX_QUESTIONS,
    SNAP_MODEL,
    SNAP_PATH,
    Settings,
    snap_cost_usd,
)
from zerogrep.telemetry.ledger import Ledger

from .savant import SubQConfigError, SubQError, SubQHTTPError, backoff_delay


# --------------------------------------------------------------------------------------
# Question builders
# --------------------------------------------------------------------------------------
def noul(instructions: str, true: str, false: str) -> dict[str, Any]:
    return {"type": "noul", "instructions": instructions, "criteria": {"true": true, "false": false}}


def choice(instructions: str, options: dict[str, str]) -> dict[str, Any]:
    if len(options) < 2:
        raise SubQConfigError("choice questions need at least two options")
    return {"type": "choice", "instructions": instructions, "criteria": dict(options)}


def score(instructions: str, levels: list[str]) -> dict[str, Any]:
    if len(levels) < 2:
        raise SubQConfigError("score questions need at least two levels")
    return {"type": "score", "instructions": instructions, "criteria": list(levels)}


# --------------------------------------------------------------------------------------
# Answer models
# --------------------------------------------------------------------------------------
class NoulAnswer(BaseModel):
    type: Literal["noul"] = "noul"
    noul: float = Field(ge=0.0, le=1.0)


class ChoiceAnswer(BaseModel):
    type: Literal["choice"] = "choice"
    choice: str
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None


class ScoreAnswer(BaseModel):
    type: Literal["score"] = "score"
    score: float
    legend: dict[str, str] = Field(default_factory=dict)
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None

    @property
    def label(self) -> str:
        idx = str(int(round(self.score)))
        return self.legend.get(idx, idx)


Answer = NoulAnswer | ChoiceAnswer | ScoreAnswer


def parse_answer(raw: dict[str, Any]) -> Answer:
    kind = raw.get("type")
    if kind == "noul":
        return NoulAnswer.model_validate(raw)
    if kind == "choice":
        return ChoiceAnswer.model_validate(raw)
    if kind == "score":
        return ScoreAnswer.model_validate(raw)
    # Tolerate a missing type tag by shape.
    if "noul" in raw:
        return NoulAnswer.model_validate({**raw, "type": "noul"})
    if "choice" in raw:
        return ChoiceAnswer.model_validate({**raw, "type": "choice"})
    if "score" in raw:
        return ScoreAnswer.model_validate({**raw, "type": "score"})
    raise SubQError(f"unrecognised Snap answer: {raw!r}")


@dataclass
class SnapResponse:
    answers: dict[str, Answer]
    input_tokens: int
    output_tokens: int
    latency_s: float
    cost_usd: float
    calls: int = 1
    raw: list[dict[str, Any]] = field(default_factory=list)

    def noul(self, key: str, default: float | None = None) -> float | None:
        a = self.answers.get(key)
        return a.noul if isinstance(a, NoulAnswer) else default


# --------------------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------------------
class SnapClient:
    _concurrency = threading.Semaphore(SNAP_MAX_CONCURRENCY)

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        transport: httpx.BaseTransport | None = None,
        ledger: Ledger | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float = 60.0,
        rng: random.Random | None = None,
    ) -> None:
        settings = settings or Settings.from_env()
        self.api_key = api_key or settings.api_key
        if not self.api_key:
            raise SubQConfigError("SUBQ_API_KEY is not set")
        resolved_model = model or settings.snap_model or SNAP_MODEL
        if resolved_model in FORBIDDEN_MODEL_ALIASES:
            raise SubQConfigError(f"refusing floating alias {resolved_model!r}; pin {SNAP_MODEL!r}")
        self.model = resolved_model
        self.ledger = ledger or Ledger()
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._http = httpx.Client(
            base_url=(base_url or settings.base_url).rstrip("/"),
            transport=transport,
            timeout=httpx.Timeout(timeout_s, connect=15.0),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )

    def close(self) -> None:
        self._http.close()

    def _post(self, payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
        attempt = 0
        while True:
            attempt += 1
            try:
                with self._concurrency:
                    resp = self._http.post(SNAP_PATH, json=payload)
                if resp.status_code == 200:
                    return resp.json(), attempt
                err = SubQHTTPError(resp.status_code, resp.text, attempt)
                retryable = resp.status_code in RETRYABLE_STATUS or resp.status_code >= 500
                if resp.status_code in NON_RETRYABLE_STATUS or not retryable:
                    raise err  # never retry 400/422
                if attempt > RETRY_MAX_ATTEMPTS:
                    raise err
                self.ledger.record("snap_retry", status=resp.status_code, attempt=attempt)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if attempt > RETRY_MAX_ATTEMPTS:
                    raise SubQError(f"Snap transport failure after {attempt} attempts: {e}") from e
            self._sleep(backoff_delay(attempt - 1, base=1.0, cap=30.0, rng=self._rng))

    def decide(self, state: str | dict[str, Any], questions: dict[str, dict[str, Any]],
               *, tag: str | None = None) -> SnapResponse:
        """Ask up to 256 questions per HTTP call; larger batches are split transparently."""
        if not questions:
            return SnapResponse({}, 0, 0, 0.0, 0.0, calls=0)
        keys = list(questions)
        answers: dict[str, Answer] = {}
        raws: list[dict[str, Any]] = []
        in_tok = out_tok = 0
        t0 = time.perf_counter()
        calls = 0
        for i in range(0, len(keys), SNAP_MAX_QUESTIONS):
            chunk = {k: questions[k] for k in keys[i : i + SNAP_MAX_QUESTIONS]}
            payload = {"model": self.model, "state": state, "questions": chunk}
            t_call = time.perf_counter()
            data, attempts = self._post(payload)
            calls += 1
            usage = data.get("usage") or {}
            it, ot = int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
            in_tok += it
            out_tok += ot
            for k, raw in (data.get("answers") or {}).items():
                answers[k] = parse_answer(raw)
            raws.append(data)
            self.ledger.record("snap", model=data.get("model", self.model), tag=tag,
                               questions=len(chunk), input_tokens=it, output_tokens=ot,
                               latency_s=round(time.perf_counter() - t_call, 4),
                               cost_usd=round(snap_cost_usd(it, ot), 8), attempts=attempts)
        missing = [k for k in keys if k not in answers]
        if missing:
            raise SubQError(f"Snap response missing answers for {missing[:5]}")
        return SnapResponse(answers, in_tok, out_tok, time.perf_counter() - t0,
                            snap_cost_usd(in_tok, out_tok), calls=calls, raw=raws)


def compact_state(obj: dict[str, Any], max_chars: int = 600_000) -> str | dict[str, Any]:
    """Keep the Snap state well under its 384K-token context window."""
    text = json.dumps(obj, ensure_ascii=False)
    if len(text) <= max_chars:
        return obj
    return text[:max_chars] + "\n...[truncated]"
