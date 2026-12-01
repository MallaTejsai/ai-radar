"""Product identity: versions, entities and headline similarity."""

from __future__ import annotations

from ai_radar.models.core import Category
from ai_radar.processing.canonical import (
    entity_key,
    entity_tokens,
    title_similarity,
    version_token,
)
from ai_radar.processing.dedupe import dedupe_batch
from support.helpers import make_entry


def test_version_token_detects_release_numbers():
    assert version_token("Introducing GPT-5.1") == "5.1"
    assert version_token("Claude Sonnet 4.5 is now available") == "4.5"
    assert version_token("vLLM v0.11.0 released") == "0.11.0"
    assert version_token("A new model for coding") == ""


def test_entity_is_identical_across_versions_and_announcement_wording():
    assert entity_key("Introducing GPT-5") == entity_key("GPT-5.1 is now available")


def test_entity_separates_different_products():
    assert entity_key("Introducing Claude Sonnet 4.5") != entity_key("Introducing GPT-5.1")


def test_entity_is_stable_and_has_no_version_words():
    tokens = entity_tokens("Introducing Claude Sonnet 4.5")
    assert "4.5" not in tokens
    assert "introducing" not in tokens
    assert tokens[:2] == ["claude", "sonnet"]
    assert entity_key("Introducing Claude Sonnet 4.5") == entity_key(
        "Introducing Claude Sonnet 4.5"
    )


def test_entity_is_empty_without_enough_identity():
    assert entity_key("News") == ""
    assert entity_key("") == ""


def test_title_similarity_recognises_a_rewritten_headline():
    same = title_similarity(
        "Claude Sonnet 4.5 is now available", "Introducing Claude Sonnet 4.5"
    )
    assert same == 1.0
    different = title_similarity(
        "Claude Sonnet 4.5 is now available", "Mistral releases a new coding model"
    )
    assert different < 0.5


def test_batch_dedupe_merges_a_rewritten_headline_without_merging_a_new_version():
    publisher = make_entry(
        title="Introducing Claude Sonnet 4.5",
        url="https://anthropic.example/news/45",
        category=Category.AI_MODELS,
    )
    republished = make_entry(
        title="Claude Sonnet 4.5 is now available",
        url="https://news.example/claude-45",
        category=Category.AI_MODELS,
    )
    newer = make_entry(
        title="Introducing Claude Sonnet 5",
        url="https://anthropic.example/news/5",
        category=Category.AI_MODELS,
    )
    result = dedupe_batch([publisher, republished, newer])
    kept = {entry.title for entry in result.unique}
    assert publisher.title in kept
    assert newer.title in kept
    assert republished.title not in kept
    assert result.near_duplicates == 1
