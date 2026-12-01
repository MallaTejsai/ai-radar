"""Freshness policy: 30-day window, 7-day priority."""

from __future__ import annotations

from datetime import timedelta

from ai_radar.models.core import Category, PricingStatus, SourceTier, Verdict
from ai_radar.processing.filter import decide
from ai_radar.processing.scoring import score_priority
from ai_radar.settings import load_config
from ai_radar.utils.timeutil import utcnow
from support.helpers import make_entry


def test_policy_window_is_thirty_days():
    config = load_config()
    assert config.policy.limits.max_age_days == 30
    assert config.max_age_days == 30


def test_entry_inside_the_window_is_kept_and_older_is_rejected():
    signals = load_config().scoring.signals
    recent = make_entry(
        title="Introducing a new coding model",
        published_at=utcnow() - timedelta(days=29),
    )
    old = make_entry(
        title="Introducing an older coding model",
        published_at=utcnow() - timedelta(days=31),
    )
    assert decide(recent, signals=signals).keep
    decision = decide(old, signals=signals)
    assert not decision.keep
    assert decision.reason == "older_than_backlog_window"


def test_seven_day_old_story_outranks_a_thirty_day_old_one():
    config = load_config().scoring
    common = dict(
        category=Category.AI_MODELS,
        text="Introducing a new model with agentic reasoning",
        pricing_status=PricingStatus.FREE_TIER,
        verdict=Verdict.CONFIRMED,
        tiers={SourceTier.A},
        distinct_domains=1,
    )
    this_week = score_priority(
        published_at=utcnow() - timedelta(days=3), config=config, **common
    )
    this_month = score_priority(
        published_at=utcnow() - timedelta(days=20), config=config, **common
    )
    assert this_week.total > this_month.total
    assert "this week" in this_week.by_name["novelty"].rationale
    assert "this month" in this_month.by_name["novelty"].rationale
