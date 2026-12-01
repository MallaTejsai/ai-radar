"""Daily digest assembly."""

from __future__ import annotations

from datetime import date

from ai_radar.reporting.digest import DigestBuilder, fit_html


def row(**overrides) -> dict:
    payload = {
        "canonical_key": "url:abc",
        "title": "Introducing Model X",
        "category": "ai_models",
        "priority_score": 72,
        "priority_label": "4/5",
        "pricing_status": "FREE_TIER",
        "url": "https://example.com/model-x",
        "source_name": "OpenAI News",
        "already_alerted": False,
        "analysis": {"practical_use_case": "Summarise a large repository."},
    }
    payload.update(overrides)
    return payload


def test_empty_digest_is_honest():
    content = DigestBuilder().build([], digest_date=date(2026, 11, 23))
    assert content.honest_empty is True
    assert content.top_count == 0
    assert "No discovery met the evidence bar" in content.text
    assert "reported honestly" in content.text


def test_digest_lists_the_top_five():
    rows = [row(canonical_key=f"url:{i}", title=f"Story {i}", priority_score=90 - i) for i in range(8)]
    content = DigestBuilder().build(rows, digest_date=date(2026, 11, 23))
    assert content.top_count == 5
    assert content.discovery_keys[:2] == ["url:0", "url:1"]
    assert "Story 0" in content.text
    assert "3 more confirmed discoveries" in content.text


def test_digest_sorts_by_priority():
    rows = [row(title="Low", priority_score=41, canonical_key="a"), row(title="High", priority_score=95, canonical_key="b")]
    content = DigestBuilder().build(rows, digest_date=date(2026, 11, 23))
    assert content.text.index("High") < content.text.index("Low")


def test_digest_item_answers_availability_significance_and_licence():
    """A digest entry must stand on its own, not just name the release."""
    content = DigestBuilder().build(
        [
            row(
                verification={"availability_check": "CONFIRMED"},
                analysis={
                    "why_it_matters": "It makes long-context work cheap.",
                    "license_note": "Apache-2.0",
                },
            )
        ],
        digest_date=date(2026, 11, 23),
    )
    assert "Available" in content.text
    assert "Why it matters: It makes long-context work cheap." in content.text
    assert "Licence: Apache-2.0" in content.text


def test_digest_marks_already_alerted_items():
    content = DigestBuilder().build(
        [row(already_alerted=True)], digest_date=date(2026, 11, 23)
    )
    assert "✓" in content.text


def test_digest_has_the_required_sections():
    # Two rows per category: the top five consume the first of each, so every
    # section still has a discovery of its own to show.
    rows = [
        row(canonical_key="m1", category="ai_models", title="Model release", priority_score=95),
        row(canonical_key="c1", category="ai_coding_tools", title="Coding tool", priority_score=94),
        row(canonical_key="f1", category="image_video_ai", title="Free image model",
            pricing_status="FREE", priority_score=93),
        row(canonical_key="i1", category="ai_industry_updates", title="Funding round",
            priority_score=92),
        row(canonical_key="u1", category="ai_models", title="Filler finding", priority_score=91),
        row(canonical_key="m2", category="ai_models", title="Second model", priority_score=60),
        row(canonical_key="c2", category="ai_coding_tools", title="Second tool", priority_score=59),
        row(canonical_key="f2", category="image_video_ai", title="Second free model",
            pricing_status="FREE", priority_score=58),
        row(canonical_key="i2", category="ai_industry_updates", title="Second round",
            priority_score=57),
    ]
    text = DigestBuilder().build(rows, digest_date=date(2026, 11, 23)).text
    assert "Top discoveries" in text
    assert "Important model releases" in text
    assert "Best AI coding tools" in text
    assert "Useful free / open-source findings" in text
    assert "Significant industry developments" in text
    assert "Recommendation" in text


def test_digest_never_repeats_a_discovery_across_sections():
    """A digest that lists the same release three times wastes the reader's time.

    "Top discoveries", the category section and the free/open-source section each
    selected independently, so one free model appeared three times in one message.
    """
    rows = [
        row(canonical_key=f"k{i}", title=f"Story {i}", category="ai_models",
            pricing_status="FREE", priority_score=90 - i)
        for i in range(9)
    ]
    text = DigestBuilder().build(rows, digest_date=date(2026, 11, 23)).text
    for i in range(9):
        assert text.count(f"<b>Story {i}</b>") == 1, f"Story {i} repeated"


def test_recommendation_prefers_a_free_finding():
    rows = [
        row(canonical_key="paid", title="Expensive tool", pricing_status="PAID", priority_score=99),
        row(canonical_key="free", title="Free tool", pricing_status="FREE", priority_score=50,
            analysis={"practical_use_case": "Automate a weekly report."}),
    ]
    text = DigestBuilder().build(rows, digest_date=date(2026, 11, 23)).text
    recommendation = text.split("Recommendation", 1)[1]
    assert "Free tool" in recommendation


def test_digest_respects_the_telegram_length_limit():
    rows = [row(canonical_key=f"k{i}", title="Very long headline " * 10, priority_score=90) for i in range(20)]
    content = DigestBuilder().build(rows, digest_date=date(2026, 11, 23))
    assert len(content.text) <= 3800


def test_digest_escapes_html_in_titles():
    content = DigestBuilder().build([row(title="<b>bold</b> claim")], digest_date=date(2026, 11, 23))
    assert "<b>bold</b>" not in content.text
    assert "&lt;b&gt;" in content.text


def test_fit_html_closes_tags_instead_of_slicing_through_one():
    """Telegram 400s the whole digest on one unclosed start tag.

    2026-12-01: the scheduled digest failed with "can't parse entities: Unclosed
    start tag at byte offset 3752" because the rendered text was sliced blindly.
    """
    text = '<b>Header</b>\n<a href="https://example.com/a-very-long-path">source</a>'
    out = fit_html(text, 40)
    assert len(out) <= 40
    assert out.count("<b>") == out.count("</b>")
    assert out.count("<a ") == out.count("</a>")
    assert not out.endswith("<")


def test_digest_stays_balanced_at_the_length_limit():
    rows = [
        row(
            canonical_key=f"k{i}",
            title="Very long headline " * 10,
            url=f"https://example.com/very/long/path/segment/{i}",
            priority_score=90,
        )
        for i in range(20)
    ]
    text = DigestBuilder().build(rows, digest_date=date(2026, 11, 23)).text
    assert len(text) <= 3800
    assert text.count("<b>") == text.count("</b>")
    assert text.count("<a ") == text.count("</a>")
