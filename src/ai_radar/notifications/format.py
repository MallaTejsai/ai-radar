"""Telegram message rendering.

Uses ``parse_mode=HTML`` rather than MarkdownV2. MarkdownV2 requires escaping 18
reserved characters including ``.``, ``-`` and ``!``; missing one makes Telegram
reject the whole message. In HTML only ``&``, ``<`` and ``>`` need escaping, and
``html.escape`` cannot get that wrong.

Every alert uses one fixed, deliberately short structure::

    Hi, it was 10:00 AM

    <b>AI Update</b>

    One to three sentences describing the development.

    Source: https://official-source-link

The greeting time is the notification time in IST, not UTC, because the schedule
and the reader are in IST. A message without a usable source link is refused by
the dispatcher instead of being sent unsupported.

Every dynamic value passes through :func:`esc`, including model-generated text
and source names, because both are untrusted.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Any, Mapping

from ..utils.text import truncate
from ..utils.timeutil import to_ist, utcnow

MAX_MESSAGE_LENGTH = 3800

HEADING = "AI Update"

PRIORITY_ICON = {"5/5": "🔥", "4/5": "⭐", "3/5": "📋", "2/5": "📄", "1/5": "⚪"}

PRICING_LABEL = {
    "FREE": "Free",
    "FREE_TIER": "Free tier",
    #: Only set when a licence or an explicit open-source claim was found. Open
    #: weights without a licence classify as UNVERIFIED, so this label must not
    #: imply that open weights are open source.
    "OPEN_SOURCE": "Open source",
    "PAID": "Paid",
    "UNVERIFIED": "Unverified",
}

#: Short, plain-language availability wording. The verifier's own vocabulary
#: (CONFIRMED/PARTIAL/INSUFFICIENT/DISPROVED) is not reader-facing.
AVAILABILITY_LABEL = {
    "CONFIRMED": "Available now",
    "PARTIAL": "Announced (availability not fully verified)",
    "INSUFFICIENT": "Availability not stated",
    "DISPROVED": "Not reachable",
}

#: A single clause appended to the description when availability was verified.
#: Nothing is said when the answer is unknown: an unsupported claim is worse than
#: a silent one.
_AVAILABILITY_CLAUSE = {
    "CONFIRMED": "Available now.",
    "PARTIAL": "Announced; full availability is not yet verified.",
}


def esc(value: Any) -> str:
    """Escape a value for Telegram HTML text nodes."""
    if value is None:
        return ""
    return escape(str(value), quote=False)


def esc_attr(value: Any) -> str:
    """Escape a value for an HTML attribute (``href="..."``).

    A text-node escape deliberately leaves ``"`` alone, which would terminate the
    attribute early if a URL contained one. Telegram then rejects the whole
    message with ``bad_request``, which is permanent for that item, so attribute
    values get the quote-aware escape.
    """
    if value is None:
        return ""
    return escape(str(value), quote=True)


def format_ist_clock(moment: datetime) -> str:
    """Render a moment as an IST wall-clock time, e.g. ``10:00 AM``.

    ``%I``/``%p`` are used explicitly instead of ``%-I`` because the latter is not
    portable to Windows, where the local runner also executes this code.
    """
    local = to_ist(moment)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local.strftime('%M')} {local.strftime('%p')}"


def _iso_date(value: Any) -> str:
    if isinstance(value, datetime):
        return to_ist(value).strftime("%d %b %Y")
    if isinstance(value, str) and value:
        return value[:10]
    return "unknown"


def _availability_clause(row: Mapping[str, Any]) -> str:
    verification = row.get("verification") or {}
    if not isinstance(verification, Mapping):
        return ""
    state = str(verification.get("availability_check") or "INSUFFICIENT")
    return _AVAILABILITY_CLAUSE.get(state, "")


def _source_link(url: Any) -> str:
    text = str(url or "").strip()
    if not text.startswith(("http://", "https://")):
        return ""
    return f'Source: <a href="{esc_attr(text)}">{esc(text)}</a>'


def _description(row: Mapping[str, Any]) -> str:
    """One to three sentences: what is new, else the collected summary.

    ``what_is_new`` is preferred because it states the change; the summary is
    appended only when it adds information. Nothing is invented when both are
    empty: the headline itself is the evidence the message can stand on.
    """
    analysis: Mapping[str, Any] = row.get("analysis") or {}
    if not isinstance(analysis, Mapping):
        analysis = {}
    what = str(analysis.get("what_is_new") or "").strip()
    summary = str(analysis.get("summary") or row.get("summary") or "").strip()
    title = str(row.get("title") or "").strip()
    # The headline names the announcement; the change sentence explains it. One
    # change sentence is used, not two, so the message stays 1-3 sentences.
    change = what or summary
    if title and change:
        text = f"{title} — {change}"
    else:
        text = change or title

    clause = _availability_clause(row)
    if clause and clause.rstrip(".").lower() not in text.lower():
        text = f"{text} {clause}"

    if row.get("is_update"):
        # A re-reported tool or model must never read as a brand new discovery.
        label = str(row.get("supersedes_title") or "").strip()
        where = f'"{truncate(label, 70)}"' if label else "a previously reported item"
        text = f"Update to {where}: {text}"
    return text


def build_alert_message(
    row: Mapping[str, Any],
    *,
    category_names: Mapping[str, str] | None = None,
    max_length: int = MAX_MESSAGE_LENGTH,
    now: datetime | None = None,
) -> str:
    """Render one discovery alert in the fixed short format.

    ``now`` is the notification moment used in the greeting; it defaults to the
    current UTC instant and is always displayed in IST. ``category_names`` is
    accepted for call-site compatibility and intentionally unused: the fixed
    format has no category line.
    """
    del category_names  # fixed format: no category line
    clock = format_ist_clock(now or utcnow())
    link = _source_link(row.get("url"))
    description = _description(row)

    def render(text: str) -> str:
        parts = [f"Hi, it was {clock}", "", f"<b>{HEADING}</b>", "", esc(text)]
        if link:
            parts.extend(["", link])
        return "\n".join(parts)

    message = render(description)
    # Trim the prose, never the tags: a blind slice can cut through <a href> and
    # Telegram then rejects the whole send as an unclosed start tag.
    for _ in range(4):
        if len(message) <= max_length:
            return message
        keep = len(description) - (len(message) - max_length) - 2
        if keep <= 40:
            break
        description = truncate(description, keep)
        message = render(description)
    return render(truncate(description, 120))


def build_digest_header(digest_date: datetime | None = None) -> str:
    moment = to_ist(digest_date) if digest_date else None
    stamp = moment.strftime("%d %b %Y") if moment else ""
    return f"<b>AI Radar — daily digest</b>{f' · {stamp}' if stamp else ''}"


__all__ = [
    "AVAILABILITY_LABEL",
    "HEADING",
    "MAX_MESSAGE_LENGTH",
    "PRIORITY_ICON",
    "PRICING_LABEL",
    "build_alert_message",
    "build_digest_header",
    "esc",
    "esc_attr",
    "format_ist_clock",
]
