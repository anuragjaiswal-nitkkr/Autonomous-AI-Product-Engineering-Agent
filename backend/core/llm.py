"""LLM client: one interface (`LLMClient.chat`), two implementations.

    GroqClient -> the real model over HTTPS (retry -> fallback model -> LLMUnavailable)
    FakeLLM    -> scripted responses, used by ALL unit tests (no network, no API key)

`LLMClient.chat()` does the steps both share, in this order:
    1. cache lookup (identical request -> stored answer, from_cache=True)
    2. get a completion (subclass: `_complete`)
    3. if a Pydantic schema was given: validate the JSON; if invalid, retry ONCE with the
       validation error fed back; if still invalid raise LLMOutputInvalid
    4. store in cache, write ONE audit row (model, tokens, latency, estimated cost)
"""

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from backend.core import audit
from backend.core.config import Settings
from backend.core.faults import FaultInjector

Message = dict[str, str]

# ESTIMATE ONLY: USD per 1M tokens (input, output). Update from the provider's pricing page.
# We use Groq's free tier, so the real bill is 0; this shows "estimated cost if paid".
PRICES_PER_1M_TOKENS_USD: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.75),
    "openai/gpt-oss-20b": (0.10, 0.50),
}


class LLMError(Exception):
    """Any LLM failure."""


class LLMTransientError(LLMError):
    """Temporary failure worth retrying: timeout, HTTP 429, HTTP 5xx, network error.

    retry_after: seconds the server asked us to wait (HTTP 429 'retry-after' header), if it said.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMUnavailable(LLMError):
    """Primary and fallback models both failed (or no API key)."""


class LLMOutputInvalid(LLMError):
    """The model's JSON did not match the schema, even after one repair attempt."""


@dataclass(frozen=True)
class Completion:
    """What a subclass returns: one raw model answer."""
    text: str
    model: str
    tokens_in: int
    tokens_out: int


@dataclass(frozen=True)
class LLMResult:
    """What callers get back from chat()."""
    text: str
    parsed: BaseModel | None
    model: str
    tokens_in: int
    tokens_out: int
    latency_ms: float
    est_cost_usd: float
    from_cache: bool


def estimate_cost_usd(model: str, tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = PRICES_PER_1M_TOKENS_USD.get(model, (0.0, 0.0))
    return round(tokens_in / 1_000_000 * price_in + tokens_out / 1_000_000 * price_out, 8)


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rsplit("```", 1)[0]
    return stripped.strip()


def _parse(text: str, schema: type[BaseModel]) -> BaseModel:
    """Parse + validate in one step. Raises pydantic.ValidationError (also for broken JSON)."""
    return schema.model_validate_json(_strip_code_fences(text))


class LLMClient:
    """Base class. Subclasses implement `_complete` and set `self.model_name`."""

    model_name: str = "unknown"

    def __init__(
        self,
        conn: sqlite3.Connection | None = None,
        faults: FaultInjector | None = None,
        cache_enabled: bool = True,
        actor: str = "llm",
    ) -> None:
        self.conn = conn
        self.faults = faults if faults is not None else FaultInjector()
        self.cache_enabled = cache_enabled
        self.actor = actor

    # ---------------------------------------------------------------- public
    def chat(
        self,
        messages: list[Message],
        schema: type[BaseModel] | None = None,
        *,
        session_id: int | None = None,
    ) -> LLMResult:
        started = time.perf_counter()
        request = self._with_json_instruction(messages, schema) if schema else list(messages)
        key = self._cache_key(request, schema)

        cached = self._cache_get(key)
        if cached is not None:
            parsed = _parse(cached["text"], schema) if schema else None
            result = LLMResult(cached["text"], parsed, cached["model"], 0, 0,
                               self._elapsed_ms(started), 0.0, from_cache=True)
            self._audit_call(result, session_id, extra={"cache_key": key[:16]})
            return result

        try:
            completion = self._complete(request, json_mode=schema is not None, session_id=session_id)
            tokens_in, tokens_out = completion.tokens_in, completion.tokens_out
            text, parsed, repaired = completion.text, None, False
            if schema is not None:
                text, parsed, repaired, extra_in, extra_out = self._validate_or_repair(
                    request, completion, schema, session_id)
                tokens_in, tokens_out = tokens_in + extra_in, tokens_out + extra_out
        except LLMError as error:
            audit.log_event(self.conn, "llm_error", actor=self.actor, session_id=session_id,
                            model=self.model_name, latency_ms=self._elapsed_ms(started),
                            payload={"error_type": type(error).__name__, "error": str(error)})
            raise

        result = LLMResult(
            text=text, parsed=parsed, model=completion.model,
            tokens_in=tokens_in, tokens_out=tokens_out,
            latency_ms=self._elapsed_ms(started),
            est_cost_usd=estimate_cost_usd(completion.model, tokens_in, tokens_out),
            from_cache=False,
        )
        self._cache_put(key, result)
        self._audit_call(result, session_id, extra={"repaired_json": repaired, "cache_key": key[:16]})
        return result

    # ---------------------------------------------------------------- for subclasses
    def _complete(self, messages: list[Message], json_mode: bool, session_id: int | None) -> Completion:
        raise NotImplementedError

    # ---------------------------------------------------------------- structured output
    @staticmethod
    def _with_json_instruction(messages: list[Message], schema: type[BaseModel]) -> list[Message]:
        instruction = (
            "Reply with ONLY one JSON object (no prose, no code fences) that matches this JSON Schema:\n"
            + json.dumps(schema.model_json_schema(), sort_keys=True)
        )
        return [{"role": "system", "content": instruction}, *messages]

    def _validate_or_repair(
        self, request: list[Message], completion: Completion, schema: type[BaseModel], session_id: int | None
    ) -> tuple[str, BaseModel, bool, int, int]:
        """Returns (text, parsed, repaired?, extra_tokens_in, extra_tokens_out)."""
        text = completion.text
        if self.faults.should_fire("llm_invalid_json"):
            audit.log_event(self.conn, "fault_injected", actor=self.actor, session_id=session_id,
                            payload={"fault": "llm_invalid_json"})
            text = '{"answer": this is not valid json'

        try:
            return text, _parse(text, schema), False, 0, 0
        except ValidationError as first_error:
            audit.log_event(self.conn, "llm_output_invalid", actor=self.actor, session_id=session_id,
                            model=completion.model, payload={"attempt": 1, "error": _short(first_error)})
            repair_request = [
                *request,
                {"role": "assistant", "content": text},
                {"role": "user", "content": (
                    "Your previous reply was not valid. Validation error:\n"
                    f"{_short(first_error)}\n"
                    "Reply again with ONLY the corrected JSON object."
                )},
            ]

        repair = self._complete(repair_request, json_mode=True, session_id=session_id)
        try:
            parsed = _parse(repair.text, schema)
        except ValidationError as second_error:
            audit.log_event(self.conn, "llm_output_invalid", actor=self.actor, session_id=session_id,
                            model=repair.model, payload={"attempt": 2, "error": _short(second_error)})
            raise LLMOutputInvalid(f"invalid JSON after one repair attempt: {_short(second_error)}") \
                from second_error
        audit.log_event(self.conn, "llm_output_repaired", actor=self.actor, session_id=session_id,
                        model=repair.model)
        return repair.text, parsed, True, repair.tokens_in, repair.tokens_out

    # ---------------------------------------------------------------- cache
    def _cache_key(self, messages: list[Message], schema: type[BaseModel] | None) -> str:
        material = {
            "model": self.model_name,
            "messages": messages,
            "schema": schema.model_json_schema() if schema else None,
        }
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode("utf-8")).hexdigest()

    def _cache_get(self, key: str) -> dict[str, Any] | None:
        if not self.cache_enabled or self.conn is None:
            return None
        row = self.conn.execute("SELECT response_json FROM llm_cache WHERE key = ?", (key,)).fetchone()
        return json.loads(row["response_json"]) if row else None

    def _cache_put(self, key: str, result: LLMResult) -> None:
        if not self.cache_enabled or self.conn is None:
            return
        stored = {"text": result.text, "model": result.model}
        self.conn.execute(
            "INSERT OR REPLACE INTO llm_cache (key, model, response_json) VALUES (?, ?, ?)",
            (key, result.model, json.dumps(stored)),
        )

    # ---------------------------------------------------------------- helpers
    def _audit_call(self, result: LLMResult, session_id: int | None, extra: dict[str, Any]) -> None:
        audit.log_event(
            self.conn, "llm_call", actor=self.actor, session_id=session_id, model=result.model,
            tokens_in=result.tokens_in, tokens_out=result.tokens_out, latency_ms=result.latency_ms,
            est_cost_usd=result.est_cost_usd, payload={"from_cache": result.from_cache, **extra},
        )

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return round((time.perf_counter() - started) * 1000, 2)


def _short(error: Exception, limit: int = 400) -> str:
    return str(error).replace("\n", " ")[:limit]


# ======================================================================== Groq
MAX_RETRY_AFTER_SECONDS = 60.0   # wait at most this long; a longer retry-after means: switch model now

Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, dict[str, Any]]]


def httpx_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    """The only function that touches the network. Tests replace it with a fake."""
    response = httpx.post(url, headers=headers, json=payload, timeout=timeout)
    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:500]}
    if response.status_code == 429 and "retry-after" in response.headers:
        # rate limited: keep the server's "wait this long" hint (per-minute token limits reset in seconds)
        try:
            body["retry_after_seconds"] = float(response.headers["retry-after"])
        except ValueError:
            pass
    return response.status_code, body


class GroqClient(LLMClient):
    """Groq's OpenAI-compatible chat API with retry, exponential backoff and a fallback model."""

    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection | None = None,
        faults: FaultInjector | None = None,
        transport: Transport = httpx_transport,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(conn, faults, cache_enabled=settings.llm_cache_enabled, actor="groq")
        self.settings = settings
        self.model_name = settings.groq_model
        self._transport = transport
        self._sleep = sleep

    def _complete(self, messages: list[Message], json_mode: bool, session_id: int | None) -> Completion:
        if not self.settings.has_groq_key:
            raise LLMUnavailable("GROQ_API_KEY is not set")

        failures: list[str] = []
        models = (self.settings.groq_model, self.settings.groq_fallback_model)
        for model in models:
            if model != models[0]:
                audit.log_event(self.conn, "llm_fallback", actor=self.actor, session_id=session_id,
                                model=model, payload={"from_model": models[0]})
            for attempt in range(1, self.settings.llm_max_retries + 2):
                try:
                    completion = self._attempt(model, messages, json_mode, session_id)
                except LLMTransientError as error:
                    failures.append(f"{model} attempt {attempt}: {error}")
                    if error.retry_after is not None and error.retry_after > MAX_RETRY_AFTER_SECONDS:
                        # e.g. the daily token quota is used up: waiting will not help, try the next model now
                        audit.log_event(self.conn, "llm_retry", actor=self.actor, session_id=session_id,
                                        model=model, payload={"attempt": attempt, "error": str(error),
                                                              "retry_after": error.retry_after,
                                                              "action": "skip_to_next_model"})
                        break
                    wait = self.settings.llm_backoff_base_seconds * 2 ** (attempt - 1)
                    if error.retry_after is not None:       # the server told us how long: respect it
                        wait = max(wait, error.retry_after)
                    audit.log_event(self.conn, "llm_retry", actor=self.actor, session_id=session_id,
                                    model=model, payload={"attempt": attempt, "error": str(error),
                                                          "wait_seconds": wait})
                    if attempt <= self.settings.llm_max_retries:
                        self._sleep(wait)
                    continue
                if failures:
                    audit.log_event(self.conn, "llm_recovered", actor=self.actor, session_id=session_id,
                                    model=model, payload={
                                        "recovered_by": "retry" if model == models[0] else "fallback",
                                        "failures": failures})
                return completion

        audit.log_event(self.conn, "llm_unavailable", actor=self.actor, session_id=session_id,
                        payload={"failures": failures})
        raise LLMUnavailable("primary and fallback models both failed; last error: " + failures[-1])

    def _attempt(self, model: str, messages: list[Message], json_mode: bool, session_id: int | None) -> Completion:
        for fault, message in (("llm_timeout", "request timed out"), ("llm_rate_limit", "HTTP 429 rate limited")):
            if self.faults.should_fire(fault):
                audit.log_event(self.conn, "fault_injected", actor=self.actor, session_id=session_id,
                                model=model, payload={"fault": fault})
                raise LLMTransientError(f"{message} (injected fault)")

        payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0}
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {"Authorization": f"Bearer {self.settings.groq_api_key.get_secret_value()}"}
        url = f"{self.settings.groq_base_url}/chat/completions"

        try:
            status, body = self._transport(url, headers, payload, self.settings.llm_timeout_seconds)
        except httpx.TimeoutException as error:
            raise LLMTransientError(f"timeout: {error}") from error
        except httpx.TransportError as error:
            raise LLMTransientError(f"network error: {error}") from error

        if status == 429 or status >= 500:
            raise LLMTransientError(f"HTTP {status}", retry_after=body.get("retry_after_seconds"))
        error_info = body.get("error")
        if status == 400 and isinstance(error_info, dict) and error_info.get("code") == "json_validate_failed":
            # Groq's JSON mode rejected the model's output (seen with gpt-oss): a bad sample, not a bad
            # request, so retrying or falling back to the other model usually succeeds.
            raise LLMTransientError("HTTP 400 json_validate_failed (model produced invalid JSON)")
        if status == 400 and "model called a tool" in str(error_info):
            # gpt-oss sometimes emits a native function call although no tools were sent (seen in the
            # Stage 4 live run, whose prompt lists "tools"): also a bad sample, so retry / fall back.
            raise LLMTransientError("HTTP 400 model emitted a native tool call (not allowed here)")
        if status != 200:
            raise LLMError(f"HTTP {status} (not retryable): {str(body.get('error', body))[:300]}")

        usage = body.get("usage") or {}
        return Completion(
            text=body["choices"][0]["message"].get("content") or "",
            model=body.get("model", model),
            tokens_in=int(usage.get("prompt_tokens", 0)),
            tokens_out=int(usage.get("completion_tokens", 0)),
        )


# ======================================================================== Fake
class FakeLLM(LLMClient):
    """Scripted LLM for tests.

    - by_key:    {"substring": "response"} -> used when the substring appears in the last user message
    - responses: ["r1", "r2", ...]         -> otherwise returned in order
    Every request is recorded in `self.calls` so tests can inspect prompts.
    """

    def __init__(
        self,
        responses: list[str] | None = None,
        by_key: dict[str, str] | None = None,
        model: str = "fake-llm",
        conn: sqlite3.Connection | None = None,
        faults: FaultInjector | None = None,
        cache_enabled: bool = True,
    ) -> None:
        super().__init__(conn, faults, cache_enabled=cache_enabled, actor="fake_llm")
        self.model_name = model
        self._queue = list(responses or [])
        self._by_key = dict(by_key or {})
        self.calls: list[list[Message]] = []

    def _complete(self, messages: list[Message], json_mode: bool, session_id: int | None) -> Completion:
        if self.faults.should_fire("llm_timeout"):
            # FakeLLM has no retries or fallback, so a timeout means "the LLM is unavailable right now"
            raise LLMUnavailable("request timed out (injected fault)")
        self.calls.append(messages)
        last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        text = next((reply for key, reply in self._by_key.items() if key in last_user), None)
        if text is None:
            if not self._queue:
                raise LLMError("FakeLLM: no scripted response left")
            text = self._queue.pop(0)
        tokens_in = sum(len(m["content"].split()) for m in messages)
        return Completion(text=text, model=self.model_name, tokens_in=tokens_in, tokens_out=len(text.split()))
