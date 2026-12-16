"""SubQ Savant 1.4 client: strict parameter enforcement, retry/backoff, TPM pacing,
truncation recovery, usage + prefix-cache accounting, and two-point tokenizer calibration.

Talks to the OpenAI-compatible `POST /v1/chat/completions` endpoint over httpx so that
every retry/pacing decision is explicit (SubQ returns no Retry-After headers).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from zerogrep.config import (
    BIG_CALL_TOKENS,
    CALIBRATION_LARGE_TOKENS,
    CALIBRATION_SMALL_TOKENS,
    CONCURRENT_LIMIT_MAX_WAIT_S,
    DEFAULT_MAX_TOKENS,
    DEFAULT_REASONING_EFFORT,
    FORBIDDEN_MODEL_ALIASES,
    FORBIDDEN_SAVANT_PARAMS,
    MAX_TRUNCATION_RETRY_TOKENS,
    MIN_MAX_TOKENS,
    RETRY_BASE_S,
    RETRY_MAX_ATTEMPTS,
    RETRY_MAX_S,
    RETRYABLE_STATUS,
    SAVANT_MAX_CONCURRENCY,
    SAVANT_MODEL,
    TPM_WINDOW_S,
    VALID_REASONING_EFFORTS,
    Settings,
    savant_cost_usd,
    savant_uncached_equivalent_usd,
)
from zerogrep.telemetry.ledger import Ledger
from zerogrep.tokens import (
    Calibration,
    TokenCounter,
    fit_marginal_slope,
    raw_token_count,
    save_calibration,
)


class SubQError(RuntimeError):
    """Base error for SubQ API failures."""


class SubQConfigError(SubQError):
    """Client-side contract violation (would have been an HTTP 400)."""


class SubQHTTPError(SubQError):
    def __init__(self, status: int, body: str, attempts: int = 1) -> None:
        super().__init__(f"HTTP {status} after {attempts} attempt(s): {body[:500]}")
        self.status = status
        self.body = body
        self.attempts = attempts

    def with_attempts(self, attempts: int) -> SubQHTTPError:
        self.attempts = attempts
        self.args = (f"HTTP {self.status} after {attempts} attempt(s): {self.body[:500]}",)
        return self


def is_concurrent_input_limit(e: SubQHTTPError) -> bool:
    """SubQ's per-account cap on input tokens in flight (HTTP 429, 'Concurrent input tokens')."""
    return e.status == 429 and "concurrent input tokens" in e.body.lower()


def _lock_dir() -> Path:
    return Path(os.environ.get("ZEROGREP_LOCK_DIR") or Path.home() / ".cache" / "zerogrep")


@contextlib.contextmanager
def big_call_gate(est_tokens: int, threshold: int = BIG_CALL_TOKENS):
    """Hold a machine-wide exclusive file lock while a call above `threshold` tokens is in flight."""
    if est_tokens < threshold:
        yield
        return
    path = _lock_dir() / "savant_big_call.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


class SavantDeadlineError(SubQError):
    """A streamed call had not started answering when its deadline passed and was cut off.

    Savant's reasoning volume varies widely between identical calls (30 to 16,000 tokens at
    `low` effort, ~100 tokens/s), so a caller that needs bounded latency sets `deadline_s`,
    and re-rolls or falls back when this is raised."""


class SavantTruncatedError(SubQError):
    """Reasoning exhausted max_tokens even after enlarging the budget."""


class SavantParseError(SubQError):
    """Structured output could not be parsed as JSON."""


# --------------------------------------------------------------------------------------
# Usage / results
# --------------------------------------------------------------------------------------
@dataclass
class SavantUsage:
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0

    @property
    def uncached_tokens(self) -> int:
        return max(0, self.prompt_tokens - self.cached_tokens)

    @property
    def cache_hit_pct(self) -> float:
        return (100.0 * self.cached_tokens / self.prompt_tokens) if self.prompt_tokens else 0.0

    @classmethod
    def from_api(cls, usage: dict[str, Any] | None) -> SavantUsage:
        usage = usage or {}
        ptd = usage.get("prompt_tokens_details") or {}
        ctd = usage.get("completion_tokens_details") or {}
        prompt = int(usage.get("prompt_tokens") or 0)
        cached = int(ptd.get("cached_tokens") or 0)
        return cls(
            prompt_tokens=prompt,
            cached_tokens=min(cached, prompt) if prompt else cached,
            completion_tokens=int(usage.get("completion_tokens") or 0),
            reasoning_tokens=int(ctd.get("reasoning_tokens") or 0),
        )


@dataclass
class SavantResult:
    content: str | None
    parsed: dict[str, Any] | None
    finish_reason: str | None
    usage: SavantUsage
    latency_s: float
    ttft_s: float | None
    cost_usd: float
    uncached_equivalent_usd: float
    reasoning_chars: int
    attempts: int
    max_tokens_used: int
    model: str
    streamed: bool = False
    tag: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def cache_hit_pct(self) -> float:
        return self.usage.cache_hit_pct

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["cache_hit_pct"] = round(self.cache_hit_pct, 3)
        d.pop("content", None)
        d.pop("parsed", None)
        return d


# --------------------------------------------------------------------------------------
# Strict JSON Schema helpers
# --------------------------------------------------------------------------------------
def assert_strict_schema(schema: dict[str, Any], path: str = "$") -> None:
    """Raise SubQConfigError unless every object sets additionalProperties:false and
    lists EVERY property in `required` (SubQ strict structured-output rules)."""
    t = schema.get("type")
    types = t if isinstance(t, list) else [t]
    if "object" in types:
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is not False:
            raise SubQConfigError(f"{path}: object schemas must set additionalProperties: false")
        if sorted(schema.get("required", [])) != sorted(props):
            raise SubQConfigError(f"{path}: `required` must list every property ({sorted(props)})")
        for k, v in props.items():
            assert_strict_schema(v, f"{path}.{k}")
    if "array" in types and isinstance(schema.get("items"), dict):
        assert_strict_schema(schema["items"], f"{path}[]")
    if schema.get("format") in {"date-time", "date", "time"}:
        raise SubQConfigError(f"{path}: native datetime formats are unsupported; use plain strings")
    for key in ("anyOf", "oneOf", "allOf"):
        for i, sub in enumerate(schema.get(key, []) or []):
            assert_strict_schema(sub, f"{path}.{key}[{i}]")


def json_schema_format(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    assert_strict_schema(schema)
    return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}


_FENCE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S)


def parse_json_content(content: str) -> dict[str, Any]:
    try:
        val = json.loads(content)
        if isinstance(val, dict):
            return val
    except json.JSONDecodeError:
        pass
    m = _FENCE.search(content)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    start, end = content.find("{"), content.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(content[start : end + 1])
        except json.JSONDecodeError:
            pass
    raise SavantParseError(f"could not parse structured output: {content[:200]!r}")


# --------------------------------------------------------------------------------------
# Pacing & backoff
# --------------------------------------------------------------------------------------
def backoff_delay(attempt: int, base: float = RETRY_BASE_S, cap: float = RETRY_MAX_S,
                  rng: random.Random | None = None) -> float:
    """Exponential backoff with jitter: uniform(0.5, 1.0) x min(cap, base x 2^attempt)."""
    rng = rng or random
    return min(cap, base * (2**attempt)) * rng.uniform(0.5, 1.0)


class TPMPacer:
    """Client-side sliding-window input-TPM limiter (SubQ sends no x-ratelimit headers)."""

    def __init__(self, max_tpm: int, window_s: float = TPM_WINDOW_S,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.max_tpm = max_tpm
        self.window_s = window_s
        self._clock = clock
        self._sleep = sleep
        self._events: deque[list[float]] = deque()  # [timestamp, tokens]
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= self.window_s:
            self._events.popleft()

    def in_window(self) -> int:
        with self._lock:
            self._prune(self._clock())
            return int(sum(e[1] for e in self._events))

    def acquire(self, tokens: int) -> tuple[list[float], float]:
        """Block until `tokens` fit in the window. Returns (handle, waited_seconds)."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                self._prune(now)
                used = sum(e[1] for e in self._events)
                if not self._events or used + tokens <= self.max_tpm:
                    handle = [now, float(tokens)]
                    self._events.append(handle)
                    return handle, waited
                wait = max(0.05, self.window_s - (now - self._events[0][0]))
            self._sleep(wait)
            waited += wait

    def settle(self, handle: list[float], actual_tokens: int) -> None:
        with self._lock:
            handle[1] = float(actual_tokens)


# --------------------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------------------
class SavantClient:
    """Pinned `subq-savant-1.4` chat-completions client."""

    _concurrency = threading.Semaphore(SAVANT_MAX_CONCURRENCY)

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str = SAVANT_MODEL,
        transport: httpx.BaseTransport | None = None,
        ledger: Ledger | None = None,
        pacer: TPMPacer | None = None,
        token_counter: TokenCounter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_s: float | None = None,
        rng: random.Random | None = None,
    ) -> None:
        settings = settings or Settings.from_env()
        self.api_key = api_key or settings.api_key
        if not self.api_key:
            raise SubQConfigError("SUBQ_API_KEY is not set")
        if model in FORBIDDEN_MODEL_ALIASES:
            raise SubQConfigError(f"refusing floating alias {model!r}; pin {SAVANT_MODEL!r}")
        self.model = model
        self.base_url = (base_url or settings.base_url).rstrip("/")
        self.ledger = ledger or Ledger()
        self.pacer = pacer or TPMPacer(settings.max_input_tpm)
        self.tokens = token_counter or TokenCounter()
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._stream_supported: bool | None = None
        self._http = httpx.Client(
            base_url=self.base_url,
            transport=transport,
            timeout=httpx.Timeout(timeout_s or settings.request_timeout_s, connect=30.0),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )

    def close(self) -> None:
        self._http.close()

    # ---------------------------------------------------------------- payload rules
    def build_payload(
        self,
        messages: list[dict[str, Any]],
        *,
        response_format: dict[str, Any] | None = None,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float | None = None,
        stream: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        bad = FORBIDDEN_SAVANT_PARAMS.intersection(extra)
        if bad:
            raise SubQConfigError(f"forbidden Savant parameter(s): {sorted(bad)}")
        if temperature is not None and float(temperature) != 1.0:
            raise SubQConfigError("Savant 1.4 only accepts temperature omitted or exactly 1")
        if reasoning_effort not in VALID_REASONING_EFFORTS:
            raise SubQConfigError(
                f"reasoning_effort must be one of {VALID_REASONING_EFFORTS} (reasoning cannot be disabled)"
            )
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max(int(max_tokens), MIN_MAX_TOKENS),
            "reasoning_effort": reasoning_effort,
        }
        if temperature is not None:
            payload["temperature"] = 1
        if response_format is not None:
            if response_format.get("type") == "json_schema":
                assert_strict_schema(response_format["json_schema"]["schema"])
            payload["response_format"] = response_format
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        payload.update(extra)
        return payload

    def estimate_input_tokens(self, messages: Iterable[dict[str, Any]]) -> int:
        total = 0
        for m in messages:
            c = m.get("content")
            total += self.tokens.count(c if isinstance(c, str) else json.dumps(c)) + 8
        return total

    # ---------------------------------------------------------------- transport
    def _post_once(self, payload: dict[str, Any],
                   deadline_s: float | None = None) -> tuple[dict[str, Any], float | None, bool]:
        """One HTTP attempt. Returns (completion_json, ttft_s, streamed)."""
        if payload.get("stream"):
            return self._post_stream(payload, deadline_s)
        resp = self._http.post("/chat/completions", json=payload)
        if resp.status_code != 200:
            raise SubQHTTPError(resp.status_code, resp.text)
        return resp.json(), None, False

    def _post_stream(self, payload: dict[str, Any],
                     deadline_s: float | None = None) -> tuple[dict[str, Any], float | None, bool]:
        """Streamed attempt. With `deadline_s`, a call whose answer has not started by then is cut off
        (SavantDeadlineError): the connection is closed, so the slot is free for a re-roll at once."""
        t0 = time.perf_counter()
        ttft: float | None = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason = None
        usage: dict[str, Any] | None = None
        model = payload["model"]
        kw: dict[str, Any] = {}
        if deadline_s:  # reasoning deltas are not always streamed: a silent socket must time out too
            kw["timeout"] = httpx.Timeout(deadline_s, connect=30.0)
        try:
            return self._read_stream(payload, deadline_s, kw, t0, ttft, content_parts, reasoning_parts,
                                     finish_reason, usage, model)
        except httpx.ReadTimeout:
            if deadline_s and not content_parts:
                raise SavantDeadlineError(f"no answer within {deadline_s:.0f}s (silent stream)") from None
            raise

    def _read_stream(self, payload: dict[str, Any], deadline_s: float | None, kw: dict[str, Any], t0: float,
                     ttft: float | None, content_parts: list[str], reasoning_parts: list[str],
                     finish_reason: Any, usage: dict[str, Any] | None,
                     model: str) -> tuple[dict[str, Any], float | None, bool]:
        with self._http.stream("POST", "/chat/completions", json=payload, **kw) as resp:
            if resp.status_code != 200:
                resp.read()
                raise SubQHTTPError(resp.status_code, resp.text)
            for line in resp.iter_lines():
                if deadline_s and not content_parts and time.perf_counter() - t0 > deadline_s:
                    raise SavantDeadlineError(
                        f"no answer within {deadline_s:.0f}s ({sum(map(len, reasoning_parts))} reasoning chars)")
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                model = chunk.get("model", model)
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    piece = delta.get("content")
                    rpiece = delta.get("reasoning") or delta.get("reasoning_content")
                    if (piece or rpiece) and ttft is None:
                        ttft = time.perf_counter() - t0
                    if piece:
                        content_parts.append(piece)
                    if rpiece:
                        reasoning_parts.append(rpiece)
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
        message = {"role": "assistant", "content": "".join(content_parts) or None,
                   "reasoning": "".join(reasoning_parts) or None}
        return ({"model": model, "choices": [{"message": message, "finish_reason": finish_reason}],
                 "usage": usage or {}}, ttft, True)

    def _post_with_retry(self, payload: dict[str, Any], est_tokens: int = 0,
                         deadline_s: float | None = None) -> tuple[dict[str, Any], float | None, bool, int, float]:
        """Returns (completion, ttft, streamed, attempts, start time of the successful attempt).

        The start time is returned, never stored on the client: one client is shared by many worker
        threads, and a shared attribute let a later call overwrite an earlier call's start time,
        which under-reported latency for every parallel call."""
        attempt = 0
        limit_waited = 0.0
        while True:
            attempt += 1
            try:
                with self._concurrency, big_call_gate(est_tokens):
                    attempt_t0 = time.perf_counter()
                    data, ttft, streamed = (self._post_once(payload, deadline_s) if deadline_s
                                            else self._post_once(payload))
                return data, ttft, streamed, attempt, attempt_t0
            except SubQHTTPError as e:
                if payload.get("stream") and e.status in (400, 422) and "stream" in e.body.lower():
                    # Streaming unsupported: fall back to a plain request (no TTFT available).
                    self._stream_supported = False
                    payload = {k: v for k, v in payload.items() if k not in ("stream", "stream_options")}
                    deadline_s = None  # a deadline needs the stream
                    attempt -= 1
                    continue
                if is_concurrent_input_limit(e) and limit_waited < CONCURRENT_LIMIT_MAX_WAIT_S:
                    # Another in-flight call holds the account's input-token budget: wait it out.
                    delay = 15.0 + self._rng.uniform(0.0, 15.0)
                    limit_waited += delay
                    attempt -= 1
                    self.ledger.record("savant_retry", status=429, reason="concurrent_input_limit",
                                       waited_s=round(limit_waited, 1))
                    self._sleep(delay)
                    continue
                if e.status not in RETRYABLE_STATUS or attempt > RETRY_MAX_ATTEMPTS:
                    raise e.with_attempts(attempt) from None
                self.ledger.record("savant_retry", status=e.status, attempt=attempt)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if attempt > RETRY_MAX_ATTEMPTS:
                    raise SubQError(f"transport failure after {attempt} attempts: {e}") from e
                self.ledger.record("savant_retry", status="transport", attempt=attempt, error=str(e)[:200])
            self._sleep(backoff_delay(attempt - 1, rng=self._rng))

    # ---------------------------------------------------------------- public API
    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        schema: tuple[str, dict[str, Any]] | None = None,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        stream: bool = False,
        est_input_tokens: int | None = None,
        tag: str | None = None,
        parse_retries: int = 1,
        deadline_s: float | None = None,
    ) -> SavantResult:
        """Run one completion with pacing, retries, truncation recovery and JSON parsing.

        `deadline_s` (streams the call): raise SavantDeadlineError if the answer has not started by then."""
        response_format = json_schema_format(*schema) if schema else None
        budget = max(int(max_tokens), MIN_MAX_TOKENS)
        est = est_input_tokens if est_input_tokens is not None else self.estimate_input_tokens(messages)
        use_stream = (stream or bool(deadline_s)) and self._stream_supported is not False
        total_attempts = 0
        truncation_retries = 0
        parse_failures = 0
        t_start = time.perf_counter()
        while True:
            payload = self.build_payload(messages, response_format=response_format,
                                         reasoning_effort=reasoning_effort, max_tokens=budget,
                                         stream=use_stream)
            handle, waited = self.pacer.acquire(est)
            t0 = time.perf_counter()
            try:
                data, ttft, streamed, attempts, attempt_t0 = self._post_with_retry(
                    payload, est, deadline_s if use_stream else None)
            except SavantDeadlineError as e:
                self.pacer.settle(handle, est)
                self.ledger.record("savant_cut_off", tag=tag, deadline_s=deadline_s, est_prompt_tokens=est,
                                   effort=reasoning_effort, detail=str(e)[:120])
                raise
            except Exception:
                self.pacer.settle(handle, est)
                raise
            # Latency of the successful attempt only; lock and rate-limit waits are logged apart.
            latency = time.perf_counter() - attempt_t0
            queue_wait = attempt_t0 - t0
            total_attempts += attempts
            usage = SavantUsage.from_api(data.get("usage"))
            self.pacer.settle(handle, usage.prompt_tokens or est)
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            content = message.get("content")
            finish = choice.get("finish_reason")
            reasoning = message.get("reasoning") or ""
            cost = savant_cost_usd(usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens)
            self.ledger.record(
                "savant", model=data.get("model", self.model), tag=tag,
                prompt_tokens=usage.prompt_tokens, cached_tokens=usage.cached_tokens,
                completion_tokens=usage.completion_tokens, reasoning_tokens=usage.reasoning_tokens,
                cache_hit_pct=round(usage.cache_hit_pct, 3), latency_s=round(latency, 3),
                ttft_s=round(ttft, 3) if ttft is not None else None, cost_usd=round(cost, 8),
                finish_reason=finish, attempts=attempts, max_tokens=budget, effort=reasoning_effort,
                pacer_wait_s=round(waited, 3) if waited else None,
                queue_wait_s=round(queue_wait, 3) if queue_wait > 0.5 else None,
            )
            truncated = content is None or finish == "length" or (not str(content).strip())
            if truncated:
                if truncation_retries >= 2 or budget >= MAX_TRUNCATION_RETRY_TOKENS:
                    raise SavantTruncatedError(
                        f"output truncated (finish_reason={finish}) at max_tokens={budget}")
                truncation_retries += 1
                budget = min(int(budget * 1.5), MAX_TRUNCATION_RETRY_TOKENS)
                continue
            parsed = None
            if response_format is not None:
                try:
                    parsed = parse_json_content(content)
                except SavantParseError:
                    parse_failures += 1
                    if parse_failures > parse_retries:
                        raise
                    continue
            return SavantResult(
                content=content, parsed=parsed, finish_reason=finish, usage=usage,
                latency_s=time.perf_counter() - t_start if (truncation_retries or parse_failures) else latency,
                ttft_s=ttft, cost_usd=cost,
                uncached_equivalent_usd=savant_uncached_equivalent_usd(usage.prompt_tokens,
                                                                       usage.completion_tokens),
                reasoning_chars=len(reasoning), attempts=total_attempts, max_tokens_used=budget,
                model=data.get("model", self.model), streamed=streamed, tag=tag,
                extra={"truncation_retries": truncation_retries, "parse_failures": parse_failures},
            )

    # ---------------------------------------------------------------- calibration
    def calibrate(self, sample_text: str, persist: bool = True) -> Calibration:
        """Two-point marginal-slope calibration of local o200k counts vs usage.prompt_tokens."""
        small = _slice_to_raw_tokens(sample_text, CALIBRATION_SMALL_TOKENS)
        large = _slice_to_raw_tokens(sample_text, CALIBRATION_LARGE_TOKENS)
        points = []
        schema = ("calibration_ack", {"type": "object", "properties": {"ok": {"type": "boolean"}},
                                      "required": ["ok"], "additionalProperties": False})
        for text in (small, large):
            msgs = [{"role": "user", "content": "Reply with {\"ok\": true}.\n\n" + text}]
            res = self.complete(msgs, schema=schema, reasoning_effort="low",
                                max_tokens=MIN_MAX_TOKENS, tag="calibration")
            points.append({"local_raw": raw_token_count(msgs[0]["content"]),
                           "api_prompt_tokens": res.usage.prompt_tokens})
        slope = fit_marginal_slope(points[0]["local_raw"], points[0]["api_prompt_tokens"],
                                   points[1]["local_raw"], points[1]["api_prompt_tokens"])
        cal = Calibration(round(slope, 4), "live-two-point", points)
        if persist:
            save_calibration(cal)
        self.tokens.calibration = cal
        return cal


def _slice_to_raw_tokens(text: str, target: int) -> str:
    """Return a prefix of `text` with roughly `target` o200k tokens (repeat text if short)."""
    if not text:
        text = "def placeholder():\n    return 42\n"
    while raw_token_count(text) < target:
        text = text + "\n" + text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi) // 2
        if raw_token_count(text[:mid]) < target:
            lo = mid + 1
        else:
            hi = mid
    return text[:lo]
