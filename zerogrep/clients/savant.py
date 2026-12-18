"""SubQ Savant 1.4 client: strict parameter enforcement, retry/backoff, TPM pacing,
truncation recovery, usage + prefix-cache accounting, and two-point tokenizer calibration.

Talks to the OpenAI-compatible `POST /v1/chat/completions` endpoint over httpx so that
every retry/pacing decision is explicit (SubQ returns no Retry-After headers).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import random
import re
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from zerogrep.config import (
    BIG_CALL_TOKENS,
    BUSY_LIMIT_MAX_WAIT_S,
    CALIBRATION_LARGE_TOKENS,
    CALIBRATION_SMALL_TOKENS,
    CONCURRENT_LIMIT_MAX_WAIT_S,
    DEFAULT_MAX_TOKENS,
    DEFAULT_REASONING_EFFORT,
    FORBIDDEN_MODEL_ALIASES,
    FORBIDDEN_SAVANT_PARAMS,
    MAX_TRUNCATION_RETRY_TOKENS,
    MIN_MAX_TOKENS,
    NON_RETRYABLE_STATUS,
    PROMPT_CACHE_KEY_MIN_CHARS,
    RETRY_BASE_S,
    RETRY_MAX_ATTEMPTS,
    RETRY_MAX_S,
    RETRYABLE_STATUS,
    SAVANT_MAX_CONCURRENCY,
    SAVANT_MAX_N,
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


def is_model_busy_limit(e: SubQHTTPError) -> bool:
    """SubQ transient busy/slot-concurrency 429 (distinct from generic rate_limit_exceeded)."""
    if e.status != 429:
        return False
    low = e.body.lower()
    return any(
        needle in low
        for needle in (
            "model_rejected_request",
            "too many concurrent",
            "concurrency limit",
            "concurrent request",
            "model is busy",
        )
    )


def derive_prompt_cache_key(messages: Iterable[dict[str, Any]], *, min_chars: int = PROMPT_CACHE_KEY_MIN_CHARS) -> str | None:
    """Derive a stable sticky-replica `prompt_cache_key` from `messages[:-1]` (the shared prefix)."""
    msgs = list(messages)
    if len(msgs) < 2:
        return None
    h = hashlib.sha256()
    total_chars = 0
    for m in msgs[:-1]:
        role = str(m.get("role") or "")
        content = m.get("content")
        cstr = content if isinstance(content, str) else json.dumps(content, sort_keys=True, ensure_ascii=False)
        total_chars += len(cstr)
        h.update(role.encode("utf-8"))
        h.update(b"\x1f")
        h.update(cstr.encode("utf-8"))
        h.update(b"\x1e")
    if total_chars < min_chars:
        return None
    return f"zg:{h.hexdigest()[:24]}"


def _lock_dir() -> Path:
    return Path(os.environ.get("ZEROGREP_LOCK_DIR") or Path.home() / ".cache" / "zerogrep")


_BIG_CALL_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def big_call_gate(est_tokens: int, threshold: int = BIG_CALL_TOKENS):
    """Hold a machine-wide exclusive file lock while a call above `threshold` tokens is in flight."""
    if est_tokens < threshold:
        yield
        return
    if fcntl is None:  # pragma: no cover - Windows fallback
        with _BIG_CALL_THREAD_LOCK:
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


@dataclass
class SavantManyResult:
    """Result of a single native `n=1..8` Savant completion (1 slot, 1x prompt_tokens)."""

    results: list[SavantResult]
    usage: SavantUsage
    cost_usd: float
    uncached_equivalent_usd: float
    latency_s: float
    ttft_s: float | None
    attempts: int
    model: str
    streamed: bool = False
    tag: str | None = None
    errors: list[str] = field(default_factory=list)
    early_closed: bool = False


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
            val = json.loads(m.group(1))
            if isinstance(val, dict):
                return val
        except json.JSONDecodeError:
            pass
    start, end = content.find("{"), content.rfind("}")
    if 0 <= start < end:
        try:
            val = json.loads(content[start : end + 1])
            if isinstance(val, dict):
                return val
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
        model: str | None = None,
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
        resolved_model = model or settings.savant_model or SAVANT_MODEL
        if resolved_model in FORBIDDEN_MODEL_ALIASES:
            raise SubQConfigError(f"refusing floating alias {resolved_model!r}; pin {SAVANT_MODEL!r}")
        self.model = resolved_model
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
        n: int | None = None,
        prompt_cache_key: str | None = None,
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
        if n is not None and not (1 <= int(n) <= SAVANT_MAX_N):
            raise SubQConfigError(f"n must be between 1 and {SAVANT_MAX_N}, got {n!r}")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max(int(max_tokens), MIN_MAX_TOKENS),
            "reasoning_effort": reasoning_effort,
        }
        if temperature is not None:
            payload["temperature"] = 1
        if n is not None and int(n) > 1:
            payload["n"] = int(n)
        if response_format is not None:
            if response_format.get("type") == "json_schema":
                assert_strict_schema(response_format["json_schema"]["schema"])
            payload["response_format"] = response_format
        if stream:
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
        if prompt_cache_key is None:
            auto_key = derive_prompt_cache_key(messages)
            if auto_key is not None:
                payload["prompt_cache_key"] = auto_key
        elif prompt_cache_key:
            payload["prompt_cache_key"] = prompt_cache_key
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
                   deadline_s: float | None = None,
                   cancel_event: threading.Event | None = None,
                   target_valid: int | None = None) -> tuple[dict[str, Any], float | None, bool]:
        """One HTTP attempt. Returns (completion_json, ttft_s, streamed)."""
        if cancel_event is not None and cancel_event.is_set():
            raise SavantDeadlineError("cancelled before request")
        if payload.get("stream"):
            return self._post_stream(payload, deadline_s, cancel_event=cancel_event, target_valid=target_valid)
        resp = self._http.post("/chat/completions", json=payload)
        if resp.status_code != 200:
            raise SubQHTTPError(resp.status_code, resp.text)
        return resp.json(), None, False

    def _post_stream(self, payload: dict[str, Any],
                     deadline_s: float | None = None,
                     cancel_event: threading.Event | None = None,
                     target_valid: int | None = None) -> tuple[dict[str, Any], float | None, bool]:
        """Streamed attempt supporting `n=1..8` indexed choices. With `deadline_s`, a call whose
        answer has not started by then is cut off (SavantDeadlineError) so the slot is freed."""
        t0 = time.perf_counter()
        content_map: dict[int, list[str]] = {}
        reasoning_map: dict[int, list[str]] = {}
        finish_map: dict[int, str | None] = {}
        kw: dict[str, Any] = {}
        if deadline_s:  # reasoning deltas are not always streamed: a silent socket must time out too
            kw["timeout"] = httpx.Timeout(deadline_s, connect=30.0)
        try:
            return self._read_stream(payload, deadline_s, kw, t0, content_map, reasoning_map,
                                     finish_map, cancel_event=cancel_event, target_valid=target_valid)
        except httpx.ReadTimeout:
            if deadline_s and not any(content_map.values()):
                raise SavantDeadlineError(f"no answer within {deadline_s:.0f}s (silent stream)") from None
            raise

    def _read_stream(self, payload: dict[str, Any], deadline_s: float | None, kw: dict[str, Any], t0: float,
                     content_map: dict[int, list[str]], reasoning_map: dict[int, list[str]],
                     finish_map: dict[int, str | None],
                     cancel_event: threading.Event | None = None,
                     target_valid: int | None = None) -> tuple[dict[str, Any], float | None, bool]:
        if cancel_event is not None and cancel_event.is_set():
            raise SavantDeadlineError("cancelled before stream")
        ttft: float | None = None
        usage: dict[str, Any] | None = None
        model = payload["model"]
        n_req = int(payload.get("n") or 1)
        want_early = (target_valid is not None and 1 <= int(target_valid) < n_req)
        target_reached_t: float | None = None
        early_closed = False
        with self._http.stream("POST", "/chat/completions", json=payload, **kw) as resp:
            if resp.status_code != 200:
                resp.read()
                raise SubQHTTPError(resp.status_code, resp.text)
            stream_done = threading.Event()
            if cancel_event is not None:
                # Close the underlying socket promptly if cancelled during a silent reasoning pause.
                def _watch_cancel() -> None:
                    while not stream_done.is_set():
                        if cancel_event.wait(0.2):
                            if not stream_done.is_set():
                                try:
                                    resp.close()
                                except Exception:
                                    pass
                            return

                threading.Thread(target=_watch_cancel, daemon=True).start()
            try:
                for line in resp.iter_lines():
                    now = time.perf_counter()
                    if cancel_event is not None and cancel_event.is_set():
                        raise SavantDeadlineError("cancelled by hedge winner")
                    if deadline_s and now - t0 > deadline_s:
                        stopped_ok = sum(
                            1 for idx, fr in finish_map.items()
                            if fr == "stop" and "".join(content_map.get(idx, ())).strip()
                        )
                        if n_req > 1 and stopped_ok >= 1:
                            early_closed = True
                            break
                        if not any(content_map.values()):
                            tot_r = sum(sum(map(len, ps)) for ps in reasoning_map.values())
                            raise SavantDeadlineError(
                                f"no answer within {deadline_s:.0f}s ({tot_r} reasoning chars)")
                    if want_early and target_reached_t is not None and now - target_reached_t >= 2.0:
                        early_closed = True
                        break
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
                    for ch in chunk.get("choices") or []:
                        idx = int(ch.get("index", 0) or 0)
                        delta = ch.get("delta") or {}
                        piece = delta.get("content")
                        rpiece = delta.get("reasoning") or delta.get("reasoning_content")
                        if (piece or rpiece) and ttft is None:
                            ttft = now - t0
                        if piece:
                            content_map.setdefault(idx, []).append(piece)
                        if rpiece:
                            reasoning_map.setdefault(idx, []).append(rpiece)
                        if ch.get("finish_reason"):
                            finish_map[idx] = ch["finish_reason"]
                    if want_early and target_reached_t is None and target_valid is not None:
                        stopped_ok = sum(
                            1 for idx, fr in finish_map.items()
                            if fr == "stop" and "".join(content_map.get(idx, ())).strip()
                        )
                        if stopped_ok >= int(target_valid):
                            target_reached_t = now
            except (httpx.ReadError, httpx.StreamClosed, httpx.RemoteProtocolError, ValueError, OSError):
                if cancel_event is not None and cancel_event.is_set():
                    raise SavantDeadlineError("cancelled by hedge winner") from None
                raise
            finally:
                stream_done.set()
        all_idx = sorted(set(content_map) | set(reasoning_map) | set(finish_map))
        if not all_idx:
            all_idx = [0]
        choices = [
            {
                "index": idx,
                "message": {
                    "role": "assistant",
                    "content": "".join(content_map.get(idx, ())) or None,
                    "reasoning": "".join(reasoning_map.get(idx, ())) or None,
                },
                "finish_reason": finish_map.get(idx),
            }
            for idx in all_idx
        ]
        out: dict[str, Any] = {"model": model, "choices": choices, "usage": usage or {}}
        if early_closed:
            out["_early_closed"] = True
        return (out, ttft, True)

    def _post_with_retry(self, payload: dict[str, Any], est_tokens: int = 0,
                         deadline_s: float | None = None,
                         cancel_event: threading.Event | None = None,
                         target_valid: int | None = None) -> tuple[dict[str, Any], float | None, bool, int, float]:
        """Returns (completion, ttft, streamed, attempts, start time of the successful attempt).

        The start time is returned, never stored on the client: one client is shared by many worker
        threads, and a shared attribute let a later call overwrite an earlier call's start time,
        which under-reported latency for every parallel call."""
        attempt = 0
        limit_waited = 0.0
        busy_waited = 0.0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise SavantDeadlineError("cancelled before attempt")
            attempt += 1
            try:
                # Acquire cross-process big-call flock BEFORE a per-process concurrency slot so
                # a blocked giant call never starves smaller calls waiting on `_concurrency`.
                with big_call_gate(est_tokens), self._concurrency:
                    attempt_t0 = time.perf_counter()
                    if deadline_s or cancel_event is not None or target_valid is not None:
                        data, ttft, streamed = self._post_once(
                            payload, deadline_s, cancel_event=cancel_event, target_valid=target_valid)
                    else:
                        data, ttft, streamed = self._post_once(payload)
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
                if is_model_busy_limit(e) and busy_waited < BUSY_LIMIT_MAX_WAIT_S:
                    # Transient model_rejected_request / slot-concurrency 429: wait out with jitter.
                    delay = 5.0 + self._rng.uniform(0.0, 10.0)
                    busy_waited += delay
                    attempt -= 1
                    self.ledger.record("savant_retry", status=429, reason="model_busy",
                                       waited_s=round(busy_waited, 1))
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
        max_empty_retries: int = 1,
        max_truncation_retries: int = 2,
        deadline_s: float | None = None,
        cancel_event: threading.Event | None = None,
        prompt_cache_key: str | None = None,
    ) -> SavantResult:
        """Run one completion with pacing, retries, truncation recovery and JSON parsing.

        `deadline_s` (streams the call): raise SavantDeadlineError if the answer has not started by then."""
        response_format = json_schema_format(*schema) if schema else None
        budget = max(int(max_tokens), MIN_MAX_TOKENS)
        effort = reasoning_effort
        est = est_input_tokens if est_input_tokens is not None else self.estimate_input_tokens(messages)
        use_stream = (stream or bool(deadline_s) or cancel_event is not None) and self._stream_supported is not False
        total_attempts = 0
        truncation_retries = 0
        empty_retries = 0
        parse_failures = 0
        acc_usage = SavantUsage()
        acc_cost = 0.0
        t_start = time.perf_counter()
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise SavantDeadlineError("cancelled before pacer")
            payload = self.build_payload(messages, response_format=response_format,
                                         reasoning_effort=effort, max_tokens=budget,
                                         stream=use_stream, prompt_cache_key=prompt_cache_key)
            handle, waited = self.pacer.acquire(est)
            t0 = time.perf_counter()
            try:
                if cancel_event is not None:
                    data, ttft, streamed, attempts, attempt_t0 = self._post_with_retry(
                        payload, est, deadline_s if use_stream else None, cancel_event=cancel_event)
                else:
                    data, ttft, streamed, attempts, attempt_t0 = self._post_with_retry(
                        payload, est, deadline_s if use_stream else None)
            except SavantDeadlineError as e:
                self.pacer.settle(handle, est)
                self.ledger.record("savant_cut_off", tag=tag, deadline_s=deadline_s, est_prompt_tokens=est,
                                   effort=effort, detail=str(e)[:120])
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
            acc_usage.prompt_tokens += usage.prompt_tokens
            acc_usage.cached_tokens += usage.cached_tokens
            acc_usage.completion_tokens += usage.completion_tokens
            acc_usage.reasoning_tokens += usage.reasoning_tokens
            acc_cost += cost
            self.ledger.record(
                "savant", model=data.get("model", self.model), tag=tag,
                prompt_tokens=usage.prompt_tokens, cached_tokens=usage.cached_tokens,
                completion_tokens=usage.completion_tokens, reasoning_tokens=usage.reasoning_tokens,
                cache_hit_pct=round(usage.cache_hit_pct, 3), latency_s=round(latency, 3),
                ttft_s=round(ttft, 3) if ttft is not None else None, cost_usd=round(cost, 8),
                finish_reason=finish, attempts=attempts, max_tokens=budget, effort=effort,
                pacer_wait_s=round(waited, 3) if waited else None,
                queue_wait_s=round(queue_wait, 3) if queue_wait > 0.5 else None,
            )
            has_content = content is not None and bool(str(content).strip())
            truncated = (not has_content) or finish == "length"
            if truncated:
                if not has_content:
                    # Reasoning spiral produced zero visible output: re-roll once at the SAME budget
                    # (downgrading high/max -> low) rather than blindly escalating to 96K tokens.
                    if empty_retries >= max_empty_retries:
                        raise SavantTruncatedError(
                            f"empty output (finish_reason={finish}) at max_tokens={budget}")
                    empty_retries += 1
                    truncation_retries += 1
                    if effort != "low":
                        effort = "low"
                    continue
                if truncation_retries >= max_truncation_retries or budget >= MAX_TRUNCATION_RETRY_TOKENS:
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
                content=content, parsed=parsed, finish_reason=finish, usage=acc_usage,
                latency_s=time.perf_counter() - t_start if (truncation_retries or parse_failures) else latency,
                ttft_s=ttft, cost_usd=acc_cost,
                uncached_equivalent_usd=savant_uncached_equivalent_usd(acc_usage.prompt_tokens,
                                                                       acc_usage.completion_tokens),
                reasoning_chars=len(reasoning), attempts=total_attempts, max_tokens_used=budget,
                model=data.get("model", self.model), streamed=streamed, tag=tag,
                extra={"truncation_retries": truncation_retries, "empty_retries": empty_retries,
                       "parse_failures": parse_failures, "effort_used": effort},
            )

    def complete_many(
        self,
        messages: list[dict[str, Any]],
        *,
        n: int = 3,
        schema: tuple[str, dict[str, Any]] | None = None,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        stream: bool = True,
        est_input_tokens: int | None = None,
        tag: str | None = None,
        deadline_s: float | None = None,
        cancel_event: threading.Event | None = None,
        prompt_cache_key: str | None = None,
        target_valid: int | None = None,
    ) -> SavantManyResult:
        """Draw `n` (1..8) independent choices in ONE request (1 concurrency slot, 1x prompt_tokens).

        Returns a `SavantManyResult` with total request usage/cost attached once at the top level
        (individual `SavantResult` items carry zeroed usage/cost so callers never double-count)."""
        n_int = int(n)
        if not (1 <= n_int <= SAVANT_MAX_N):
            raise SubQConfigError(f"n must be between 1 and {SAVANT_MAX_N}, got {n!r}")
        response_format = json_schema_format(*schema) if schema else None
        budget = max(int(max_tokens), MIN_MAX_TOKENS)
        est = est_input_tokens if est_input_tokens is not None else self.estimate_input_tokens(messages)
        use_stream = (stream or bool(deadline_s) or cancel_event is not None or target_valid is not None) and self._stream_supported is not False
        if cancel_event is not None and cancel_event.is_set():
            raise SavantDeadlineError("cancelled before pacer")
        payload = self.build_payload(messages, response_format=response_format,
                                     reasoning_effort=reasoning_effort, max_tokens=budget,
                                     stream=use_stream, n=n_int, prompt_cache_key=prompt_cache_key)
        handle, waited = self.pacer.acquire(est)
        t0 = time.perf_counter()
        try:
            data, ttft, streamed, attempts, attempt_t0 = self._post_with_retry(
                payload, est, deadline_s if use_stream else None,
                cancel_event=cancel_event, target_valid=target_valid if use_stream else None)
        except SavantDeadlineError as e:
            self.pacer.settle(handle, est)
            self.ledger.record("savant_cut_off", tag=tag, deadline_s=deadline_s, est_prompt_tokens=est,
                               effort=reasoning_effort, n=n_int, detail=str(e)[:120])
            raise
        except Exception:
            self.pacer.settle(handle, est)
            raise
        latency = time.perf_counter() - attempt_t0
        queue_wait = attempt_t0 - t0
        early_closed = bool(data.get("_early_closed"))
        usage = SavantUsage.from_api(data.get("usage"))
        if usage.prompt_tokens == 0 and (
            early_closed or any((ch.get("message") or {}).get("content") for ch in (data.get("choices") or []))
        ):
            usage.prompt_tokens = est
            tot_chars = sum(
                len((ch.get("message") or {}).get("content") or "") + len((ch.get("message") or {}).get("reasoning") or "")
                for ch in (data.get("choices") or [])
            )
            usage.completion_tokens = max(usage.completion_tokens, tot_chars // 4)
        self.pacer.settle(handle, usage.prompt_tokens or est)
        cost = savant_cost_usd(usage.prompt_tokens, usage.cached_tokens, usage.completion_tokens)
        uncached_eq = savant_uncached_equivalent_usd(usage.prompt_tokens, usage.completion_tokens)
        model_name = data.get("model", self.model)
        results: list[SavantResult] = []
        errors: list[str] = []
        raw_choices = sorted((data.get("choices") or []), key=lambda c: int(c.get("index", 0) or 0))
        for ch in raw_choices:
            idx = int(ch.get("index", len(results)) or 0)
            msg = ch.get("message") or {}
            content = msg.get("content")
            finish = ch.get("finish_reason")
            reasoning = msg.get("reasoning") or ""
            parsed = None
            has_content = content is not None and bool(str(content).strip())
            if has_content and finish != "length" and response_format is not None:
                try:
                    parsed = parse_json_content(content)
                except SavantParseError as pe:
                    errors.append(f"c{idx}: parse error: {str(pe)[:100]}")
            elif not has_content:
                errors.append(f"c{idx}: empty output (finish_reason={finish})")
            elif finish == "length":
                errors.append(f"c{idx}: truncated (finish_reason=length)")
            results.append(SavantResult(
                content=content, parsed=parsed, finish_reason=finish, usage=SavantUsage(),
                latency_s=latency, ttft_s=ttft, cost_usd=0.0, uncached_equivalent_usd=0.0,
                reasoning_chars=len(reasoning), attempts=attempts, max_tokens_used=budget,
                model=model_name, streamed=streamed, tag=tag, extra={"choice_index": idx, "n": n_int},
            ))
        self.ledger.record(
            "savant", model=model_name, tag=tag, n=n_int,
            valid_choices=sum(1 for r in results if (r.parsed is not None if response_format else bool(r.content))),
            prompt_tokens=usage.prompt_tokens, cached_tokens=usage.cached_tokens,
            completion_tokens=usage.completion_tokens, reasoning_tokens=usage.reasoning_tokens,
            cache_hit_pct=round(usage.cache_hit_pct, 3), latency_s=round(latency, 3),
            ttft_s=round(ttft, 3) if ttft is not None else None, cost_usd=round(cost, 8),
            attempts=attempts, max_tokens=budget, effort=reasoning_effort,
            early_closed=early_closed or None,
            pacer_wait_s=round(waited, 3) if waited else None,
            queue_wait_s=round(queue_wait, 3) if queue_wait > 0.5 else None,
        )
        return SavantManyResult(
            results=results, usage=usage, cost_usd=cost, uncached_equivalent_usd=uncached_eq,
            latency_s=latency, ttft_s=ttft, attempts=attempts, model=model_name,
            streamed=streamed, tag=tag, errors=errors, early_closed=early_closed,
        )

    def hedged_complete(
        self,
        messages: list[dict[str, Any]],
        *,
        hedge_after_s: float = 30.0,
        deadline_s: float = 110.0,
        **kwargs: Any,
    ) -> SavantResult:
        """Fire one streamed completion; if still running after `hedge_after_s`, launch a backup in parallel.

        Returns the first successful result and cancels the losing stream via `cancel_event` so its
        concurrency slot is released promptly. Raises the last error if both attempts fail.
        """
        ext_cancel: threading.Event | None = kwargs.pop("cancel_event", None)
        kwargs.pop("deadline_s", None)
        kwargs.pop("stream", None)
        cancel = threading.Event()
        hedge_done = threading.Event()
        if ext_cancel is not None:
            if ext_cancel.is_set():
                raise SavantDeadlineError("cancelled before hedge")

            def _forward_cancel() -> None:
                while not hedge_done.is_set():
                    if ext_cancel.wait(0.1):
                        cancel.set()
                        return

            threading.Thread(target=_forward_cancel, daemon=True).start()

        t0 = time.perf_counter()

        def _one(dl: float) -> SavantResult:
            return self.complete(messages, deadline_s=dl, stream=True, cancel_event=cancel, **kwargs)

        def _is_non_retryable(err: BaseException) -> bool:
            if isinstance(err, SubQConfigError):
                return True
            return isinstance(err, SubQHTTPError) and err.status in NON_RETRYABLE_STATUS

        ex = ThreadPoolExecutor(max_workers=2)
        last_err: BaseException | None = None
        try:
            f1 = ex.submit(_one, deadline_s)
            done, _ = wait({f1}, timeout=max(0.05, hedge_after_s), return_when=FIRST_COMPLETED)
            if done:
                try:
                    return f1.result()
                except BaseException as e:
                    if _is_non_retryable(e) or cancel.is_set():
                        raise
                    last_err = e
            if cancel.is_set():
                raise SavantDeadlineError("cancelled before hedge backup")
            rem_dl = max(15.0, deadline_s - (time.perf_counter() - t0))
            f2 = ex.submit(_one, rem_dl)
            pending = {f1, f2} - done
            while pending:
                finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                for fut in finished:
                    try:
                        res = fut.result()
                        cancel.set()
                        return res
                    except BaseException as e:
                        last_err = e
            cancel.set()
            if last_err is not None:
                raise last_err
            raise SavantDeadlineError(f"hedged completion failed without result (deadline {deadline_s:.0f}s)")
        finally:
            cancel.set()
            hedge_done.set()
            ex.shutdown(wait=False, cancel_futures=True)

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
