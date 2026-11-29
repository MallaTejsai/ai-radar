"""Provider routing: free.ai -> Gemini -> Groq -> Grok -> Sarvam -> deterministic.

Behaviour that matters operationally:

* A provider is tried at most once per discovery. Repeatedly hammering a 429 is
  how a free tier becomes useless for the rest of the day.
* Permanent problems (``auth``, ``not_configured``, exhausted ``quota``) disable
  a provider for the rest of the run.
* Temporary problems use a **cooldown**, not a permanent disable. A ``429``
  honours ``retry_after``; repeated ``unavailable`` failures open a short,
  doubling cooldown. A provider becomes eligible again when its cooldown
  expires, so a single blip no longer costs the remainder of the run.
* All breaker state is mutated under one ``asyncio.Lock`` because analyses run
  concurrently (``ai_concurrency``). A cooldown is only ever extended by
  ``max()``, so a late failure from an in-flight request can never shorten (or
  race away) a cooldown another coroutine already opened.
* Deterministic analysis is always available, so the pipeline cannot be blocked
  by an AI outage - it degrades and says so.
* Every outbound attempt is reported to the metrics sink, including failures.
  Local budget rejections and cooldown skips are *not* outbound attempts and are
  counted separately.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol

from ..models.analysis import AnalysisResult
from ..models.core import Provider
from ..models.discovery import NormalizedEntry
from ..settings import Settings, SignalsConfig
from ..utils.logging import get_logger
from ..utils.net import SafeHttpClient
from ..utils.redact import GLOBAL_REDACTOR
from .base import IntelligenceProvider, ProviderCall, ProviderError
from .deterministic import DeterministicAnalyzer
from .freeai import FreeAIProvider
from .gemini import GeminiProvider
from .groq import GroqProvider
from .grok import GrokProvider
from .sarvam import SarvamProvider
from .prompts import PROMPT_VERSION, build_user_prompt, prompt_fingerprint

logger = get_logger(__name__)

UNAVAILABLE_FAILURES_BEFORE_OPEN = 2

#: Used when a 429 did not carry a usable ``Retry-After``.
DEFAULT_RATE_LIMIT_COOLDOWN = 60.0
#: First cooldown after repeated ``unavailable`` failures; doubles per strike.
UNAVAILABLE_BASE_COOLDOWN = 30.0
#: Upper bound for any single cooldown. A run is capped at 20 minutes, so this
#: still lets an honest ``Retry-After`` behave like a run-wide skip.
MAX_COOLDOWN_SECONDS = 900.0

_PERMANENT_KINDS = frozenset({"auth", "not_configured", "quota"})


class AnalysisCache(Protocol):
    """Cache contract, deliberately matching :class:`Repository` method names."""

    async def cache_get(self, fingerprint: str) -> AnalysisResult | None: ...

    async def cache_put(self, fingerprint: str, result: AnalysisResult) -> None: ...


class MetricsSink(Protocol):
    async def record_provider_call(
        self,
        *,
        provider: str,
        model_id: str,
        ok: bool,
        error_kind: str | None,
        latency_ms: int,
        prompt_tokens: int | None,
        completion_tokens: int | None,
    ) -> None: ...


@dataclass(slots=True)
class EngineStats:
    """Accounting for one run, split so each outcome stays distinguishable.

    ``by_provider`` counts successes only (the same contract as before).
    ``calls`` counts successes, ``attempts`` counts real outbound requests.
    Local budget rejections and cooldown skips never reach the network, so they
    are counted separately and never appear as attempts.
    """

    calls: int = 0
    cache_hits: int = 0
    attempts: int = 0
    by_provider: dict[str, int] = field(default_factory=dict)
    errors: dict[str, int] = field(default_factory=dict)
    disabled: dict[str, str] = field(default_factory=dict)
    local_rejections: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    fallback_reasons: dict[str, int] = field(default_factory=dict)
    #: Total seconds spent spacing provider calls.
    paced_wait_seconds: float = 0.0

    def record_attempt(self) -> None:
        self.attempts += 1

    def record_success(self, provider: str) -> None:
        self.calls += 1
        self.by_provider[provider] = self.by_provider.get(provider, 0) + 1

    def record_error(self, provider: str, kind: str) -> None:
        self.errors[kind] = self.errors.get(kind, 0) + 1
        logger.warning("provider_call_failed", provider=provider, kind=kind)

    def record_local_rejection(self, provider: str) -> None:
        self.local_rejections[provider] = self.local_rejections.get(provider, 0) + 1

    def record_paced_wait(self, seconds: float) -> None:
        self.paced_wait_seconds += seconds

    def record_skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


class IntelligenceEngine:
    """Routes one discovery through the mandated provider order."""

    def __init__(
        self,
        *,
        settings: Settings,
        signals: SignalsConfig,
        client: SafeHttpClient,
        cache: AnalysisCache | None = None,
        metrics: MetricsSink | None = None,
        providers: list[IntelligenceProvider] | None = None,
        freeai_usage_lookup: Callable[[], Awaitable[int]] | None = None,
        xai_usage_lookup: Callable[[], Awaitable[int]] | None = None,
        sarvam_usage_lookup: Callable[[], Awaitable[int]] | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._cache = cache
        self._metrics = metrics
        self._fallback = DeterministicAnalyzer(signals)
        self._xai_usage_lookup = xai_usage_lookup
        self._sarvam_usage_lookup = sarvam_usage_lookup
        self.stats = EngineStats()

        if providers is not None:
            self._providers = providers
        else:
            chain: list[IntelligenceProvider] = []
            if settings.freeai_api_key:
                chain.append(
                    FreeAIProvider(
                        client,
                        settings.freeai_api_key,
                        model=settings.freeai_model,
                        base_url=settings.freeai_base_url,
                        max_output_tokens=settings.freeai_max_output_tokens,
                        daily_token_budget=settings.freeai_daily_token_budget,
                        max_calls_per_run=settings.freeai_max_calls_per_run,
                        usage_lookup=freeai_usage_lookup,
                    )
                )
            if settings.gemini_api_key:
                chain.append(
                    GeminiProvider(client, settings.gemini_api_key, pinned_model=settings.gemini_model)
                )
            if settings.groq_api_key:
                chain.append(
                    GroqProvider(client, settings.groq_api_key, pinned_model=settings.groq_model)
                )
            if settings.xai_api_key:
                chain.append(
                    GrokProvider(
                        client,
                        settings.xai_api_key,
                        model=settings.xai_model,
                        base_url=settings.xai_base_url,
                        max_output_tokens=settings.xai_max_output_tokens,
                        daily_token_budget=settings.xai_daily_token_budget,
                        max_calls_per_run=settings.xai_max_calls_per_run,
                        usage_lookup=xai_usage_lookup,
                    )
                )
            if settings.sarvam_api_key:
                chain.append(
                    SarvamProvider(
                        client,
                        settings.sarvam_api_key,
                        model=settings.sarvam_model,
                        base_url=settings.sarvam_base_url,
                        max_output_tokens=settings.sarvam_max_output_tokens,
                        daily_token_budget=settings.sarvam_daily_token_budget,
                        max_calls_per_run=settings.sarvam_max_calls_per_run,
                        usage_lookup=sarvam_usage_lookup,
                    )
                )
            self._providers = chain

        #: Permanent for this run: a bad key or an exhausted daily pool cannot
        #: recover inside one run.
        self._disabled: dict[str, str] = {}
        #: Temporary: monotonic deadline per provider.
        self._cooldown_until: dict[str, float] = {}
        self._cooldown_reason: dict[str, str] = {}
        self._failures: dict[str, int] = {}
        #: Last observed reason per provider, used to explain a fallback.
        self._reasons: dict[str, str] = {}
        self._state_lock = asyncio.Lock()
        #: Earliest monotonic time each provider may be called again.
        self._next_call_at: dict[str, float] = {}

    async def analyze(self, entry: NormalizedEntry, source_name: str = "") -> AnalysisResult:
        fingerprint = prompt_fingerprint(entry)

        if self._cache is not None:
            cached = await self._cache.cache_get(fingerprint)
            if cached is not None:
                self.stats.cache_hits += 1
                return cached.model_copy(update={"cached": True})

        prompt = GLOBAL_REDACTOR.scrub_text(build_user_prompt(entry, source_name))

        for provider in self._providers:
            name = provider.name.value
            blocked = await self._blocked_reason(name)
            if blocked is not None:
                # Skipping is free: no request, no metrics row, no token spend.
                self._reasons[name] = blocked
                self.stats.record_skip(blocked)
                continue

            await self._pace(name)
            started = time.monotonic()
            try:
                call = await provider.analyze(prompt)
            except ProviderError as exc:
                reason = _reason_for(exc)
                self._reasons[name] = reason
                self.stats.record_error(name, exc.kind)
                if exc.local:
                    self.stats.record_local_rejection(name)
                else:
                    self.stats.record_attempt()
                    if self._metrics is not None:
                        await self._metrics.record_provider_call(
                            provider=name,
                            model_id="",
                            ok=False,
                            error_kind=exc.kind,
                            latency_ms=int((time.monotonic() - started) * 1000),
                            prompt_tokens=None,
                            completion_tokens=None,
                        )
                await self._handle_failure(name, exc)
                continue
            except Exception as exc:  # noqa: BLE001 - never let a provider break the run
                self._reasons[name] = "unexpected"
                self.stats.record_error(name, "unexpected")
                self.stats.record_attempt()
                await self._handle_failure(
                    name, ProviderError(f"{type(exc).__name__}: {exc}", kind="unavailable")
                )
                continue

            self.stats.record_attempt()
            self.stats.record_success(name)
            await self._reset(name)
            if self._metrics is not None:
                await self._metrics.record_provider_call(
                    provider=name,
                    model_id=call.model_id,
                    ok=True,
                    error_kind=None,
                    latency_ms=call.latency_ms,
                    prompt_tokens=call.prompt_tokens,
                    completion_tokens=call.completion_tokens,
                )
            result = self._to_result(call, prompt, fingerprint)
            await self._store(fingerprint, result)
            return result

        # Deterministic floor. The reason must describe reality: an empty chain
        # is the only case that is genuinely "not configured".
        fallback_reason = self._fallback_reason()
        payload = self._fallback.analyze_entry(entry)
        result = AnalysisResult(
            discovery_key=entry.canonical_key,
            provider=Provider.DETERMINISTIC,
            model_id=self._fallback.model_id,
            payload=payload,
            prompt_version=PROMPT_VERSION,
            input_fingerprint=fingerprint,
            latency_ms=0,
            cached=False,
            fallback_reason=fallback_reason,
        )
        self.stats.record_success(Provider.DETERMINISTIC.value)
        self.stats.fallback_reasons[fallback_reason] = (
            self.stats.fallback_reasons.get(fallback_reason, 0) + 1
        )
        if self._metrics is not None:
            # Deliberately ``ok=False``: a local rules fallback is not an
            # external API success. ``error_kind="fallback"`` keeps it visible
            # in provider_usage without inventing a schema change.
            await self._metrics.record_provider_call(
                provider=Provider.DETERMINISTIC.value,
                model_id=self._fallback.model_id,
                ok=False,
                error_kind="fallback",
                latency_ms=0,
                prompt_tokens=None,
                completion_tokens=None,
            )
        await self._store(fingerprint, result)
        logger.warning(
            "analysis_fell_back_to_deterministic",
            reason=result.fallback_reason,
            discovery=entry.canonical_key,
        )
        return result

    # ------------------------------------------------------------- breaker state
    def _fallback_reason(self) -> str:
        if not self._providers:
            return "no provider configured"
        details = ", ".join(
            f"{provider.name.value}={self._reasons.get(provider.name.value, 'not_attempted')}"
            for provider in self._providers
        )
        return f"all providers unavailable: {details}"

    async def _blocked_reason(self, provider: str) -> str | None:
        """Return why ``provider`` may not be called now, or ``None`` if it may."""
        async with self._state_lock:
            if provider in self._disabled:
                return self._disabled[provider]
            deadline = self._cooldown_until.get(provider)
            if deadline is None:
                return None
            if time.monotonic() < deadline:
                return self._cooldown_reason.get(provider, "rate_limit")
            # Cooldown elapsed: the provider is eligible again.
            self._cooldown_until.pop(provider, None)
            self._cooldown_reason.pop(provider, None)
            self._failures[provider] = 0
            logger.info("provider_cooldown_expired", provider=provider)
            return None

    async def _pace(self, provider: str) -> None:
        """Wait until this provider may be called again.

        Free tiers answer 429 within seconds of a burst, and one 429 parks a
        provider in a 60 s cooldown that sends every following item straight to
        the deterministic floor. Spacing the calls is what prevents that; the
        cooldown path stays for genuine rate limits.
        """
        interval = self._settings.ai_min_interval_seconds
        if interval <= 0:
            return
        async with self._state_lock:
            now = time.monotonic()
            allowed = self._next_call_at.get(provider, 0.0)
            wait = allowed - now
            # Reserve the slot now so concurrent workers queue instead of
            # all waking at the same instant.
            self._next_call_at[provider] = max(now, allowed) + interval
        if wait <= 0:
            return
        self.stats.record_paced_wait(round(wait, 2))
        await asyncio.sleep(wait)

    async def _handle_failure(self, provider: str, error: ProviderError) -> None:
        reason = _reason_for(error)
        async with self._state_lock:
            if error.kind in _PERMANENT_KINDS:
                self._disabled[provider] = reason
                self.stats.disabled[provider] = reason
                logger.info("provider_disabled_for_run", provider=provider, kind=reason)
                return
            if error.kind == "rate_limit":
                self._failures[provider] = 0
                self._start_cooldown(
                    provider,
                    "rate_limit",
                    error.retry_after
                    if error.retry_after is not None
                    else DEFAULT_RATE_LIMIT_COOLDOWN,
                )
                return
            self._failures[provider] = self._failures.get(provider, 0) + 1
            if self._failures[provider] >= UNAVAILABLE_FAILURES_BEFORE_OPEN:
                strikes = self._failures[provider] - UNAVAILABLE_FAILURES_BEFORE_OPEN
                self._start_cooldown(
                    provider,
                    "unavailable",
                    UNAVAILABLE_BASE_COOLDOWN * (2**strikes),
                )

    def _start_cooldown(self, provider: str, reason: str, seconds: float) -> None:
        """Open or extend a cooldown. Caller holds ``_state_lock``.

        ``max()`` is intentional: a concurrent second failure must not *shorten*
        a deadline another in-flight request already set. Cooldowns therefore
        only ever grow, and never reopen a provider that is still cooling down.
        """
        duration = max(1.0, min(float(seconds), MAX_COOLDOWN_SECONDS))
        deadline = time.monotonic() + duration
        current = self._cooldown_until.get(provider)
        if current is None or deadline > current:
            self._cooldown_until[provider] = deadline
        self._cooldown_reason[provider] = reason
        self.stats.disabled[provider] = reason
        logger.info(
            "provider_cooling_down",
            provider=provider,
            kind=reason,
            seconds=round(duration, 1),
        )

    async def _reset(self, provider: str) -> None:
        """Clear breaker state after a success. Caller need not hold the lock."""
        async with self._state_lock:
            self._failures[provider] = 0
            self._cooldown_until.pop(provider, None)
            self._cooldown_reason.pop(provider, None)
            self.stats.disabled.pop(provider, None)

    # ------------------------------------------------------------------- helpers
    def _to_result(self, call: ProviderCall, prompt: str, fingerprint: str) -> AnalysisResult:
        payload = call.payload
        if not payload.usable():
            payload = payload.model_copy(
                update={
                    "caveats": (
                        payload.caveats
                        or "Provider returned a very short analysis; treat the summary as incomplete."
                    )[:300]
                }
            )
        return AnalysisResult(
            discovery_key=fingerprint,
            provider=call.provider,
            model_id=call.model_id,
            payload=payload,
            prompt_version=PROMPT_VERSION,
            input_fingerprint=fingerprint,
            latency_ms=call.latency_ms,
        )

    async def _store(self, fingerprint: str, result: AnalysisResult) -> None:
        if self._cache is None:
            return
        try:
            await self._cache.cache_put(fingerprint, result)
        except Exception as exc:  # noqa: BLE001 - cache failure must not lose the analysis
            logger.warning("analysis_cache_write_failed", error=str(exc))


def _reason_for(error: ProviderError) -> str:
    """Stable, operator-readable reason used in fallback reports.

    The provider's sanitized error code (never a message or a body) is kept for
    request-shaped failures, so ``groq=bad_request(json_validate_failed)`` in a
    run report explains the cause without exposing prompt content.
    """
    if error.kind == "quota" and error.local:
        return "local_budget"
    if error.code:
        return f"{error.kind}({error.code})"
    return error.kind


def build_engine(
    settings: Settings,
    signals: SignalsConfig,
    client: SafeHttpClient,
    *,
    cache: AnalysisCache | None = None,
    metrics: MetricsSink | None = None,
    freeai_usage_lookup: Callable[[], Awaitable[int]] | None = None,
    xai_usage_lookup: Callable[[], Awaitable[int]] | None = None,
    sarvam_usage_lookup: Callable[[], Awaitable[int]] | None = None,
) -> IntelligenceEngine:
    return IntelligenceEngine(
        settings=settings,
        signals=signals,
        client=client,
        cache=cache,
        metrics=metrics,
        freeai_usage_lookup=freeai_usage_lookup,
        xai_usage_lookup=xai_usage_lookup,
        sarvam_usage_lookup=sarvam_usage_lookup,
    )
