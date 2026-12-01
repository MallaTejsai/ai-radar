"""Daily digest rendering.

The digest is built from stored, CONFIRMED discoveries only - never from a raw
feed and never from a PARTIAL verdict. Each item is marked when it was already
sent as an hourly alert, so the digest complements the alerts instead of
repeating them verbatim.
"""

from __future__ import annotations

import re

from datetime import date
from typing import Any, Mapping, Sequence

from ..models.backup import DigestContent
from ..notifications.format import (
    AVAILABILITY_LABEL,
    PRIORITY_ICON,
    PRICING_LABEL,
    build_digest_header,
    esc,
    esc_attr,
)
from ..utils.text import truncate
from ..utils.timeutil import today_ist, to_ist, utcnow

MAX_TELEGRAM_LENGTH = 3800

#: Tags this module emits. A truncated message must close exactly these, because
#: Telegram rejects the whole send when one start tag is left unclosed (400,
#: "can't parse entities: Unclosed start tag").
_TRACKED_TAGS = frozenset({"b", "i", "u", "s", "a", "code", "pre"})
_TAG_PATTERN = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)([^>]*)>")


def _safe_cut(text: str, limit: int) -> str:
    """Cut ``text`` at ``limit`` without splitting a tag or an entity."""
    cut = max(0, min(limit, len(text)))
    last_open = text.rfind("<", 0, cut)
    last_close = text.rfind(">", 0, cut)
    if last_open > last_close:
        cut = last_open
    last_amp = text.rfind("&", 0, cut)
    last_semi = text.rfind(";", 0, cut)
    if last_amp > last_semi:
        cut = last_amp
    return text[:cut]


def _open_tags(fragment: str) -> list[str]:
    """Return the tags still open at the end of ``fragment``, in open order."""
    stack: list[str] = []
    for match in _TAG_PATTERN.finditer(fragment):
        closing, name = match.group(1) == "/", match.group(2).lower()
        if name not in _TRACKED_TAGS:
            continue
        if not closing:
            stack.append(name)
        elif stack and stack[-1] == name:
            stack.pop()
        elif name in stack:
            stack.remove(name)
    return stack


def fit_html(text: str, limit: int = MAX_TELEGRAM_LENGTH) -> str:
    """Trim rendered HTML to ``limit`` characters without breaking Telegram.

    A blind slice can land inside an ``<a href="...">`` tag, which Telegram
    rejects as an unclosed start tag and then drops the whole digest. This cuts
    only at a tag/entity boundary and appends the closers it removed.
    """
    if len(text) <= limit:
        return text
    prefix = _safe_cut(text, limit)
    while prefix:
        closers = "".join("</" + name + ">" for name in reversed(_open_tags(prefix)))
        if len(prefix) + len(closers) <= limit:
            return prefix + closers
        prefix = _safe_cut(text, limit - len(closers) - 1)
    return ""


def _title(row: Mapping[str, Any], limit: int = 90) -> str:
    return truncate(str(row.get("title") or "Untitled"), limit)


def _link(row: Mapping[str, Any]) -> str:
    url = str(row.get("url") or "")
    if not url.startswith(("http://", "https://")):
        return ""
    label = str(row.get("source_name") or "source")
    return f'<a href="{esc_attr(url)}">{esc(truncate(label, 28))}</a>'


def _summary_line(row: Mapping[str, Any], limit: int = 170) -> str:
    """One short sentence: what is new, else the summary. Never padded."""
    analysis = row.get("analysis") or {}
    if not isinstance(analysis, Mapping):
        analysis = {}
    text = str(
        analysis.get("what_is_new")
        or analysis.get("summary")
        or row.get("summary")
        or ""
    ).strip()
    return truncate(text, limit)


def _item(row: Mapping[str, Any], index: int | None = None) -> str:
    """Title, a one-line description and the original source link.

    The same short-description principle as the hourly alerts: enough to decide
    whether to follow the link, and no debug metadata.
    """
    prefix = f"{index}. " if index else "• "
    icon = PRIORITY_ICON.get(str(row.get("priority_label") or ""), "•")
    alerted = " ✓" if row.get("already_alerted") else ""
    updated = " · update" if row.get("is_update") else ""
    verification = row.get("verification") or {}
    availability = str(verification.get("availability_check") or "INSUFFICIENT")
    pricing = PRICING_LABEL.get(str(row.get("pricing_status") or "UNVERIFIED"), "Unverified")
    parts = [f"{prefix}{icon} <b>{esc(_title(row))}</b>{alerted}{updated}"]
    summary = _summary_line(row)
    if summary:
        parts.append(f"   {esc(summary)}")
    parts.append(
        f"   {esc(pricing)} · "
        f"{esc(AVAILABILITY_LABEL.get(availability, availability))} · "
        f"{esc(row.get('category') or '')}"
    )
    analysis = row.get("analysis") or {}
    why = str(analysis.get("why_it_matters") or "").strip()
    if why:
        parts.append(f"   Why it matters: {esc(truncate(why, 160))}")
    license_note = str(analysis.get("license_note") or "").strip()
    if license_note:
        parts.append(f"   Licence: {esc(truncate(license_note, 120))}")
    link = _link(row)
    if link:
        parts.append(f"   {link}")
    return "\n".join(parts)


class DigestBuilder:
    """Assembles the seven required digest sections."""

    def __init__(self, *, category_names: Mapping[str, str] | None = None) -> None:
        self._category_names = dict(category_names or {})

    def build(
        self, rows: Sequence[Mapping[str, Any]], *, digest_date: date | None = None
    ) -> DigestContent:
        digest_date = digest_date or today_ist()
        if not rows:
            return DigestContent(
                digest_date=digest_date,
                text=self._empty_text(digest_date),
                discovery_keys=[],
                top_count=0,
                honest_empty=True,
            )

        ordered = sorted(rows, key=lambda row: row.get("priority_score") or 0, reverse=True)
        header = build_digest_header()
        blocks: list[str] = [header, ""]
        # The header is part of the message, so it comes out of the budget too.
        budget = MAX_TELEGRAM_LENGTH - len(header) - 4

        def add(block: str) -> bool:
            nonlocal budget
            if len(block) + 2 > budget:
                return False
            blocks.append(block)
            budget -= len(block) + 2
            return True

        top = ordered[:5]

        def _key(item: Mapping[str, Any]) -> str:
            return str(item.get("canonical_key") or "")

        # Every discovery is rendered at most once. "Top discoveries" and the
        # category/free sections used to select independently, so a free top
        # finding appeared in all three and doubled the length of the message.
        shown: set[str] = set()
        add("<b>Top discoveries</b>")
        for index, row in enumerate(top, 1):
            if not add(_item(row, index)):
                break
            if _key(row):
                shown.add(_key(row))

        # The free/open-source view is cross-cutting, so it runs last: when it ran
        # in the middle it could consume the only unshown row of a later topical
        # section and drop that section from the digest entirely.
        sections: list[tuple[str, str]] = [
            ("ai_models", "Important model releases"),
            ("ai_coding_tools", "Best AI coding tools"),
            ("ai_research", "New research"),
            ("ai_industry_updates", "Significant industry developments"),
            ("__free__", "Useful free / open-source findings"),
        ]

        for section_key, heading in sections:
            if section_key == "__free__":
                subset = [
                    row
                    for row in ordered
                    if _key(row) not in shown
                    and str(row.get("pricing_status")) in {"FREE", "FREE_TIER", "OPEN_SOURCE"}
                ][:3]
            else:
                subset = [
                    row
                    for row in ordered
                    if _key(row) not in shown and str(row.get("category")) == section_key
                ][:3]
            if not subset:
                continue
            block_lines = [f"<b>{esc(heading)}</b>"]
            block_lines.extend(_item(row) for row in subset)
            if add("\n".join(block_lines)):
                for row in subset:
                    if _key(row):
                        shown.add(_key(row))

        recommendation = self._recommendation(ordered)
        if recommendation:
            add(f"<b>Recommendation</b>\n{esc(recommendation)}")

        links = [
            f'• <a href="{esc_attr(row.get("url"))}">{esc(truncate(_title(row), 60))}</a>'
            for row in top[:5]
            if str(row.get("url") or "").startswith(("http://", "https://"))
        ]
        if links:
            add("<b>Sources</b>\n" + "\n".join(links))

        if len(ordered) > len(top):
            add(f"<i>{len(ordered) - len(top)} more confirmed discoveries are stored in the database.</i>")

        text = "\n\n".join(blocks)
        return DigestContent(
            digest_date=digest_date,
            text=fit_html(text, MAX_TELEGRAM_LENGTH),
            discovery_keys=[str(row.get("canonical_key")) for row in top],
            top_count=len(top),
            honest_empty=False,
        )

    @staticmethod
    def _recommendation(rows: Sequence[Mapping[str, Any]]) -> str:
        if not rows:
            return ""
        free_first = [
            row
            for row in rows
            if str(row.get("pricing_status")) in {"FREE", "FREE_TIER", "OPEN_SOURCE"}
        ]
        pick = free_first[0] if free_first else rows[0]
        analysis = pick.get("analysis") or {}
        use_case = str(analysis.get("practical_use_case") or "").strip()
        title = _title(pick, 70)
        if use_case:
            return f"{title} — {truncate(use_case, 200)}"
        return f"Try {title} on one small, reversible task before adopting it more widely."

    @staticmethod
    def _empty_text(digest_date: date) -> str:
        stamp = to_ist(utcnow()).strftime("%d %b %Y")
        return (
            f"<b>AI Radar — daily digest · {stamp}</b>\n\n"
            "No discovery met the evidence bar today: nothing reached a CONFIRMED "
            "verdict with priority 3/5 or higher.\n\n"
            "This is reported honestly rather than padded. The hourly research runs "
            "continue, and the heartbeat monitor confirms the pipeline is alive."
        )
