"""A console that cannot encode an emoji must not turn a good digest into a crash.

Reported live: `ai-radar digest --dry-run` built the digest, printed its JSON summary,
then died with UnicodeEncodeError on "\U0001f4cb" under the Windows cp1252 console.
"""

from __future__ import annotations

import io

import ai_radar.cli as cli


class _Cp1252Console(io.TextIOBase):
    encoding = "cp1252"

    def __init__(self) -> None:
        self.buffer = ""

    def write(self, text: str) -> int:  # raises exactly like the real console
        text.encode(self.encoding)
        self.buffer += text
        return len(text)


def test_an_unprintable_emoji_degrades_instead_of_crashing(monkeypatch):
    console = _Cp1252Console()
    monkeypatch.setattr(cli.sys, "stdout", console)

    cli._write_stdout("digest \U0001f4cb ready")

    assert "digest" in console.buffer and "ready" in console.buffer


def test_utf8_text_passes_through_unchanged(monkeypatch):
    console = io.StringIO()
    monkeypatch.setattr(cli.sys, "stdout", console)

    cli._write_stdout("digest \U0001f4cb ready")

    assert console.getvalue() == "digest \U0001f4cb ready\n"
