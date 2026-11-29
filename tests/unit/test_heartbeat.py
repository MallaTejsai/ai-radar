"""Schedule-aware staleness.

A fixed "now minus N minutes" test would page the owner every morning at 06:45,
because the research window deliberately closes at 22:00 IST. These tests pin the
slot-based rule and the grace period for a late GitHub cron start.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ai_radar.operations import heartbeat as hb
from ai_radar.operations.heartbeat import HeartbeatReporter

IST = timezone(timedelta(hours=5, minutes=30))


def ist(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=IST).astimezone(timezone.utc)


LAST_EVENING = ist(2026, 11, 23, 22, 30)


def _reporter() -> HeartbeatReporter:
    # _is_stale is pure; the repository and HTTP client are irrelevant here.
    return HeartbeatReporter(None, None)  # type: ignore[arg-type]


def _set_now(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(hb, "utcnow", lambda: moment)


def test_overnight_gap_is_not_stale(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 6, 45))  # maintenance job
    assert _reporter()._is_stale(LAST_EVENING) is False


def test_the_newest_slot_gets_a_grace_period(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 8, 35))  # 35 minutes after the 08:00 slot
    assert _reporter()._is_stale(LAST_EVENING) is False


def test_a_missed_morning_slot_is_stale_after_the_grace_period(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 9, 31))  # the 08:00 slot is 91 minutes overdue
    assert _reporter()._is_stale(LAST_EVENING) is True


def test_a_fresh_morning_run_is_healthy(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 9, 0))
    assert _reporter()._is_stale(ist(2026, 11, 24, 8, 32)) is False


def test_a_missed_evening_slot_is_stale_before_the_window_reopens(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 6, 45))
    # Last success 18:30 the previous day, so 21:30 and 22:30 are missing.
    assert _reporter()._is_stale(ist(2026, 11, 23, 18, 30)) is True


def test_no_successful_run_is_stale():
    assert _reporter()._is_stale(None) is True


def test_an_iso_string_is_accepted(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 7, 0))
    assert _reporter()._is_stale(LAST_EVENING.isoformat()) is False


def test_an_unparseable_string_is_treated_as_missing(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 7, 0))
    assert _reporter()._is_stale("not a date") is True


@pytest.mark.parametrize("hour,minute", [(22, 31), (23, 59)])
def test_after_the_last_slot_a_missing_run_is_stale(monkeypatch, hour, minute):
    _set_now(monkeypatch, ist(2026, 11, 24, hour, minute))
    assert _reporter()._is_stale(ist(2026, 11, 24, 20, 30)) is True


# ----------------------------------------------------------------- provider health
#
# The deterministic floor is written with ok=false / error_kind='fallback' so it
# stays visible in provider_usage. It is not a failed outbound request and must
# not be reported as one.

from ai_radar.operations.heartbeat import _provider_summary  # noqa: E402


class _HealthRepo:
    def __init__(self, health: dict[str, dict[str, int]]) -> None:
        self._health = health
        self.saved: dict[str, object] = {}

    async def overview(self) -> dict[str, object]:
        return {}

    async def provider_health(self, hours: int = 24) -> dict[str, dict[str, int]]:
        return self._health

    async def set_state(self, key: str, value: object) -> None:
        self.saved[key] = value


def test_provider_summary_counts_outbound_failures():
    assert _provider_summary({"successes": 3, "failures": 1, "fallbacks": 0}) == "3ok/1err"


def test_provider_summary_separates_the_deterministic_floor():
    assert _provider_summary({"successes": 0, "failures": 0, "fallbacks": 40}) == "0ok/0err/40fb"


def test_provider_summary_tolerates_missing_keys():
    assert _provider_summary({"successes": 2}) == "2ok/0err"


async def test_snapshot_does_not_report_a_fallback_as_a_failure(monkeypatch):
    _set_now(monkeypatch, ist(2026, 11, 24, 9, 0))
    repo = _HealthRepo(
        {
            "gemini": {"successes": 2, "failures": 1, "fallbacks": 0},
            "deterministic": {"successes": 0, "failures": 0, "fallbacks": 40},
        }
    )
    snapshot = await HeartbeatReporter(repo, None).snapshot()  # type: ignore[arg-type]
    assert snapshot.providers["gemini"] == "2ok/1err"
    assert snapshot.providers["deterministic"] == "0ok/0err/40fb"
