"""SubQ in-flight input-token cap: waited out without spending the retry budget."""

from __future__ import annotations

import threading
import time

import pytest

from zerogrep.clients import savant
from zerogrep.clients.savant import SubQHTTPError, big_call_gate, is_concurrent_input_limit

LIMIT_BODY = '{"error":{"message":"Concurrent input tokens limit exceeded for model x"}}'


def test_concurrent_limit_is_recognised():
    assert is_concurrent_input_limit(SubQHTTPError(429, LIMIT_BODY))
    assert not is_concurrent_input_limit(SubQHTTPError(429, '{"error":"tokens per minute"}'))
    assert not is_concurrent_input_limit(SubQHTTPError(500, LIMIT_BODY))


def test_error_message_reports_real_attempts():
    e = SubQHTTPError(503, "busy").with_attempts(7)
    assert "after 7 attempt(s)" in str(e) and e.attempts == 7


def test_big_call_gate_serialises_only_big_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("ZEROGREP_LOCK_DIR", str(tmp_path))
    spans: list[tuple[float, float]] = []

    def big():
        with big_call_gate(2_000_000, threshold=1_000_000):
            t = time.perf_counter()
            time.sleep(0.15)
            spans.append((t, time.perf_counter()))

    threads = [threading.Thread(target=big) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    (a0, a1), (b0, b1) = sorted(spans)
    assert b0 >= a1 - 0.01                       # never overlapped
    with big_call_gate(10, threshold=1_000_000):  # small calls skip the lock entirely
        pass


@pytest.mark.parametrize("n_limit_hits", [3])
def test_limit_429_does_not_consume_retry_budget(monkeypatch, tmp_path, n_limit_hits):
    monkeypatch.setenv("ZEROGREP_LOCK_DIR", str(tmp_path))
    client = savant.SavantClient(api_key="test-key", sleep=lambda s: None)
    calls = {"n": 0}

    def fake_post(payload):
        calls["n"] += 1
        if calls["n"] <= n_limit_hits:
            raise SubQHTTPError(429, LIMIT_BODY)
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}, 0.1, True

    monkeypatch.setattr(client, "_post_once", fake_post)
    data, _, _, attempts, _ = client._post_with_retry({"stream": True}, est_tokens=10)
    assert calls["n"] == n_limit_hits + 1 and attempts == 1
