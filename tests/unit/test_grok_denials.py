"""xAI answers 403 for a valid key whose team has no credits.

Reporting that as "rejected the API key" sends the owner to rotate a key that is
already correct, and reporting it as ``unavailable`` makes the router retry it for
every item in the run. Both are wrong: it is a quota condition, permanent for the
run, and the message must say what to fix.

The exact body was captured from the live API:
``{"code":"permission-denied","error":"Your newly created team doesn't have any
credits or licenses yet."}`` - reported by ``SafeHttpClient`` as a ``FetchError``
carrying only the status.
"""

from __future__ import annotations

import pytest

from ai_radar.intelligence.base import ProviderError
from ai_radar.intelligence.grok import GrokProvider
from ai_radar.utils.net import FetchError


class _DeniedClient:
    """Every request fails with one status; records how often it was tried."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.calls = 0

    def _raise(self, url: str) -> None:
        self.calls += 1
        raise FetchError(f"HTTP {self.status} from {url}", status=self.status)

    async def get(self, url: str, **_kwargs):
        self._raise(url)

    async def post_json(self, url: str, **_kwargs):
        self._raise(url)


async def test_a_key_without_credits_is_a_quota_problem_and_says_so():
    provider = GrokProvider(_DeniedClient(403), "xai-not-a-real-key")

    with pytest.raises(ProviderError) as caught:
        await provider.resolve_model()

    assert caught.value.kind == "quota"
    assert caught.value.status == 403
    assert "credits" in str(caught.value)
    assert "rejected the API key" not in str(caught.value)


async def test_a_rejected_key_is_still_reported_as_auth():
    provider = GrokProvider(_DeniedClient(401), "xai-not-a-real-key")

    with pytest.raises(ProviderError) as caught:
        await provider.resolve_model()

    assert caught.value.kind == "auth"
    assert caught.value.status == 401


async def test_a_403_during_analysis_is_not_retried_as_unavailable():
    """``unavailable`` is retryable; a billing block is not."""
    client = _DeniedClient(403)
    provider = GrokProvider(client, "xai-not-a-real-key", model="grok-3-mini")

    with pytest.raises(ProviderError) as caught:
        await provider.analyze("Summarise this item.")

    assert caught.value.kind == "quota"
    assert caught.value.retryable is False
    assert client.calls == 1, "a permanent failure must not be retried"
