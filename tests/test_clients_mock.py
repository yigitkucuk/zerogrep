from __future__ import annotations

import json

import httpx
import pytest
from conftest import Recorder, chat_completion

from zerogrep.clients.savant import (
    SavantClient,
    SavantDeadlineError,
    SavantManyResult,
    SavantTruncatedError,
    SavantUsage,
    SubQConfigError,
    SubQHTTPError,
    TPMPacer,
    assert_strict_schema,
    backoff_delay,
    derive_prompt_cache_key,
    json_schema_format,
)
from zerogrep.clients.snap import ChoiceAnswer, NoulAnswer, ScoreAnswer, SnapClient, choice, noul, score
from zerogrep.config import MIN_MAX_TOKENS, savant_cost_usd
from zerogrep.tokens import fit_marginal_slope
from zerogrep.tools.schemas import LOCALIZATION_SCHEMA, SCHEMAS, VerifiedFinding
from zerogrep.verify.adjudicator import Adjudicator, extract_literal
from zerogrep.verify.grounding import CitationStatus, VerifiedCitation

SCHEMA = ("t", {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"],
                "additionalProperties": False})


def savant(settings, rec, sleeps=None, **kw) -> SavantClient:
    return SavantClient(settings, transport=httpx.MockTransport(rec), sleep=(sleeps.append if sleeps is not None
                                                                              else lambda s: None), **kw)


def snap(settings, rec, sleeps=None) -> SnapClient:
    return SnapClient(settings, transport=httpx.MockTransport(rec),
                      sleep=(sleeps.append if sleeps is not None else lambda s: None))


# ------------------------------------------------------------------ Savant parameter rules
def test_payload_enforces_savant_contract(settings) -> None:
    c = savant(settings, Recorder([]))
    with pytest.raises(SubQConfigError):
        c.build_payload([], temperature=0.2)
    assert c.build_payload([], temperature=1)["temperature"] == 1
    assert "temperature" not in c.build_payload([])
    with pytest.raises(SubQConfigError):
        c.build_payload([], reasoning_effort="none")
    for eff in ("low", "high", "max"):
        assert c.build_payload([], reasoning_effort=eff)["reasoning_effort"] == eff
    p = c.build_payload([], max_tokens=1000)
    assert p["max_tokens"] == MIN_MAX_TOKENS >= 16_000 and "max_completion_tokens" not in p
    for bad in ("logprobs", "top_logprobs", "logit_bias", "functions", "function_call", "web_search_options",
                "max_completion_tokens"):
        with pytest.raises(SubQConfigError):
            c.build_payload([], **{bad: True})
    assert c.build_payload([])["model"] == "subq-savant-1.4"
    with pytest.raises(SubQConfigError):
        SavantClient(settings, model="subq-savant-latest")


def test_strict_schema_validation() -> None:
    with pytest.raises(SubQConfigError):
        assert_strict_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]})
    with pytest.raises(SubQConfigError):
        assert_strict_schema({"type": "object", "properties": {"a": {"type": "string"}}, "required": [],
                              "additionalProperties": False})
    with pytest.raises(SubQConfigError):
        assert_strict_schema({"type": "object", "properties": {"d": {"type": "string", "format": "date-time"}},
                              "required": ["d"], "additionalProperties": False})
    for name, schema in [*SCHEMAS.values(), ("loc", LOCALIZATION_SCHEMA)]:
        rf = json_schema_format(name, schema)
        assert rf["json_schema"]["strict"] is True


# ------------------------------------------------------------------ Savant behaviour
def test_complete_parses_usage_cost_and_json(settings) -> None:
    rec = Recorder([(200, chat_completion('{"a": "x"}', prompt_tokens=2_000_000, cached=1_980_000,
                                          completion=4000, reasoning=3000))])
    res = savant(settings, rec).complete([{"role": "user", "content": "hi"}], schema=SCHEMA,
                                         reasoning_effort="low", max_tokens=20000)
    body = rec.bodies[0]
    assert body["response_format"]["type"] == "json_schema" and body["reasoning_effort"] == "low"
    assert body["max_tokens"] == 20000 and "temperature" not in body
    assert res.parsed == {"a": "x"} and res.usage.reasoning_tokens == 3000
    assert round(res.cache_hit_pct, 2) == 99.0
    expected = (20_000 * 0.10 + 1_980_000 * 0.01 + 4000 * 0.50) / 1e6
    assert res.cost_usd == pytest.approx(expected) == pytest.approx(savant_cost_usd(2_000_000, 1_980_000, 4000))
    assert res.uncached_equivalent_usd > res.cost_usd


def test_missing_cached_tokens_is_zero() -> None:
    u = SavantUsage.from_api({"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": None})
    assert u.cached_tokens == 0 and u.cache_hit_pct == 0.0
    assert SavantUsage.from_api(None).prompt_tokens == 0


def test_retries_429_and_529_but_not_400(settings) -> None:
    sleeps: list[float] = []
    rec = Recorder([(429, "rate"), (529, {"error": {"type": "overloaded_error"}}), (503, "x"),
                    (200, chat_completion('{"a": "ok"}'))])
    res = savant(settings, rec, sleeps).complete([{"role": "user", "content": "x"}], schema=SCHEMA)
    assert res.parsed == {"a": "ok"} and res.attempts == 4 and len(sleeps) == 3
    assert all(0 < s <= 90 for s in sleeps)
    rec2 = Recorder([(400, "unsupported_value"), (200, chat_completion("{}"))])
    with pytest.raises(SubQHTTPError) as ei:
        savant(settings, rec2).complete([{"role": "user", "content": "x"}])
    assert ei.value.status == 400 and len(rec2.requests) == 1


def test_gives_up_after_max_retries(settings) -> None:
    rec = Recorder(lambda req: httpx.Response(429, text="slow down"))
    with pytest.raises(SubQHTTPError):
        savant(settings, rec).complete([{"role": "user", "content": "x"}])
    assert len(rec.requests) == 7  # 1 + 6 retries


def test_truncation_retries_with_larger_budget(settings) -> None:
    # Partial non-empty output escalates max_tokens by 1.5x.
    rec = Recorder([(200, chat_completion('{"a": "part', finish="length")),
                    (200, chat_completion('{"a": "done"}'))])
    res = savant(settings, rec).complete([{"role": "user", "content": "x"}], schema=SCHEMA, max_tokens=24000)
    assert [b["max_tokens"] for b in rec.bodies] == [24000, 36000]
    assert res.parsed == {"a": "done"} and res.extra["truncation_retries"] == 1
    # Zero-content reasoning spiral does NOT escalate max_tokens and downgrades high -> low.
    rec_empty = Recorder([(200, chat_completion(None, finish="length")),
                          (200, chat_completion('{"a": "ok"}'))])
    res_e = savant(settings, rec_empty).complete(
        [{"role": "user", "content": "x"}], schema=SCHEMA, reasoning_effort="high", max_tokens=24000
    )
    assert [b["max_tokens"] for b in rec_empty.bodies] == [24000, 24000]
    assert [b["reasoning_effort"] for b in rec_empty.bodies] == ["high", "low"]
    assert res_e.parsed == {"a": "ok"} and res_e.extra["empty_retries"] == 1
    rec2 = Recorder(lambda req: httpx.Response(200, json=chat_completion(None, finish="length")))
    with pytest.raises(SavantTruncatedError):
        savant(settings, rec2).complete([{"role": "user", "content": "x"}])
    assert len(rec2.requests) == 2  # initial + at most 1 zero-content retry


def test_prompt_cache_key_derivation_and_override(settings) -> None:
    c = savant(settings, Recorder([]))
    assert derive_prompt_cache_key([{"role": "user", "content": "short"}]) is None
    big = "x" * 3000
    m1 = [{"role": "system", "content": "sys"}, {"role": "user", "content": big}, {"role": "user", "content": "q1"}]
    m2 = [{"role": "system", "content": "sys"}, {"role": "user", "content": big}, {"role": "user", "content": "q2"}]
    k1 = c.build_payload(m1)["prompt_cache_key"]
    k2 = c.build_payload(m2)["prompt_cache_key"]
    assert k1.startswith("zg:") and k1 == k2
    assert c.build_payload(m1, prompt_cache_key="custom")["prompt_cache_key"] == "custom"
    assert "prompt_cache_key" not in c.build_payload(m1, prompt_cache_key="")


def test_complete_many_interleaved_sse_and_usage(settings) -> None:
    chunks = [
        {"choices": [{"index": 0, "delta": {"reasoning": "r0"}}]},
        {"choices": [{"index": 1, "delta": {"content": '{"a": "one"}'}, "finish_reason": "stop"}]},
        {"choices": [{"index": 0, "delta": {"content": '{"a": "zero"}'}, "finish_reason": "stop"}]},
        {"choices": [{"index": 2, "delta": {"content": ""}, "finish_reason": "length"}]},
        {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 60,
                                  "prompt_tokens_details": {"cached_tokens": 800}}},
    ]
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    rec = Recorder([httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})])
    many = savant(settings, rec).complete_many(
        [{"role": "user", "content": "x"}], n=3, schema=SCHEMA, reasoning_effort="low"
    )
    assert isinstance(many, SavantManyResult)
    assert rec.bodies[0]["n"] == 3 and len(rec.requests) == 1
    assert [r.parsed for r in many.results] == [{"a": "zero"}, {"a": "one"}, None]
    assert len(many.errors) == 1 and "c2" in many.errors[0]
    assert many.usage.prompt_tokens == 1000 and many.usage.cached_tokens == 800
    assert many.cost_usd > 0 and all(r.cost_usd == 0.0 and r.usage.prompt_tokens == 0 for r in many.results)
    with pytest.raises(SubQConfigError):
        savant(settings, Recorder([])).complete_many([{"role": "user", "content": "x"}], n=9)


def test_hedged_complete_cancel_and_non_retryable(settings) -> None:
    import threading

    ext = threading.Event()
    ext.set()
    rec = Recorder([(200, chat_completion('{"a": "ok"}'))])
    with pytest.raises(SavantDeadlineError):
        savant(settings, rec).hedged_complete([{"role": "user", "content": "x"}], cancel_event=ext)
    assert len(rec.requests) == 0

    rec_400 = Recorder([(400, "bad_request"), (200, chat_completion('{"a": "ok"}'))])
    with pytest.raises(SubQHTTPError) as ei:
        savant(settings, rec_400).hedged_complete([{"role": "user", "content": "x"}], hedge_after_s=1.0)
    assert ei.value.status == 400 and len(rec_400.requests) == 1


def test_model_busy_429_waits_without_burning_attempts(settings) -> None:
    sleeps: list[float] = []
    # 8 consecutive model_rejected_request 429s (> RETRY_MAX_ATTEMPTS=6) then 200 -> still succeeds!
    seq = [(429, '{"error":{"code":"model_rejected_request"}}')] * 8 + [(200, chat_completion('{"a": "ok"}'))]
    rec = Recorder(seq)
    res = savant(settings, rec, sleeps).complete([{"role": "user", "content": "x"}], schema=SCHEMA)
    assert res.parsed == {"a": "ok"} and len(sleeps) == 8


def test_streaming_ttft_and_fallback(settings) -> None:
    chunks = [
        {"choices": [{"delta": {"reasoning": "thinking"}}]},
        {"choices": [{"delta": {"content": '{"a": '}}]},
        {"choices": [{"delta": {"content": '"s"}'}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 9,
                                  "prompt_tokens_details": {"cached_tokens": 400}}},
    ]
    sse = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    rec = Recorder([httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})])
    res = savant(settings, rec).complete([{"role": "user", "content": "x"}], schema=SCHEMA, stream=True)
    assert rec.bodies[0]["stream"] is True and rec.bodies[0]["stream_options"] == {"include_usage": True}
    assert res.streamed and res.ttft_s is not None and res.parsed == {"a": "s"}
    assert res.usage.cached_tokens == 400 and res.reasoning_chars == len("thinking")
    rec2 = Recorder([(400, "stream is not supported"), (200, chat_completion('{"a": "plain"}'))])
    c2 = savant(settings, rec2)
    res2 = c2.complete([{"role": "user", "content": "x"}], schema=SCHEMA, stream=True)
    assert res2.parsed == {"a": "plain"} and not res2.streamed and "stream" not in rec2.bodies[1]


def test_tpm_pacer_sliding_window() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        now[0] += s

    p = TPMPacer(4_200_000, window_s=65, clock=lambda: now[0], sleep=sleep)
    p.acquire(2_500_000)
    now[0] = 10
    _, waited = p.acquire(2_500_000)  # would exceed 4.2M within 65 s -> waits ~55 s
    assert waited == pytest.approx(55, abs=0.1) and p.in_window() == 2_500_000
    h, waited2 = p.acquire(10_000_000)  # oversize request only waits for an empty window
    assert waited2 > 0
    p.settle(h, 123)
    assert p.in_window() == 123


def test_backoff_bounds() -> None:
    import random

    rng = random.Random(0)
    assert all(2 <= backoff_delay(0, rng=rng) <= 4 for _ in range(20))
    assert all(backoff_delay(10, rng=rng) <= 90 for _ in range(20))


def test_calibration_slope() -> None:
    assert fit_marginal_slope(500, 560, 8000, 8660) == pytest.approx((8660 - 560) / 7500)
    with pytest.raises(ValueError):
        fit_marginal_slope(500, 500, 400, 600)


# ------------------------------------------------------------------ Snap
SNAP_RESPONSE = {
    "model": "subq-snap-1.3",
    "answers": {
        "is_relevant": {"type": "noul", "noul": 0.91},
        "route": {"type": "choice", "choice": "savant_ram", "probabilities": {"local_rg": 0.08, "savant_ram": 0.92},
                  "confidence": 0.89},
        "severity": {"type": "score", "score": 2.41, "legend": {"0": "Low", "1": "Medium", "2": "High",
                                                                "3": "Critical"},
                     "probabilities": {"0": 0.02, "1": 0.12, "2": 0.41, "3": 0.45}, "confidence": 0.74},
    },
    "usage": {"input_tokens": 477, "output_tokens": 0},
}


def test_snap_parses_all_answer_types(settings) -> None:
    rec = Recorder([(200, SNAP_RESPONSE)])
    qs = {"is_relevant": noul("i", "t", "f"), "route": choice("i", {"local_rg": "a", "savant_ram": "b"}),
          "severity": score("i", ["Low", "Medium", "High", "Critical"])}
    resp = snap(settings, rec).decide("state", qs)
    body = rec.bodies[0]
    assert rec.requests[0].url.path.endswith("/systemone") and body["model"] == "subq-snap-1.3"
    assert body["questions"]["route"]["criteria"] == {"local_rg": "a", "savant_ram": "b"}
    a = resp.answers
    assert isinstance(a["is_relevant"], NoulAnswer) and a["is_relevant"].noul == 0.91
    assert isinstance(a["route"], ChoiceAnswer) and a["route"].choice == "savant_ram"
    assert isinstance(a["severity"], ScoreAnswer) and a["severity"].label == "High"
    assert resp.cost_usd == pytest.approx(477 * 0.04 / 1e6)


def test_snap_retry_policy(settings) -> None:
    rec = Recorder([(422, "bad schema")])
    with pytest.raises(SubQHTTPError):
        snap(settings, rec).decide("s", {"q": noul("i", "t", "f")})
    assert len(rec.requests) == 1
    rec2 = Recorder([(503, "busy"), (529, "overloaded"),
                     (200, {"answers": {"q": {"type": "noul", "noul": 0.3}}, "usage": {"input_tokens": 5}})])
    sleeps: list[float] = []
    assert snap(settings, rec2, sleeps).decide("s", {"q": noul("i", "t", "f")}).noul("q") == 0.3
    assert len(sleeps) == 2


def test_snap_batches_over_256_questions(settings) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        qs = json.loads(req.content)["questions"]
        assert len(qs) <= 256
        return httpx.Response(200, json={"answers": {k: {"type": "noul", "noul": 0.5} for k in qs},
                                         "usage": {"input_tokens": 10}})

    rec = Recorder(handler)
    resp = snap(settings, rec).decide("s", {f"q{i}": noul("i", "t", "f") for i in range(300)})
    assert len(rec.requests) == 2 and len(resp.answers) == 300 and resp.calls == 2


# ------------------------------------------------------------------ Gate 2 logic
def _finding(i: int) -> VerifiedFinding:
    c = VerifiedCitation(file="a.py", start_line=1, end_line=2, quote="x", status=CitationStatus.EXACT)
    return VerifiedFinding(kind="edit_target", claim=f"claim {i}", citations=[c])


def test_adjudicator_filters_and_abstains(settings) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        qs = json.loads(req.content)["questions"]
        ans = {}
        for k in qs:
            if k == "rel_1":
                ans[k] = {"type": "noul", "noul": 0.2}
            elif k == "sufficient_evidence":
                ans[k] = {"type": "noul", "noul": 0.9}
            elif k.startswith("sev_"):
                ans[k] = {"type": "score", "score": 3.0, "legend": {"3": "Critical"}, "probabilities": {}}
            else:
                ans[k] = {"type": "noul", "noul": 0.8}
        return httpx.Response(200, json={"answers": ans, "usage": {"input_tokens": 100}})

    adj = Adjudicator(snap(settings, Recorder(handler)))
    out = adj.adjudicate_findings("task", [_finding(0), _finding(1), _finding(2)], "check_invariants",
                                  score_severity=True)
    assert [f.claim for f in out.kept] == ["claim 0", "claim 2"] and len(out.dropped) == 1
    assert out.kept[0].severity == "Critical" and out.kept[0].relevance == 0.8
    assert not out.abstain and out.info.adjudicated

    # Grounded non-abstention: strong kept finding (rel >= 0.70) overrides a false-low sufficient_evidence,
    # while recording sufficient_evidence truthfully in Adjudication.
    grounded_low_suff = Recorder(lambda req: httpx.Response(200, json={"answers": {
        k: {"type": "noul", "noul": 0.01 if k == "sufficient_evidence" else 0.85}
        for k in json.loads(req.content)["questions"]}, "usage": {}}))
    out_grounded = Adjudicator(snap(settings, grounded_low_suff)).adjudicate_findings("task", [_finding(0)])
    assert not out_grounded.abstain and out_grounded.info.sufficient_evidence == 0.01

    # Grounded non-abstention: >= 2 findings with rel >= 0.60 and sup >= 0.60 also prevents false abstention.
    two_strong = Recorder(lambda req: httpx.Response(200, json={"answers": {
        k: {"type": "noul", "noul": 0.05 if k == "sufficient_evidence" else 0.65}
        for k in json.loads(req.content)["questions"]}, "usage": {}}))
    out_two = Adjudicator(snap(settings, two_strong)).adjudicate_findings("task", [_finding(0), _finding(1)])
    assert not out_two.abstain and out_two.info.sufficient_evidence == 0.05

    # True abstention: weak single finding (rel < 0.70, strong < 2) + sufficient_evidence < 0.40 abstains.
    weak_low = Recorder(lambda req: httpx.Response(200, json={"answers": {
        k: {"type": "noul", "noul": 0.1 if k == "sufficient_evidence" else 0.55}
        for k in json.loads(req.content)["questions"]}, "usage": {}}))
    out_weak = Adjudicator(snap(settings, weak_low)).adjudicate_findings("task", [_finding(0)])
    assert out_weak.abstain and "sufficient_evidence" in out_weak.abstain_reason
    assert out_weak.info.sufficient_evidence == 0.1

    # True abstention: out-of-scope Pillar 2 control queries (0 grounded findings or low-rel tangential hits).
    from benchmarks.pillar2_pr_localization import CONTROLS

    for _cid, prompt in CONTROLS:
        ctl_rec = Recorder(lambda req: httpx.Response(200, json={"answers": {
            k: {"type": "noul", "noul": 0.001 if k == "sufficient_evidence" else 0.15}
            for k in json.loads(req.content)["questions"]}, "usage": {}}))
        out_ctl = Adjudicator(snap(settings, ctl_rec)).adjudicate_findings(prompt, [_finding(0)])
        assert out_ctl.abstain and len(out_ctl.kept) == 0 and out_ctl.info.sufficient_evidence == 0.001
        ctl_empty = Recorder(lambda req: httpx.Response(200, json={"answers": {
            "sufficient_evidence": {"type": "noul", "noul": 0.001}}, "usage": {}}))
        assert Adjudicator(snap(settings, ctl_empty)).adjudicate_findings(prompt, []).abstain

    passthrough = Adjudicator(None).adjudicate_findings("t", [_finding(0)])
    assert len(passthrough.kept) == 1 and not passthrough.info.adjudicated


def test_router_confidence_gate(settings) -> None:
    def make(choice_: str, conf: float):
        return Recorder(lambda req: httpx.Response(200, json={"answers": {
            "route": {"type": "choice", "choice": choice_, "probabilities": {choice_: conf}, "confidence": conf},
            "primitive": {"type": "choice", "choice": "surgical_brief", "probabilities": {"surgical_brief": 0.9}, "confidence": 0.9},
        }}))

    assert Adjudicator(snap(settings, make("local_rg", 0.93))).route_query("where is `slugify`").route == "local_rg"
    # exact search is free and checks itself, so it only has to be the likeliest route ...
    r = Adjudicator(snap(settings, make("local_rg", 0.6))).route_query("where could x be")
    assert r.route == "local_rg" and r.fallback in ("locate", "sweep", "savant_ram")
    # ... below that, the likeliest model-backed route takes over instead of the most expensive one
    low = Recorder(lambda req: httpx.Response(200, json={"answers": {
        "route": {"type": "choice", "choice": "local_rg", "confidence": 0.4,
                  "probabilities": {"local_rg": 0.4, "locate": 0.35, "sweep": 0.2, "savant_ram": 0.05}},
        "primitive": {"type": "choice", "choice": "surgical_brief", "probabilities": {"surgical_brief": 0.9}, "confidence": 0.9},
    }}))
    r = Adjudicator(snap(settings, low)).route_query("where could x be")
    assert r.route == "locate" and "took locate" in r.reason
    assert Adjudicator(None).route_query("where could x be").route == "savant_ram"
    # a query that is nothing but one name never needs a model
    silent = Recorder([])
    r = Adjudicator(snap(settings, silent)).route_query("`slugify`")
    assert r.route == "local_rg" and not r.used_snap and r.fallback == "locate" and silent.requests == []


def test_extract_literal() -> None:
    assert extract_literal("Where is `RequestValidationError` defined?") == "RequestValidationError"
    assert extract_literal("fix typo in 'recieve_body'") == "recieve_body"
    assert extract_literal("where is get_openapi_schema used") == "get_openapi_schema"


def test_extract_literal_ignores_apostrophes_and_sentence_punctuation() -> None:
    # the apostrophes of two contractions used to open and close a "quoted literal"
    assert extract_literal("Where's the handler that doesn't validate parse_config?") == "parse_config"
    assert extract_literal("Find parse_config.") == "parse_config"  # the full stop is the sentence's
    assert extract_literal("parse_config.") == "parse_config"
    assert extract_literal("where is e.g. the retry logic in http_client.send") == "http_client.send"
    assert extract_literal('where is "max_retries" set') == "max_retries"  # real quotes still count
    assert extract_literal("the log says 'connection reset by peer'") == "connection reset by peer"
    assert extract_literal("see the block below\n```yaml\nuser: admin\n```\nwhere is load_config") == "load_config"
    assert extract_literal("where is ``RequestValidationError`` raised") == "RequestValidationError"  # reST spans
    assert extract_literal(r"the validator uses r'^[\w.@+-]+$' as its regex") == r"^[\w.@+-]+$"  # a raw-string prefix


def test_a_malformed_router_reply_falls_back_instead_of_raising(settings) -> None:
    # no answer at all: the Snap client rejects the reply, and the router treats that like any other failure
    empty = Recorder(lambda req: httpx.Response(200, json={"answers": {}}))
    r = Adjudicator(snap(settings, empty)).route_query("add a retry option")
    assert r.route == "savant_ram" and "router" in r.reason
    # an answer of the wrong kind for a choice question
    wrong = Recorder(lambda req: httpx.Response(200, json={"answers": {"route": {"type": "noul", "noul": 0.7}}}))
    r = Adjudicator(snap(settings, wrong)).route_query("add a retry option")
    assert r.route == "savant_ram" and "router" in r.reason


def test_router_v02_routes_and_ast_grep_shortcut(settings, monkeypatch) -> None:
    from zerogrep.verify import adjudicator as adj

    def make(choice_: str):
        return Recorder(lambda req: httpx.Response(200, json={"answers": {
            "route": {"type": "choice", "choice": choice_, "probabilities": {choice_: 0.9}, "confidence": 0.9},
            "primitive": {"type": "choice", "choice": "surgical_brief", "probabilities": {"surgical_brief": 0.9}, "confidence": 0.9},
        }}))

    rec = make("sweep")
    assert Adjudicator(snap(settings, rec)).route_query("find every function that swallows exceptions").route == "sweep"
    criteria = json.loads(rec.requests[0].content)["questions"]["route"]["criteria"]
    assert set(criteria) == {"local_rg", "locate", "sweep", "savant_ram"}  # ast-grep is never a model decision
    assert Adjudicator(snap(settings, make("locate"))).route_query("add a retry option").route == "locate"
    assert Adjudicator(snap(settings, make("teleport"))).route_query("x").route == "savant_ram"

    # a query that carries an ast-grep pattern is routed without any model call - when ast-grep is installed
    assert adj.extract_pattern("find `isinstance($X, str)` calls") == "isinstance($X, str)"
    assert adj.extract_pattern("where is `slugify` defined?") is None
    monkeypatch.setattr(adj.shutil, "which", lambda name: "/usr/bin/ast-grep")
    silent = Recorder([])
    r = Adjudicator(snap(settings, silent)).route_query("find `isinstance($X, str)` calls")
    assert r.route == "ast_grep" and not r.used_snap and silent.requests == []
    monkeypatch.setattr(adj.shutil, "which", lambda name: None)
    assert Adjudicator(snap(settings, make("local_rg"))).route_query("find `isinstance($X, str)` calls").route == "local_rg"


def test_a_backticked_environment_variable_is_not_an_ast_grep_pattern():
    from zerogrep.verify.adjudicator import extract_pattern

    assert extract_pattern("all calls like `logger.debug($$$ARGS)`") == "logger.debug($$$ARGS)"
    assert extract_pattern("where do we write `except $E: pass`?") == "except $E: pass"
    assert extract_pattern("the path is long, but `$VIRTUAL_ENV` could be substituted") is None
    assert extract_pattern("use `$$$ARGS` here") is None  # matches everything: not a search
    assert extract_pattern("`$HOME` is unset, yet `os.environ[$KEY]` raises") == "os.environ[$KEY]"
    # shell, not patterns: a variable used as a directory, or a shell command
    assert extract_pattern("the config lives in `$HOME/.config/app`") is None
    assert extract_pattern("add it with `export PATH=$PATH:/opt/bin`") is None
    assert extract_pattern("`$PATH:$HOME/bin` is searched first") is None
    assert extract_pattern("every `open($PATH, $MODE)` call") == "open($PATH, $MODE)"  # $PATH as a metavariable
    # a fenced block is quoted output or config, never the pattern being asked for
    fenced = "decrypt fails:\n```yaml\nuser: !vault |\n  $ANSIBLE_VAULT;1.1;AES256\n  6162\n```\nwhat changed?"
    assert extract_pattern(fenced) is None
    assert extract_pattern(fenced + " see `vault.decrypt($DATA)`") == "vault.decrypt($DATA)"
    assert extract_pattern("find ``isinstance($X, str)`` calls") == "isinstance($X, str)"  # a reST code span
