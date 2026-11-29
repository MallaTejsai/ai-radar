"""Migration checksums must not depend on how Git checked the file out.

Production (migrated from an LF checkout) recorded ``7b865ad8…`` for
``001_initial_schema``; the same file with CRLF line endings hashes ``0beea4b0…``.
Hashing raw bytes therefore reported "migration was modified after being applied"
for a file whose SQL was byte-identical, and `ai-radar migrate` refused to run
against a database that was in fact current.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from ai_radar.storage.migrations import (
    MigrationError,
    apply_migrations,
    checksum,
    raw_checksum,
)

SQL = "create table if not exists t (id bigint);\nalter table t add column if not exists n int;\n"


def _write(path, text: str, *, crlf: bool) -> None:
    data = text.replace("\n", "\r\n") if crlf else text
    path.write_bytes(data.encode("utf-8"))


class _Cursor:
    def __init__(self, applied: dict[str, str]) -> None:
        self.applied = applied
        self.executed: list[tuple[str, object]] = []

    async def execute(self, sql: str, params=None) -> None:
        self.executed.append((sql, params))

    async def fetchall(self):
        return [{"version": v, "checksum": c} for v, c in self.applied.items()]


class _Database:
    """Just enough of Database for the migration runner."""

    def __init__(self, applied: dict[str, str]) -> None:
        self.cursor = _Cursor(applied)

    @asynccontextmanager
    async def transaction(self):
        yield self.cursor


def test_checksum_ignores_line_endings(tmp_path):
    lf = tmp_path / "lf.sql"
    crlf = tmp_path / "crlf.sql"
    _write(lf, SQL, crlf=False)
    _write(crlf, SQL, crlf=True)

    assert checksum(lf) == checksum(crlf)
    # ... and the raw hash still differs, which is what used to break migrate.
    assert raw_checksum(lf) != raw_checksum(crlf)


async def test_a_database_recorded_before_the_fix_is_not_reported_as_drift(tmp_path):
    path = tmp_path / "001_initial_schema.sql"
    _write(path, SQL, crlf=True)
    database = _Database({"001_initial_schema": raw_checksum(path)})

    applied = await apply_migrations(database, directory=tmp_path)

    assert applied == [], "an already-applied migration must not run again"


async def test_a_genuinely_modified_migration_is_still_refused(tmp_path):
    path = tmp_path / "001_initial_schema.sql"
    _write(path, SQL, crlf=False)
    database = _Database({"001_initial_schema": "0" * 64})

    with pytest.raises(MigrationError, match="was modified after being applied"):
        await apply_migrations(database, directory=tmp_path)
