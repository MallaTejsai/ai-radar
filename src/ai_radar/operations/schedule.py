"""Schedule policy validation: the IST intent versus the UTC crons GitHub runs.

GitHub Actions only understands UTC, while the product schedule is written in
IST. Every cron in ``.github/workflows`` is therefore a conversion of an IST
wall-clock time, and a silent mistake there (a :30 that became :00) shifts the
whole day by half an hour. This module recomputes the conversion from the policy
file and reports any mismatch.

IST is UTC+05:30 all year (no DST), so a fixed winter date is a safe reference.
"""

from __future__ import annotations

from datetime import datetime

from ..settings import Policy
from ..utils.timeutil import IST, to_utc


def ist_clock_to_utc(clock: str) -> tuple[int, int]:
    """Convert an ``HH:MM`` IST clock time to ``(hour, minute)`` UTC."""
    hour_text, _, minute_text = clock.partition(":")
    moment = datetime(2026, 1, 15, int(hour_text), int(minute_text or 0), tzinfo=IST)
    converted = to_utc(moment)
    return converted.hour, converted.minute


def _cron_start(cron: str) -> tuple[int, int]:
    """``(hour, minute)`` of the first hour a cron fires, e.g. ``30 2-16 * * *``."""
    fields = cron.split()
    minute = int(fields[0])
    hour = int(fields[1].split("-")[0].split(",")[0])
    return hour, minute


def _cron_end_hour(cron: str) -> int | None:
    span = cron.split()[1]
    if "-" not in span:
        return None
    return int(span.split("-")[-1])


def audit_timezone(policy: Policy) -> list[str]:
    """Return every IST -> UTC conversion the policy and workflows disagree on."""
    problems: list[str] = []
    schedule = policy.schedule
    entries = (
        ("research", schedule.research.cron_utc, schedule.research.window_ist_start),
        ("digest", schedule.digest.cron_utc, schedule.digest.window_ist_start),
        ("backup", schedule.backup.cron_utc, schedule.backup.window_ist_start),
        ("maintenance", schedule.maintenance.cron_utc, schedule.maintenance.window_ist_start),
    )
    for name, cron, clock in entries:
        if not clock:
            continue
        expected = ist_clock_to_utc(clock)
        actual = _cron_start(cron)
        if actual != expected:
            problems.append(
                f"{name}: {clock} IST is {expected[0]:02d}:{expected[1]:02d} UTC "
                f"but the cron is {cron!r}"
            )

    research = schedule.research
    end_hour = _cron_end_hour(research.cron_utc)
    if research.window_ist_end and end_hour is not None:
        expected_end = ist_clock_to_utc(research.window_ist_end)
        minute = int(research.cron_utc.split()[0])
        if (end_hour, minute) != expected_end:
            problems.append(
                f"research window end: {research.window_ist_end} IST is "
                f"{expected_end[0]:02d}:{expected_end[1]:02d} UTC but the cron ends "
                f"at {end_hour:02d}:{minute:02d} UTC"
            )
    return problems
