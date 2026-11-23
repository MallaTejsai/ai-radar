"""Telegram client error classification.

`doctor` must print a readable FAIL for a bad token, not a traceback, and the
token must never survive in the error text.
"""

from __future__ import annotations

import httpx
import pytest

from ai_radar.notifications import TelegramClient, TelegramError
from support.helpers import mock_client

TOKEN = "123456789:AAFakeTokenForRedactionTestOnly_1234567890"


def _client(handler) -> TelegramClient:
    return TelegramClient(mock_client(handler), TOKEN, "424242")


async def test_get_me_returns_the_bot_identity():
    telegram = _client(
        lambda request: httpx.Response(
            200, json={"ok": True, "result": {"username": "ai_radar_bot"}}
        )
    )
    assert (await telegram.get_me())["username"] == "ai_radar_bot"


@pytest.mark.parametrize("status", [401, 404])
async def test_bad_credentials_are_unauthorized_not_a_traceback(status):
    telegram = _client(lambda request: httpx.Response(status, json={"ok": False}))

    with pytest.raises(TelegramError) as excinfo:
        await telegram.get_me()

    assert excinfo.value.kind == "unauthorized"
    assert "AAFakeToken" not in str(excinfo.value)


async def test_upstream_failure_is_unavailable():
    telegram = _client(lambda request: httpx.Response(503, text="unavailable"))

    with pytest.raises(TelegramError) as excinfo:
        await telegram.get_me()

    assert excinfo.value.kind == "unavailable"


async def test_http_200_with_ok_false_is_reported():
    telegram = _client(
        lambda request: httpx.Response(
            200, json={"ok": False, "description": "Unauthorized"}
        )
    )

    with pytest.raises(TelegramError) as excinfo:
        await telegram.get_me()

    assert "Unauthorized" in str(excinfo.value)
