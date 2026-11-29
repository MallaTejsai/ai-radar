"""Reliability regressions for provider routing, budgets and error classification.

Every test here is offline: providers are stubs or the HTTP transport is a
``MockTransport``. No key, no real API call, no database.

The failures pinned:

* a 429 disabled a provider for the *whole run*, and the deterministic fallback
  then claimed "no provider configured" even though the chain was populated;
* free.ai's per-run cap was a check-then-act across an ``await``, so two
  concurrent workers could both pass a one-call cap;
* a local per-run rejection was recorded as an outbound HTTP attempt;
* Groq's ``400`` was swallowed as a generic outage, hiding ``error.code``;
* Gemini parsed the model catalogue before checking the HTTP status, so a
  transient 429 looked like an invalid key.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from ai_radar.intelligence import FreeAIProvider, GroqProvider, IntelligenceEngine
from ai_radar.intelligence.base import ProviderCall, ProviderError
from ai_radar.models.analysis import AnalysisPayload
from ai_radar.models.core import Provider
from ai_radar.settings import SignalsConfig, Settings
from support.fakes import FakeRepository
from support.helpers import make_entry, mock_client

KEY = "unit-test-key-not-real"
GOOD = {
    "summary": "A new model with a free tier for small teams.",
    "what_is_new": "Longer context and a cheaper inference tier.",
    "why_it_matters": "Coding assistants get cheaper.",
    "practical_use_case": "Summarise a repository.",
}


# --------------------------------------------------------------------- doubles
class _StubProvider:
    """Scripted provider. Outcomes are raised in order, then it succeeds."""

    def __init__(
        self,
        name: Provider,
        *,
        outcomes: list[ProviderError | None] | None = None,
        payload: AnalysisPayload | None = None,
    ) -> None:
        self.name = name
        self.calls = 0
        self._outcomes = list(outcomes or [])
        self._payload = payload or AnalysisPayload(
            summary="x" * 40, what_is_new="y" * 25, why_it_matters="z" * 25
        )

    async def resolve_model(self) -> str:
        return "stub-model"

    async def analyze(self, prompt: str) -> ProviderCall:
        self.calls += 1
        if self._outcomes:
            outcome = self._outcomes.pop(0)
            if outcome is not None:
                raise outcome
        return ProviderCall(
            payload=self._payload,
            provider=self.name,
            model_id="stub-model",
            latency_ms=1,
        )


class _RecordingMetrics:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def record_provider_call(self, **kwargs) -> None:
        self.calls.append(kwargs)


def _engine(providers, *, cache=None, metrics=None) -> IntelligenceEngine:
    return IntelligenceEngine(
        settings=Settings(_env_file=None),
        signals=SignalsConfig(),
        client=mock_client(lambda request: pytest.fail("no HTTP expected")),
        cache=cache,
        metrics=metrics,
        providers=providers,
    )


def _entry(index: int):
    return make_entry(
        url=f"https://example.com/blog/reliability-{index}",
        title=f"Release {index}: a new model",
    )


# 1 ------------------------------------------------- Gemini: unavailable, then 429
async def test_gemini_unavailable_then_rate_limit_are_reported_distinctly():
    gemini = _StubProvider(
        Provider.GEMINI,
        outcomes=[
            ProviderError("stream reset", kind="unavailable"),
            ProviderError("slow down", kind="rate_limit", retry_after=120),
        ],
    )
    engine = _engine([gemini])

    first = await engine.analyze(_entry(1), "unit")
    assert first.provider is Provider.DETERMINISTIC
    # One transient failure no longer pretends the provider is unconfigured.
    assert first.fallback_reason == "all providers unavailable: gemini=unavailable"
    assert gemini.calls == 1

    second = await engine.analyze(_entry(2), "unit")
    assert second.fallback_reason == "all providers unavailable: gemini=rate_limit"
    assert gemini.calls == 2

    # The 429 opened a cooldown: the next analysis does not attempt it at all.
    third = await engine.analyze(_entry(3), "unit")
    assert third.fallback_reason == "all providers unavailable: gemini=rate_limit"
    assert gemini.calls == 2
    assert engine.stats.skipped["rate_limit"] >= 1


# 2 ------------------------------------------------ cooldown expiry and recovery
async def test_provider_becomes_eligible_again_after_its_cooldown():
    gemini = _StubProvider(
        Provider.GEMINI,
        outcomes=[ProviderError("slow down", kind="rate_limit", retry_after=1)],
    )
    engine = _engine([gemini])

    fallback = await engine.analyze(_entry(1), "unit")
    assert fallback.provider is Provider.DETERMINISTIC

    await asyncio.sleep(1.05)

    recovered = await engine.analyze(_entry(2), "unit")
    assert recovered.provider is Provider.GEMINI
    assert gemini.calls == 2
    assert engine.stats.by_provider[Provider.GEMINI.value] == 1


# 3 --------------------------------------- concurrent analyses inside a cooldown
async def test_concurrent_analyses_never_retry_a_cooling_provider():
    failing = _StubProvider(
        Provider.GEMINI,
        outcomes=[ProviderError("slow down", kind="rate_limit", retry_after=60)]
        + [ProviderError("still limited", kind="rate_limit", retry_after=60) for _ in range(8)],
    )
    working = _StubProvider(Provider.GROQ)
    engine = _engine([failing, working])

    await engine.analyze(_entry(1), "unit")  # opens the cooldown
    assert failing.calls == 1

    results = await asyncio.gather(*(engine.analyze(_entry(index), "unit") for index in range(2, 8)))

    assert failing.calls == 1, "a cooling provider must not be called concurrently"
    assert all(result.provider is Provider.GROQ for result in results)
    assert engine.stats.skipped["rate_limit"] == len(results)


# 4 ------------------------------ free.ai budget reservation under concurrency
async def test_freeai_reserves_the_call_cap_atomically_under_concurrency():
    chats: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        chats.append(request.url.path)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(GOOD)}}]})

    async def slow_usage() -> int:
        # Forces the check/reserve pair to straddle an await; without a lock all
        # five workers would observe calls == 0 and pass a one-call cap.
        await asyncio.sleep(0)
        return 0

    provider = FreeAIProvider(
        mock_client(handler),
        KEY,
        verify_models=False,
        max_calls_per_run=1,
        usage_lookup=slow_usage,
    )

    outcomes = await asyncio.gather(
        *(provider.analyze("prompt") for _ in range(5)), return_exceptions=True
    )

    admitted = [item for item in outcomes if isinstance(item, ProviderCall)]
    rejected = [item for item in outcomes if isinstance(item, ProviderError)]
    assert len(admitted) == 1
    assert len(rejected) == 4
    assert all(item.kind == "quota" and item.local for item in rejected)
    assert len(chats) == 1


# 5 ------------------------ a local rejection is not a false outbound attempt
async def test_local_budget_rejection_is_not_recorded_as_an_http_attempt():
    chats: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        chats.append(request.url.path)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(GOOD)}}]})

    provider = FreeAIProvider(
        mock_client(handler), KEY, verify_models=False, max_calls_per_run=1
    )
    metrics = _RecordingMetrics()
    engine = _engine([provider], metrics=metrics)

    first = await engine.analyze(_entry(1), "unit")
    second = await engine.analyze(_entry(2), "unit")

    assert first.provider is Provider.FREEAI
    assert second.provider is Provider.DETERMINISTIC
    assert chats == ["/v1/chat/"], "a rejected call must not reach the network"
    assert engine.stats.attempts == 1
    assert engine.stats.local_rejections == {"freeai": 1}
    assert second.fallback_reason == "all providers unavailable: freeai=local_budget"

    freeai_rows = [row for row in metrics.calls if row["provider"] == "freeai"]
    assert len(freeai_rows) == 1 and freeai_rows[0]["ok"] is True


# 6 ------------------------------- Groq 400 keeps a sanitized error.code only
async def test_groq_400_preserves_a_sanitized_error_code():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "PROMPT_SENTINEL: the request was too long",
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                }
            },
        )

    provider = GroqProvider(mock_client(handler), KEY, pinned_model="llama-3.1-8b-instant")
    with pytest.raises(ProviderError) as excinfo:
        await provider.analyze("PROMPT_SENTINEL")

    assert excinfo.value.kind == "bad_request"
    assert excinfo.value.code == "context_length_exceeded"
    assert excinfo.value.status == 400
    assert "PROMPT_SENTINEL" not in str(excinfo.value)
    assert len(requests) == 1, "a non-JSON-mode 400 must not be retried"

    # The sanitized code also survives into the run report's fallback reason.
    stub = _StubProvider(
        Provider.GROQ,
        outcomes=[ProviderError("rejected", kind="bad_request", code="json_validate_failed")],
    )
    result = await _engine([stub]).analyze(_entry(1), "unit")
    assert result.fallback_reason == (
        "all providers unavailable: groq=bad_request(json_validate_failed)"
    )


# 7 ----------------------------------- Groq truncation triggers one bounded retry
async def test_groq_truncated_json_recovers_once_without_json_mode():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '{"summary": "cut off'}, "finish_reason": "length"}
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps(GOOD)}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        )

    provider = GroqProvider(mock_client(handler), KEY, pinned_model="openai/gpt-oss-120b")
    call = await provider.analyze("prompt")

    assert len(bodies) == 2
    assert "response_format" in bodies[0]
    assert "response_format" not in bodies[1], "the recovery attempt drops JSON mode"
    assert bodies[1]["max_completion_tokens"] >= 2048
    assert "max_tokens" not in bodies[0]
    assert call.payload.summary == GOOD["summary"]


# 8 ------------------------------- auth failures are never retried by the router
async def test_authentication_failure_disables_the_provider_without_retries():
    gemini = _StubProvider(
        Provider.GEMINI,
        outcomes=[ProviderError("bad key", kind="auth") for _ in range(5)],
    )
    engine = _engine([gemini])

    await engine.analyze(_entry(1), "unit")
    second = await engine.analyze(_entry(2), "unit")

    assert gemini.calls == 1
    assert engine.stats.disabled[Provider.GEMINI.value] == "auth"
    assert second.fallback_reason == "all providers unavailable: gemini=auth"


# 9 ---------------------------------------- all providers blocked: real reasons
async def test_all_providers_blocked_reports_each_actual_reason():
    freeai = _StubProvider(
        Provider.FREEAI, outcomes=[ProviderError("cap", kind="quota", local=True)]
    )
    gemini = _StubProvider(
        Provider.GEMINI, outcomes=[ProviderError("slow down", kind="rate_limit", retry_after=60)]
    )
    engine = _engine([freeai, gemini])

    result = await engine.analyze(_entry(1), "unit")

    assert result.provider is Provider.DETERMINISTIC
    assert result.fallback_reason == (
        "all providers unavailable: freeai=local_budget, gemini=rate_limit"
    )
    assert engine.stats.disabled == {"freeai": "local_budget", "gemini": "rate_limit"}
    assert engine.stats.fallback_reasons[result.fallback_reason] == 1


# 10 ------------------------------------------- empty chain: genuinely unconfigured
async def test_empty_provider_chain_is_the_only_no_provider_configured_case():
    engine = _engine([])

    result = await engine.analyze(_entry(1), "unit")

    assert result.provider is Provider.DETERMINISTIC
    assert result.fallback_reason == "no provider configured"
    assert engine.stats.attempts == 0


# 11 ------------------------ deterministic fallback is distinct from API success
async def test_deterministic_fallback_is_not_recorded_as_an_api_success():
    metrics = _RecordingMetrics()
    gemini = _StubProvider(
        Provider.GEMINI, outcomes=[ProviderError("stream reset", kind="unavailable")]
    )
    engine = _engine([gemini], metrics=metrics)

    result = await engine.analyze(_entry(1), "unit")

    assert result.provider is Provider.DETERMINISTIC
    assert engine.stats.attempts == 1

    fallback_rows = [row for row in metrics.calls if row["provider"] == "deterministic"]
    assert len(fallback_rows) == 1
    assert fallback_rows[0]["ok"] is False
    assert fallback_rows[0]["error_kind"] == "fallback"

    provider_rows = [row for row in metrics.calls if row["provider"] == "gemini"]
    assert len(provider_rows) == 1 and provider_rows[0]["ok"] is False
    assert engine.stats.by_provider[Provider.DETERMINISTIC.value] == 1


# 12 --------------------------------- attribution survives caching and fallback
async def test_provider_attribution_survives_cache_hits_and_fallback():
    repo = FakeRepository()
    groq = _StubProvider(
        Provider.GROQ,
        outcomes=[None, ProviderError("stream reset", kind="unavailable")],
    )
    engine = _engine([groq], cache=repo)

    # First entry succeeds, the second is a cache hit for the same entry.
    first = await engine.analyze(_entry(1), "unit")
    second = await engine.analyze(_entry(1), "unit")
    # Third entry fails once and falls back deterministically.
    third = await engine.analyze(_entry(2), "unit")

    assert first.provider is Provider.GROQ
    assert second.cached is True and second.provider is Provider.GROQ
    assert third.provider is Provider.DETERMINISTIC
    assert third.fallback_reason == "all providers unavailable: groq=unavailable"

    cached_providers = {result.provider for result in repo.cache.values()}
    assert cached_providers == {Provider.GROQ, Provider.DETERMINISTIC}
    assert engine.stats.cache_hits == 1
