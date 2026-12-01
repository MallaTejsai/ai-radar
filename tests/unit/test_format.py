"""Telegram alert rendering: the fixed short "AI Update" format."""

from __future__ import annotations

from datetime import datetime, timezone

from ai_radar.notifications.format import (
    build_alert_message,
    esc,
    esc_attr,
    format_ist_clock,
)


def row(**overrides) -> dict:
    payload = {
        "title": "Introducing Model X",
        "category": "ai_models",
        "priority_label": "4/5",
        "priority_score": 72,
        "confidence": 0.94,
        "pricing_status": "FREE_TIER",
        "pricing_restricted": False,
        "published_at": datetime(2026, 11, 23, 6, 0, tzinfo=timezone.utc),
        "url": "https://example.com/model-x",
        "source_name": "OpenAI News",
        "verdict": "CONFIRMED",
        "summary": "fallback summary",
        "is_update": False,
        "verification": {},
        "analysis": {
            "summary": "A new model with long context support.",
            "what_is_new": "Long context and agentic coding.",
            "why_it_matters": "Cheaper long-document work.",
            "practical_use_case": "Summarise a large repository.",
            "capabilities": ["long context", "agentic coding"],
        },
    }
    payload.update(overrides)
    return payload


def test_escape_handles_all_html_metacharacters():
    assert esc("a < b & c > d") == "a &lt; b &amp; c &gt; d"


def test_greeting_uses_the_ist_notification_time():
    # 04:30 UTC is 10:00 IST. The greeting must be the IST wall clock.
    now = datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)
    message = build_alert_message(row(), now=now)
    assert message.startswith("Hi, it was 10:00 AM")


def test_greeting_handles_midnight_and_noon_in_ist():
    midnight = datetime(2026, 12, 1, 18, 30, tzinfo=timezone.utc)  # 00:00 IST
    noon = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)  # 12:00 IST
    assert format_ist_clock(midnight) == "12:00 AM"
    assert format_ist_clock(noon) == "12:00 PM"


def test_message_has_the_exact_required_structure():
    now = datetime(2026, 12, 1, 4, 30, tzinfo=timezone.utc)
    message = build_alert_message(row(), now=now)
    lines = message.splitlines()
    assert lines[0] == "Hi, it was 10:00 AM"
    assert lines[1] == ""
    assert lines[2] == "<b>AI Update</b>"
    assert "Long context and agentic coding." in message
    assert (
        'Source: <a href="https://example.com/model-x">https://example.com/model-x</a>'
        in message
    )


def test_message_stays_short_and_has_no_debug_sections():
    message = build_alert_message(row())
    for fragment in ("4/5", "confidence", "Pricing / licence", "Verdict", "Why it matters"):
        assert fragment not in message
    assert len(message) < 700


def test_analysis_what_is_new_is_preferred_over_the_summary():
    message = build_alert_message(row())
    body = message.split("<b>AI Update</b>", 1)[1]
    assert "Long context and agentic coding." in body


def test_missing_analysis_falls_back_to_the_collected_summary():
    message = build_alert_message(row(analysis=None))
    assert "fallback summary" in message
    assert "<b>AI Update</b>" in message


def test_verified_availability_is_stated_but_unknown_availability_is_not_invented():
    available = build_alert_message(row(verification={"availability_check": "CONFIRMED"}))
    assert "Available now." in available
    unknown = build_alert_message(row(verification={"availability_check": "INSUFFICIENT"}))
    assert "Available now" not in unknown


def test_update_is_explicitly_labeled_and_never_presented_as_new():
    message = build_alert_message(row(is_update=True, supersedes_title="Model X 1.0"))
    assert "Update to" in message
    assert "Model X 1.0" in message


def test_hostile_content_is_escaped_not_executed():
    # With no analysis the headline is the description, so it must be escaped too.
    message = build_alert_message(
        row(
            title="<script>alert(1)</script>",
            source_name="<b>evil</b>",
            summary="",
            analysis=None,
        )
    )
    assert "<script>" not in message
    assert "&lt;script&gt;" in message


def test_message_is_truncated_below_the_telegram_limit():
    long_text = "word " * 2000
    message = build_alert_message(
        row(summary="", analysis={"summary": long_text, "what_is_new": long_text}),
        max_length=600,
    )
    assert len(message) <= 600
    assert "<b>AI Update</b>" in message


def test_only_http_urls_become_links():
    message = build_alert_message(row(url="javascript:alert(1)"))
    assert "javascript:" not in message
    assert "<a href" not in message
    assert "Source:" not in message


def test_attribute_escape_quotes_urls_inside_href():
    # A text-node escape leaves `"` intact, which would close the attribute early
    # and make Telegram reject the whole message permanently for that item.
    quote_url = 'https://example.com/a"b?x=1&y=2'
    message = build_alert_message(row(url=quote_url))
    assert 'href="https://example.com/a&quot;b?x=1&amp;y=2"' in message


def test_esc_attr_escapes_quotes():
    assert esc_attr('/a"b') == "/a&quot;b"


def test_html_tags_stay_balanced_after_truncation():
    message = build_alert_message(
        row(analysis={"what_is_new": "A very long sentence. " * 400}),
        max_length=400,
    )
    assert message.count("<b>") == message.count("</b>")
    assert message.count("<a ") == message.count("</a>")
