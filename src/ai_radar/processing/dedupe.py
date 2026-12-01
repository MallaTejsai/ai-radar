"""Deterministic de-duplication within a batch.

Three keys are used, in this order:

1. ``canonical_key`` - exact artefact identity (same URL, or same upstream release id).
2. ``title_fingerprint`` - the same headline republished on a different URL.
3. Headline token overlap - the same story rewritten by another publication
   ("OpenAI launches GPT-5.1 with better coding" vs "OpenAI's GPT-5.1 brings
   improved coding"). Only same-category, same-version headlines are merged.

No embeddings, no fuzzy model calls: the specification asks for deterministic
deduplication first, and a wrong merge is worse than a missed one because it
attaches evidence to the wrong claim.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..models.core import Category
from ..models.discovery import NormalizedEntry
from .canonical import title_similarity, version_token

#: Token overlap at which two differently-worded headlines are the same story.
NEAR_DUPLICATE_SIMILARITY = 0.8


@dataclass(slots=True)
class DedupeResult:
    unique: list[NormalizedEntry] = field(default_factory=list)
    duplicates: list[NormalizedEntry] = field(default_factory=list)
    #: unique entry key -> additional entries considered the same discovery.
    merged: dict[str, list[NormalizedEntry]] = field(default_factory=dict)
    #: How many of ``duplicates`` were caught by headline similarity rather than
    #: by an exact key. Reported so the check is visible in the run log.
    near_duplicates: int = 0

    @property
    def removed(self) -> int:
        return len(self.duplicates)


def dedupe_batch(entries: list[NormalizedEntry]) -> DedupeResult:
    """Collapse duplicates inside one batch, preserving first-seen order."""
    result = DedupeResult()
    by_key: dict[str, NormalizedEntry] = {}
    by_fingerprint: dict[str, str] = {}
    by_category: dict[Category, list[NormalizedEntry]] = {}

    for entry in entries:
        existing_key = by_key.get(entry.canonical_key)
        if existing_key is not None:
            result.duplicates.append(entry)
            result.merged.setdefault(existing_key.canonical_key, []).append(entry)
            continue

        # Same headline from another source: merge rather than create.
        fingerprint_owner = by_fingerprint.get(entry.title_fingerprint)
        if fingerprint_owner is not None and _same_category(
            by_key[fingerprint_owner], entry
        ):
            result.duplicates.append(entry)
            result.merged.setdefault(fingerprint_owner, []).append(entry)
            continue

        twin = _near_duplicate(entry, by_category.get(entry.category, []))
        if twin is not None:
            result.duplicates.append(entry)
            result.near_duplicates += 1
            result.merged.setdefault(twin.canonical_key, []).append(entry)
            continue

        by_key[entry.canonical_key] = entry
        by_fingerprint.setdefault(entry.title_fingerprint, entry.canonical_key)
        by_category.setdefault(entry.category, []).append(entry)
        result.unique.append(entry)

    return result


def _near_duplicate(
    entry: NormalizedEntry, candidates: list[NormalizedEntry]
) -> NormalizedEntry | None:
    """The already-kept entry this one re-reports, if any.

    A different version number is never merged: that is a genuinely new release
    of a known product, and it must survive as its own discovery.
    """
    version = version_token(entry.title)
    for candidate in candidates:
        other = version_token(candidate.title)
        if version and other and version != other:
            continue
        if title_similarity(entry.title, candidate.title) >= NEAR_DUPLICATE_SIMILARITY:
            return candidate
    return None


def _same_category(left: NormalizedEntry, right: NormalizedEntry) -> bool:
    """Only merge same-category headlines.

    A generic headline such as "Introducing our new model" can legitimately be
    reused by two vendors; merging across categories would attach one vendor's
    evidence to another's claim.
    """
    return left.category == right.category


def merge_evidence(primary: NormalizedEntry, others: list[NormalizedEntry]) -> list[NormalizedEntry]:
    """Return the primary entry followed by distinct corroborating entries."""
    seen: set[str] = set()
    merged: list[NormalizedEntry] = []
    for candidate in [primary, *others]:
        marker = f"{candidate.canonical_key}|{candidate.canonical_url}"
        if marker in seen:
            continue
        seen.add(marker)
        merged.append(candidate)
    return merged
