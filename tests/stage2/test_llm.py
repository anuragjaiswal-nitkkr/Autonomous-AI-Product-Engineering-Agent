"""LLM client tests. FakeLLM for the shared pipeline; GroqClient with a FAKE transport for
retry/fallback. Nothing here uses the network (see the no_network fixture)."""

import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from backend.core.faults import FaultInjector
from backend.core.llm import (
    FakeLLM,
    GroqClient,
    LLMError,
    LLMOutputInvalid,
    LLMUnavailable,
    estimate_cost_usd,
)
from tests.stage2.conftest import make_settings

MESSAGES = [{"role": "user", "content": "Classify: dashboard numbers are wrong"}]


class Classification(BaseModel):
    label: str
    confidence: float


VALID_JSON = '{"label": "bug", "confidence": 0.9}'


def _events(conn: sqlite3.Connection) -> list[str]:
    return [row["event_type"] for row in conn.execute("SELECT event_type FROM audit_logs ORDER BY id")]


class FakeTransport:
    """Stands in for the HTTP call. Plays back a list of (status, body) or exceptions."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float):
        self.requests.append(payload)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(text: str, model: str = "openai/gpt-oss-120b") -> tuple[int, dict[str, Any]]:
    return 200, {"model": model, "choices": [{"message": {"content": text}}],
                 "usage": {"prompt_tokens": 120, "completion_tokens": 30}}


# ---------------------------------------------------------------- FakeLLM + shared pipeline
def test_fake_llm_sequence_and_keys() -> None:
    llm = FakeLLM(responses=["first", "second"], by_key={"WhatsApp": "about whatsapp"})
    assert llm.chat(MESSAGES).text == "first"
    assert llm.chat([{"role": "user", "content": "WhatsApp is down"}]).text == "about whatsapp"
    assert llm.chat(MESSAGES).text == "second"
    with pytest.raises(LLMError, match="no scripted response"):
        llm.chat(MESSAGES)


def test_structured_output_is_parsed() -> None:
    result = FakeLLM(responses=[f"```json\n{VALID_JSON}\n```"]).chat(MESSAGES, schema=Classification)
    assert result.parsed == Classification(label="bug", confidence=0.9)


def test_invalid_json_gets_one_repair_retry(conn: sqlite3.Connection) -> None:
    llm = FakeLLM(responses=["sure! label is bug", VALID_JSON], conn=conn)
    result = llm.chat(MESSAGES, schema=Classification)

    assert result.parsed.label == "bug"
    assert len(llm.calls) == 2
    assert "Validation error" in llm.calls[1][-1]["content"]   # the error was fed back
    assert "llm_output_repaired" in _events(conn)


def test_invalid_json_twice_raises(conn: sqlite3.Connection) -> None:
    llm = FakeLLM(responses=["nope", '{"label": "bug"}'], conn=conn)  # 2nd misses 'confidence'
    with pytest.raises(LLMOutputInvalid):
        llm.chat(MESSAGES, schema=Classification)
    assert _events(conn) == ["llm_output_invalid", "llm_output_invalid", "llm_error"]


def test_injected_invalid_json_fault_is_repaired(conn: sqlite3.Connection) -> None:
    llm = FakeLLM(responses=[VALID_JSON, VALID_JSON], conn=conn, faults=FaultInjector("llm_invalid_json:1"))
    result = llm.chat(MESSAGES, schema=Classification)
    assert result.parsed.label == "bug"
    assert _events(conn)[:3] == ["fault_injected", "llm_output_invalid", "llm_output_repaired"]


def test_cache_hit_returns_from_cache(conn: sqlite3.Connection) -> None:
    llm = FakeLLM(responses=[VALID_JSON], conn=conn)
    first = llm.chat(MESSAGES, schema=Classification)
    second = llm.chat(MESSAGES, schema=Classification)

    assert first.from_cache is False and second.from_cache is True
    assert second.parsed == first.parsed
    assert second.tokens_in == 0 and second.est_cost_usd == 0.0
    assert len(llm.calls) == 1  # the model was asked only once


def test_every_call_is_audited_with_tokens_and_latency(conn: sqlite3.Connection) -> None:
    llm = FakeLLM(responses=["a", "b"], conn=conn, cache_enabled=False)
    llm.chat(MESSAGES)
    llm.chat(MESSAGES)
    rows = conn.execute("SELECT * FROM audit_logs WHERE event_type = 'llm_call'").fetchall()
    assert len(rows) == 2
    for row in rows:
        assert row["model"] == "fake-llm"
        assert row["tokens_in"] > 0 and row["tokens_out"] > 0
        assert row["latency_ms"] is not None and row["est_cost_usd"] is not None


# ---------------------------------------------------------------- GroqClient (fake transport)
def _groq(tmp_path: Path, conn: sqlite3.Connection, transport: FakeTransport, faults: str = "",
          **overrides: Any) -> tuple[GroqClient, list[float]]:
    sleeps: list[float] = []
    settings = make_settings(tmp_path, **overrides)
    client = GroqClient(settings, conn=conn, faults=FaultInjector(faults), transport=transport,
                        sleep=sleeps.append)
    return client, sleeps


def test_groq_success_reports_tokens_and_cost(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([ok(VALID_JSON)])
    client, _ = _groq(tmp_path, conn, transport)

    result = client.chat(MESSAGES, schema=Classification)

    assert result.model == "openai/gpt-oss-120b"
    assert (result.tokens_in, result.tokens_out) == (120, 30)
    assert result.est_cost_usd == estimate_cost_usd("openai/gpt-oss-120b", 120, 30) > 0
    assert transport.requests[0]["response_format"] == {"type": "json_object"}


def test_groq_retries_then_recovers(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([ok("hello")])
    client, sleeps = _groq(tmp_path, conn, transport, faults="llm_rate_limit:2")

    result = client.chat(MESSAGES)

    assert result.text == "hello" and result.model == "openai/gpt-oss-120b"
    assert sleeps == [0.5, 1.0]  # exponential backoff: base * 2^(attempt-1)
    assert _events(conn).count("llm_retry") == 2
    row = conn.execute("SELECT payload_json FROM audit_logs WHERE event_type = 'llm_recovered'").fetchone()
    assert '"recovered_by": "retry"' in row["payload_json"]


def test_groq_falls_back_after_primary_exhausted(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([ok("from fallback", model="openai/gpt-oss-20b")])
    client, _ = _groq(tmp_path, conn, transport, faults="llm_timeout:3")  # 1 try + 2 retries on primary

    result = client.chat(MESSAGES)

    assert result.model == "openai/gpt-oss-20b"
    assert transport.requests[0]["model"] == "openai/gpt-oss-20b"
    assert "llm_fallback" in _events(conn)
    row = conn.execute("SELECT payload_json FROM audit_logs WHERE event_type = 'llm_recovered'").fetchone()
    assert '"recovered_by": "fallback"' in row["payload_json"]


def test_groq_unavailable_when_everything_fails(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([])
    client, sleeps = _groq(tmp_path, conn, transport, faults="llm_timeout")

    with pytest.raises(LLMUnavailable):
        client.chat(MESSAGES)

    assert transport.requests == []         # never reached the "network"
    assert _events(conn).count("fault_injected") == 6  # 3 attempts x 2 models
    assert {"llm_fallback", "llm_unavailable", "llm_error"} <= set(_events(conn))


def test_groq_real_http_errors(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([(429, {}), httpx.ReadTimeout("slow"), (503, {}), ok("finally")])
    client, sleeps = _groq(tmp_path, conn, transport, llm_max_retries=3)
    assert client.chat(MESSAGES).text == "finally"
    assert len(sleeps) == 3


def test_groq_non_retryable_error_fails_fast(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([(401, {"error": {"message": "invalid api key"}})])
    client, sleeps = _groq(tmp_path, conn, transport)
    with pytest.raises(LLMError, match="HTTP 401"):
        client.chat(MESSAGES)
    assert sleeps == [] and len(transport.requests) == 1


def test_groq_waits_as_long_as_the_server_asks_on_429(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([(429, {"retry_after_seconds": 7.0}), ok("after waiting")])
    client, sleeps = _groq(tmp_path, conn, transport)
    assert client.chat(MESSAGES).text == "after waiting"
    assert sleeps == [7.0]              # the server's hint, not our 0.5 s backoff


def test_groq_long_retry_after_switches_model_without_waiting(tmp_path: Path, conn: sqlite3.Connection) -> None:
    """A daily quota answers 'retry in 12 minutes': skip the remaining retries and use the fallback model."""
    transport = FakeTransport([(429, {"retry_after_seconds": 744.0}),
                               ok("from fallback", model="openai/gpt-oss-20b")])
    client, sleeps = _groq(tmp_path, conn, transport)
    result = client.chat(MESSAGES)
    assert result.model == "openai/gpt-oss-20b" and sleeps == []
    assert [r["model"] for r in transport.requests] == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


def test_httpx_transport_keeps_retry_after_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.core import llm as llm_module
    response = httpx.Response(429, headers={"retry-after": "12"}, json={"error": {"message": "rate limit"}})
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)
    status, body = llm_module.httpx_transport("https://example.invalid", {}, {}, 1.0)
    assert status == 429 and body["retry_after_seconds"] == 12.0


def test_groq_json_validate_failed_is_retried(tmp_path: Path, conn: sqlite3.Connection) -> None:
    """Groq returns HTTP 400 json_validate_failed when gpt-oss emits bad JSON in JSON mode: a bad sample, so retry."""
    rejected = (400, {"error": {"code": "json_validate_failed", "message": "Failed to validate JSON"}})
    transport = FakeTransport([rejected, ok("second sample is fine")])
    client, sleeps = _groq(tmp_path, conn, transport)
    assert client.chat(MESSAGES).text == "second sample is fine"
    assert len(sleeps) == 1 and len(transport.requests) == 2


def test_groq_hallucinated_native_tool_call_is_retried(tmp_path: Path, conn: sqlite3.Connection) -> None:
    """Seen live in Stage 4: gpt-oss emits a native tool call although none were offered -> retry."""
    rejected = (400, {"error": {"message": "Tool choice is none, but model called a tool",
                                "type": "invalid_request_error"}})
    transport = FakeTransport([rejected, ok("plain JSON this time")])
    client, sleeps = _groq(tmp_path, conn, transport)
    assert client.chat(MESSAGES).text == "plain JSON this time"
    assert len(transport.requests) == 2


def test_groq_without_key_is_unavailable(tmp_path: Path, conn: sqlite3.Connection) -> None:
    client, _ = _groq(tmp_path, conn, FakeTransport([]), groq_api_key=None)
    with pytest.raises(LLMUnavailable, match="GROQ_API_KEY"):
        client.chat(MESSAGES)


def test_groq_cache_avoids_second_request(tmp_path: Path, conn: sqlite3.Connection) -> None:
    transport = FakeTransport([ok("cached answer")])
    client, _ = _groq(tmp_path, conn, transport)
    client.chat(MESSAGES)
    assert client.chat(MESSAGES).from_cache is True
    assert len(transport.requests) == 1
