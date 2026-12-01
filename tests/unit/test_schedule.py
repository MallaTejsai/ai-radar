"""Scheduler policy: the IST intent converts exactly to the UTC crons."""

from __future__ import annotations

from datetime import datetime

from ai_radar.operations.schedule import audit_timezone, ist_clock_to_utc
from ai_radar.settings import load_config
from ai_radar.utils.timeutil import IST, research_slots_between


def test_ist_times_convert_to_the_required_utc_values():
    # The product schedule is written in IST; GitHub only understands UTC.
    assert ist_clock_to_utc("06:45") == (1, 15)   # maintenance
    assert ist_clock_to_utc("08:00") == (2, 30)   # first research slot
    assert ist_clock_to_utc("22:00") == (16, 30)  # last research slot
    assert ist_clock_to_utc("22:35") == (17, 5)   # daily digest
    assert ist_clock_to_utc("23:00") == (17, 30)  # weekly backup


def test_policy_and_workflow_crons_agree_with_the_ist_intent():
    assert audit_timezone(load_config().policy) == []


def test_hourly_research_window_has_fifteen_slots_per_ist_day():
    day_start = datetime(2026, 12, 1, 0, 0, tzinfo=IST)
    slots = research_slots_between(day_start, day_start.replace(hour=23, minute=59))
    assert len(slots) == 15
    assert slots[0].strftime("%H:%M") == "02:30"
    assert slots[-1].strftime("%H:%M") == "16:30"


def test_audit_flags_a_cron_that_drifted_by_thirty_minutes():
    policy = load_config().policy.model_copy(deep=True)
    policy.schedule.research.cron_utc = "0 2-16 * * *"
    problems = audit_timezone(policy)
    assert problems
    assert "research" in problems[0]
