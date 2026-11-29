"""Free-tier providers must be paced, not hammered.

The first live production pass proved the failure: two workers called free.ai at
once, it answered 429 within seconds, and one 429 parked it in a 60 s cooldown that
sent every following item straight to the deterministic floor. Gemini 429'd next.
Spacing calls per provider prevents the burst; the cooldown path stays for genuine
rate limits.
"""

from __future__ import annotations

import asyncio
import time

from ai_radar.intelligence.base import ProviderCall
from ai_radar.intelligence.deterministic import DeterministicAnalyzer
from ai_radar.intelligence.router import IntelligenceEngine
from ai_radar.models.core import Category, Provider, SourceTier
from ai_radar.models.discovery import NormalizedEntry
from ai_radar.settings import Settings, SignalsConfig


def _entry(n: int) -> NormalizedEntry:
    return NormalizedEntry(
        source_id="test_source",
        title=f"A model was released {n}",
        url=f"https://example.com/{n}",
        canonical_url=f"https://example.com/{n}",
        canonical_key=f"url:{n}",
        title_fingerprint=f"fingerprint-{n}",
        category=Category.AI_MODELS,
        tier=SourceTier.A,
    )


class _Recording:
    name = Provider.GEMINI

    def __init__(self) -> None:
        self.timestamps: list[float] = []

    async def resolve_model(self) -> str:
        return "test-model"

    async def analyze(self, prompt: str) -> ProviderCall:
        self.timestamps.append(time.monotonic())
        entry = _entry(len(self.timestamps))
        return ProviderCall(
            payload=DeterministicAnalyzer(SignalsConfig()).analyze_entry(entry),
            provider=self.name,
            model_id="test-model",
            latency_ms=1,
        )


def _engine(provider, *, interval: float) -> IntelligenceEngine:
    return IntelligenceEngine(
        settings=Settings.model_construct(ai_min_interval_seconds=interval),
        signals=SignalsConfig(),
        client=object(),
        providers=[provider],
    )


async def test_calls_to_one_provider_are_spaced():
    provider = _Recording()
    engine = _engine(provider, interval=0.2)

    await engine.analyze(_entry(1))
    await engine.analyze(_entry(2))

    assert len(provider.timestamps) == 2
    gap = provider.timestamps[1] - provider.timestamps[0]
    assert gap >= 0.2, f"calls were only {gap:.3f}s apart"
    assert engine.stats.paced_wait_seconds > 0


async def test_concurrent_workers_queue_instead_of_bursting():
    provider = _Recording()
    engine = _engine(provider, interval=0.2)

    await asyncio.gather(*(engine.analyze(_entry(i)) for i in range(3)))

    assert len(provider.timestamps) == 3
    gaps = [b - a for a, b in zip(provider.timestamps, provider.timestamps[1:])]
    assert all(gap >= 0.15 for gap in gaps), gaps


async def test_interval_zero_disables_pacing():
    provider = _Recording()
    engine = _engine(provider, interval=0)

    started = time.monotonic()
    await engine.analyze(_entry(1))
    await engine.analyze(_entry(2))

    assert engine.stats.paced_wait_seconds == 0
    assert time.monotonic() - started < 1.0
