"""A 503 from Gemini is transient capacity, not a broken item.

Measured against the live API: the same prompt returned 503 and then succeeded
seconds later. Letting the 503 bubble up cost the discovery its analysis entirely and
counted a strike towards the provider's cooldown, which is how a whole live run
ended up on the deterministic floor.
"""

from __future__ import annotations

import pytest

from ai_radar.intelligence.base import ProviderError
from ai_radar.intelligence.gemini import GeminiProvider


class _Response:
    def __init__(self, status: int, data=None) -> None:
        self.status = status
        self.data = data if data is not None else {}
        self.retry_after = None


class _Scripted:
    """Returns the scripted statuses in order, recording every request."""

    def __init__(self, statuses: list[int]) -> None:
        self.statuses = list(statuses)
        self.calls = 0

    async def post_json(self, url: str, **_kwargs) -> _Response:
        self.calls += 1
        status = self.statuses[min(self.calls - 1, len(self.statuses) - 1)]
        return _Response(status)


def _provider(client) -> GeminiProvider:
    return GeminiProvider(client, "test-key", pinned_model="gemini-test")


async def test_a_single_503_is_retried_before_giving_up():
    client = _Scripted([503, 503, 503])
    provider = _provider(client)

    with pytest.raises(ProviderError) as caught:
        await provider.analyze("prompt")

    assert caught.value.kind == "unavailable"
    assert client.calls == 3, "a 503 burst must use all three attempts"


async def test_a_503_then_a_400_is_reported_as_a_bad_request():
    client = _Scripted([503, 400])
    provider = _provider(client)

    with pytest.raises(ProviderError) as caught:
        await provider.analyze("prompt")

    assert caught.value.kind == "invalid_response"
    assert caught.value.status == 400
    assert client.calls == 2


async def test_a_400_is_never_retried():
    client = _Scripted([400])
    provider = _provider(client)

    with pytest.raises(ProviderError) as caught:
        await provider.analyze("prompt")

    assert caught.value.kind == "invalid_response"
    assert client.calls == 1
