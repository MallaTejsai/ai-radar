"""Shared pytest fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from ai_radar.settings import load_config  # noqa: E402
from support.fakes import FakeRepository, FakeTelegram  # noqa: E402
from support.helpers import make_entry, make_raw, mock_client  # noqa: E402,F401 - re-exported


@pytest.fixture(scope="session")
def config():
    return load_config()


@pytest.fixture
def fake_repo():
    return FakeRepository()


@pytest.fixture
def fake_telegram():
    return FakeTelegram()
