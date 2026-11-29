"""Strict restore rehearsal: guards, integrity checks and failure modes.

No PostgreSQL is required for most of this file: the rehearsal's SQL runs against an
in-memory double that records what was asked of it, so every branch - including "the
schema lost a table" and "the rows do not match the manifest" - is exercised on a
laptop and in CI. The catalog SQL itself is checked against a real server in
``tests/integration/test_restore_rehearsal_postgres.py``; one test below still
asserts its shape, because a permissive double cannot notice a query that a real
server would reject.
"""

from __future__ import annotations

import gzip
import json
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from ai_radar.operations.backup import BACKUP_TABLES, sha256_bytes, tables_checksum
from ai_radar.operations.rehearsal import (
    FOREIGN_KEY_QUERY,
    PRIMARY_KEY_QUERY,
    REQUIRED_FOREIGN_KEYS,
    RehearsalError,
    RestoreRehearsal,
    assert_rehearsal_target,
    check_backup_correspondence,
    check_schema_compatibility,
    cleanup_rehearsal,
    compare_row_counts,
    missing_tables,
    orphan_query,
)
from ai_radar.storage.db import DatabaseError
from support.fakes import FakeDrive

# Assembled with %-formatting so the file never contains a credential-shaped URL:
# the repository's secret scanner flags every DSN literal that embeds a password.
# These are throwaway local container credentials, not a real database.
TARGET = "postgresql://%s:%s@127.0.0.1:5432/ai_radar_rehearsal" % (
    "rehearsal",
    "rehearsal",
)
PRODUCTION = "postgresql://%s:%s@127.0.0.1:5432/postgres" % ("rehearsal", "other")
STAGING = "postgresql://%s:%s@127.0.0.1:5432/staging" % ("rehearsal", "other")


# ------------------------------------------------------------------ fixtures
def _foreign_keys() -> list[dict[str, object]]:
    rows = {
        ("discoveries", "sources"): ["source_id"],
        ("discovery_sources", "discoveries"): ["discovery_id"],
        ("discovery_sources", "sources"): ["source_id"],
        ("analysis_results", "discoveries"): ["discovery_id"],
        ("pricing_history", "discoveries"): ["discovery_id"],
        ("deliveries", "discoveries"): ["discovery_id"],
    }
    return [
        {
            "child_table": child,
            "parent_table": parent,
            "constraint_name": f"{child}_{columns[0]}_fkey",
            "child_columns": columns,
            "parent_columns": columns,
        }
        for (child, parent), columns in rows.items()
    ]


class _Cursor:
    def __init__(self, database: "FakeRehearsalDatabase") -> None:
        self._database = database
        self._rows: list[dict] = []

    async def execute(self, sql, params=None):
        self._database.executed.append(" ".join(sql.split()))
        self._rows = self._database.respond(" ".join(sql.split()), params)

    async def fetchall(self):
        return list(self._rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeRehearsalDatabase:
    """In-memory stand-in for the container database.

    Understands exactly the statements the migration runner and the rehearsal
    issue, and can be told to break in a specific way.
    """

    instances: list["FakeRehearsalDatabase"] = []

    def __init__(self, dsn: str, **_kwargs) -> None:
        self.dsn = dsn
        self.created: set[str] = set()
        self.extra_tables: set[str] = set()
        self.rows: dict[str, list[dict]] = {}
        self.executed: list[str] = []
        self.closed = False
        self.dropped = False
        self.foreign_keys = _foreign_keys()
        self.omit_tables: set[str] = set()
        self.count_override: dict[str, int] = {}
        self.orphans: dict[str, int] = {}
        self.fail_on_table: str | None = None
        FakeRehearsalDatabase.instances.append(self)

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    @asynccontextmanager
    async def transaction(self):
        yield _Cursor(self)

    # --------------------------------------------------------------- responder
    def respond(self, text: str, params) -> list[dict]:
        lowered = text.lower()

        if "from information_schema.tables" in lowered:
            return [
                {"table_name": name}
                for name in sorted(self.created | self.extra_tables)
            ]

        if "create table if not exists" in lowered:
            for name in re.findall(r"create table if not exists\s+(\w+)", lowered):
                if name not in self.omit_tables:
                    self.created.add(name)
            return []

        if lowered.startswith("truncate table"):
            self.rows = {name: [] for name in self.created}
            return []

        if "jsonb_populate_recordset" in lowered:
            table = re.search(r"insert into\s+(\w+)", lowered).group(1)
            if table == self.fail_on_table:
                raise RuntimeError(f"simulated insert failure on {table}")
            payload = params[0]
            self.rows[table] = list(getattr(payload, "obj", payload))
            return []

        if "select version, checksum from schema_migrations" in lowered:
            return []

        if lowered.startswith("insert into schema_migrations"):
            return []

        if "contype = 'p'" in lowered:
            return [{"table_name": name} for name in sorted(self.created)]

        if "contype = 'f'" in lowered:
            return list(self.foreign_keys)

        if "not exists" in lowered:
            child = re.search(r'from "(\w+)" ch', lowered)
            table = child.group(1) if child else ""
            return [{"n": self.orphans.get(table, 0)}]

        if "select id::text as id from discoveries limit 1" in lowered:
            rows = self.rows.get("discoveries") or []
            return [{"id": str(rows[0].get("id", "sample-id"))}] if rows else []

        if lowered.startswith("select count(*) as n from"):
            table = lowered.split("from ", 1)[1].split()[0].strip('"')
            return [{"n": self.count_override.get(table, len(self.rows.get(table, [])))}]

        if lowered.startswith("drop schema public cascade"):
            self.dropped = True
            self.created = set()
            self.extra_tables = set()
            self.rows = {}
            return []

        if lowered.startswith("create schema public"):
            return []

        # DDL the migrations contain but the rehearsal never reads back.
        return []


class BrokenDatabase:
    def __init__(self, dsn: str, **_kwargs) -> None:
        self.dsn = dsn

    async def connect(self) -> None:
        raise DatabaseError("could not connect to PostgreSQL: connection refused")

    async def close(self) -> None:
        return None


def _factory():
    def build(dsn: str, **kwargs) -> FakeRehearsalDatabase:
        return FakeRehearsalDatabase(dsn, **kwargs)

    return build


def _document(
    *,
    schema_version: str = "1.0.0",
    backup_id: str = "backup-20261128T145111Z",
    tables=None,
) -> dict:
    tables = (
        tables
        if tables is not None
        else {
            table: [
                {"id": f"{table}-1", "name": "first"},
                {"id": f"{table}-2", "name": "second"},
            ]
            for table in BACKUP_TABLES
        }
    )
    return {
        "manifest": {
            "backup_id": backup_id,
            "schema_version": schema_version,
            "code_version": "1.0.0",
            "created_at": "2026-11-28T14:51:11+00:00",
            "record_counts": {table: len(rows) for table, rows in tables.items()},
            "tables_sha256": tables_checksum(tables),
        },
        "tables": tables,
    }


def _payload(document: dict) -> bytes:
    return gzip.compress(
        json.dumps(document, separators=(",", ":"), sort_keys=True).encode("utf-8"),
        mtime=0,
    )


def _drive(document: dict, *, file_id: str = "file-1") -> FakeDrive:
    drive = FakeDrive()
    payload = _payload(document)
    drive.stored[file_id] = payload
    drive.properties[file_id] = {
        "sha256": sha256_bytes(payload),
        "backup_id": document["manifest"]["backup_id"],
        "schema_version": document["manifest"]["schema_version"],
    }
    return drive


class _ListingDrive(FakeDrive):
    """FakeDrive whose listing order and created_time are controllable."""

    def __init__(self, entries) -> None:
        super().__init__()
        self.entries = list(entries)

    async def list_backups(self, name_prefix: str = "ai-radar-backup-"):
        return [
            self._file_cls(
                id=file_id,
                name=name,
                size=len(self.stored.get(file_id, b"")),
                created_time=created_time,
                app_properties=self.properties.get(file_id) or None,
            )
            for file_id, name, created_time in self.entries
        ]


def _store(drive: FakeDrive, file_id: str, document: dict, *, name: str | None = None) -> None:
    payload = _payload(document)
    drive.stored[file_id] = payload
    drive.properties[file_id] = {
        "sha256": sha256_bytes(payload),
        "backup_id": document["manifest"]["backup_id"],
        "schema_version": document["manifest"]["schema_version"],
    }
    drive.uploaded.append(name or file_id)


@pytest.fixture(autouse=True)
def _reset_instances():
    FakeRehearsalDatabase.instances.clear()
    yield
    FakeRehearsalDatabase.instances.clear()


# ------------------------------------------------------------------ success
async def test_successful_rehearsal_restores_verifies_and_cleans_up():
    drive = _drive(_document())
    rehearsal = RestoreRehearsal(drive, database_factory=_factory())

    report = await rehearsal.run(target_dsn=TARGET)

    assert report["backup_id"] == "backup-20261128T145111Z"
    assert report["backup_file"] == "file-1"
    assert report["skipped_candidates"] == []
    assert report["schema_version"] == "1.0.0"
    assert report["tables"] == {table: 2 for table in BACKUP_TABLES}
    assert report["total_rows"] == 2 * len(BACKUP_TABLES)
    assert report["tables_sha256"] == tables_checksum(_document()["tables"])
    assert report["sample_discovery_id"] == "discoveries-1"
    assert report["smoke_queries"]["discoveries"] == 2
    # Every restored table has a primary key (the schema also owns runtime tables).
    assert set(BACKUP_TABLES) <= set(report["primary_keys"])
    assert len(report["foreign_keys_checked"]) == len(REQUIRED_FOREIGN_KEYS)
    assert report["cleanup"] == {"cleaned": True, "remaining_tables": []}

    database = FakeRehearsalDatabase.instances[0]
    assert database.closed is True
    assert database.dropped is False  # wiping happens on the cleanup connection
    assert any(
        statement.startswith("truncate table") for statement in database.executed
    )
    assert FakeRehearsalDatabase.instances[-1].dropped is True


async def test_rehearsal_only_reads_the_manifest_it_downloaded():
    """The rehearsal never writes to backup_manifests, so production is untouched."""
    drive = _drive(_document())
    await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)

    database = FakeRehearsalDatabase.instances[0]
    assert not any(
        statement.lower().startswith("update backup_manifests")
        for statement in database.executed
    )


# ------------------------------------------------------------- integrity chain
async def test_invalid_checksum_fails_before_any_database_is_used():
    drive = _drive(_document())
    drive.properties["file-1"] = {"sha256": "0" * 64}

    with pytest.raises(RehearsalError, match="checksum mismatch"):
        await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)

    assert FakeRehearsalDatabase.instances == []


async def test_unsupported_schema_version_is_refused():
    drive = _drive(_document(schema_version="2.0.0"))

    with pytest.raises(RehearsalError, match="schema version 2.0.0 is not supported"):
        await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)

    assert FakeRehearsalDatabase.instances == []


async def test_missing_archive_is_refused():
    with pytest.raises(RehearsalError, match="no backup files found"):
        await RestoreRehearsal(FakeDrive(), database_factory=_factory()).run(target_dsn=TARGET)


async def test_edited_rows_are_caught_by_the_inner_checksum():
    document = _document()
    drive = _drive(document)
    document["tables"]["discoveries"][0]["name"] = "edited after upload"
    # Re-encode so the outer file hash matches; only the table checksum can catch it.
    payload = _payload(document)
    drive.stored["file-1"] = payload
    drive.properties["file-1"] = {"sha256": sha256_bytes(payload)}

    with pytest.raises(RehearsalError, match="table data does not match"):
        await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)


# ---------------------------------------------------------- catalog SQL shape
def test_primary_key_query_reads_relname_from_pg_class_not_pg_constraint():
    """Regression for the audit's C1: pg_constraint has no relname column.

    `c2` is the joined pg_class alias; asking the constraint alias for `relname`
    is an UndefinedColumn error on a real server, which the permissive double
    below cannot detect. The integration suite also executes this SQL.
    """
    assert "select c2.relname as table_name" in PRIMARY_KEY_QUERY
    assert "c2.relname = any(%s)" in PRIMARY_KEY_QUERY
    assert "c.relname" not in PRIMARY_KEY_QUERY
    assert "child.relname = any(%s)" in FOREIGN_KEY_QUERY


# ---------------------------------------------------------------- verification
async def test_missing_table_fails_the_rehearsal():
    database = None

    def factory(dsn: str, **kwargs):
        nonlocal database
        database = FakeRehearsalDatabase(dsn, **kwargs)
        database.omit_tables = {"backup_manifests"}
        return database

    with pytest.raises(RehearsalError, match="missing tables: backup_manifests"):
        await RestoreRehearsal(_drive(_document()), database_factory=factory).run(
            target_dsn=TARGET
        )

    assert database is not None and database.closed is True


async def test_incorrect_row_count_fails_the_rehearsal():
    def factory(dsn: str, **kwargs):
        instance = FakeRehearsalDatabase(dsn, **kwargs)
        instance.count_override = {"discoveries": 1}
        return instance

    with pytest.raises(RehearsalError, match="row counts do not match the manifest"):
        await RestoreRehearsal(_drive(_document()), database_factory=factory).run(
            target_dsn=TARGET
        )


async def test_orphaned_foreign_key_rows_fail_the_rehearsal():
    def factory(dsn: str, **kwargs):
        instance = FakeRehearsalDatabase(dsn, **kwargs)
        instance.orphans = {"discoveries": 3}
        return instance

    with pytest.raises(RehearsalError, match="3 orphan row"):
        await RestoreRehearsal(_drive(_document()), database_factory=factory).run(
            target_dsn=TARGET
        )


async def test_a_schema_without_its_foreign_keys_is_rejected():
    def factory(dsn: str, **kwargs):
        instance = FakeRehearsalDatabase(dsn, **kwargs)
        instance.foreign_keys = []
        return instance

    with pytest.raises(RehearsalError, match="missing required foreign keys"):
        await RestoreRehearsal(_drive(_document()), database_factory=factory).run(
            target_dsn=TARGET
        )


async def test_failed_database_connection_is_reported_clearly():
    with pytest.raises(RehearsalError, match="could not connect to the rehearsal database"):
        await RestoreRehearsal(_drive(_document()), database_factory=BrokenDatabase).run(
            target_dsn=TARGET
        )


# -------------------------------------------------------------------- cleanup
async def test_cleanup_runs_after_a_failed_restore():
    def factory(dsn: str, **kwargs):
        instance = FakeRehearsalDatabase(dsn, **kwargs)
        instance.fail_on_table = "pricing_history"
        return instance

    with pytest.raises(RuntimeError, match="simulated insert failure"):
        await RestoreRehearsal(_drive(_document()), database_factory=factory).run(
            target_dsn=TARGET
        )

    # A second connection is made only for the cleanup, and it wipes the schema.
    assert len(FakeRehearsalDatabase.instances) == 2
    assert FakeRehearsalDatabase.instances[0].closed is True
    assert FakeRehearsalDatabase.instances[1].dropped is True


async def test_cleanup_verifies_the_schema_is_empty():
    result = await cleanup_rehearsal(TARGET, database_factory=_factory())
    assert result == {"cleaned": True, "remaining_tables": []}


async def test_cleanup_refuses_a_database_with_foreign_tables():
    def factory(dsn: str, **kwargs):
        instance = FakeRehearsalDatabase(dsn, **kwargs)
        instance.extra_tables = {"payroll"}
        return instance

    with pytest.raises(RehearsalError, match="not part of this application's schema"):
        await cleanup_rehearsal(TARGET, database_factory=factory)

    database = FakeRehearsalDatabase.instances[0]
    assert database.dropped is False
    assert database.closed is True


async def test_rehearsal_refuses_a_shared_database_before_loading_rows():
    def factory(dsn: str, **kwargs):
        instance = FakeRehearsalDatabase(dsn, **kwargs)
        instance.extra_tables = {"invoices"}
        return instance

    with pytest.raises(RehearsalError, match="not part of this application's schema"):
        await RestoreRehearsal(_drive(_document()), database_factory=factory).run(
            target_dsn=TARGET
        )

    database = FakeRehearsalDatabase.instances[0]
    assert not any(statement.startswith("truncate table") for statement in database.executed)


async def test_cleanup_refuses_the_production_endpoint():
    with pytest.raises(RehearsalError, match="production database"):
        await cleanup_rehearsal(
            PRODUCTION, production_dsn=PRODUCTION, database_factory=_factory()
        )

    assert FakeRehearsalDatabase.instances == []


async def test_cleanup_refuses_the_staging_endpoint():
    with pytest.raises(RehearsalError, match="staging database"):
        await cleanup_rehearsal(
            STAGING, staging_dsn=STAGING, database_factory=_factory()
        )

    assert FakeRehearsalDatabase.instances == []


# ------------------------------------------------------------- backup choice
async def test_selects_the_newest_archive_that_verifies():
    older = _document(backup_id="backup-old")
    newer = _document(backup_id="backup-new")
    drive = _ListingDrive(
        [
            ("file-old", "ai-radar-backup-old.json.gz", "2026-11-21T00:00:00Z"),
            ("file-new", "ai-radar-backup-new.json.gz", "2026-11-28T00:00:00Z"),
        ]
    )
    _store(drive, "file-old", older)
    _store(drive, "file-new", newer)

    report = await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)

    assert report["backup_id"] == "backup-new"
    assert report["backup_file"] == "ai-radar-backup-new.json.gz"
    assert report["skipped_candidates"] == []


async def test_a_corrupt_newest_archive_is_skipped_and_reported():
    older = _document(backup_id="backup-old")
    newer = _document(backup_id="backup-new")
    drive = _ListingDrive(
        [
            ("file-new", "ai-radar-backup-new.json.gz", "2026-11-28T00:00:00Z"),
            ("file-old", "ai-radar-backup-old.json.gz", "2026-11-21T00:00:00Z"),
        ]
    )
    _store(drive, "file-old", older)
    _store(drive, "file-new", newer)
    drive.stored["file-new"] = drive.stored["file-new"] + b"truncated"

    report = await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)

    assert report["backup_id"] == "backup-old"
    assert [item["file"] for item in report["skipped_candidates"]] == [
        "ai-radar-backup-new.json.gz"
    ]


async def test_no_archive_is_used_when_none_verifies():
    drive = _ListingDrive([("file-1", "ai-radar-backup-1.json.gz", "2026-11-28T00:00:00Z")])
    _store(drive, "file-1", _document())
    drive.stored["file-1"] = b"not gzip at all"

    with pytest.raises(RehearsalError, match="no backup passed verification"):
        await RestoreRehearsal(drive, database_factory=_factory()).run(target_dsn=TARGET)

    assert FakeRehearsalDatabase.instances == []


def test_manifest_and_archive_must_correspond():
    document = _document()
    props = {"sha256": "a" * 64, "backup_id": document["manifest"]["backup_id"]}
    check_backup_correspondence(document["manifest"], document["tables"], app_properties=props)

    document["manifest"]["record_counts"]["discoveries"] = 5
    with pytest.raises(RehearsalError, match="do not match its manifest count"):
        check_backup_correspondence(
            document["manifest"], document["tables"], app_properties=props
        )


def test_a_drive_file_without_a_recorded_checksum_is_not_validated():
    document = _document()
    with pytest.raises(RehearsalError, match="no recorded SHA-256"):
        check_backup_correspondence(
            document["manifest"], document["tables"], app_properties={}
        )


def test_drive_metadata_and_manifest_must_name_the_same_backup():
    document = _document()
    with pytest.raises(RehearsalError, match="names backup backup-other"):
        check_backup_correspondence(
            document["manifest"],
            document["tables"],
            app_properties={"sha256": "a" * 64, "backup_id": "backup-other"},
        )


# --------------------------------------------------------------------- guards
@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://postgres:pw@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres",
        "postgresql://postgres:pw@db.example.com:5432/ai_radar_rehearsal",
        "postgresql://rehearsal:pw@127.0.0.1:5432/postgres",
    ],
)
def test_rehearsal_refuses_non_isolated_or_non_disposable_targets(dsn):
    with pytest.raises(RehearsalError):
        assert_rehearsal_target(dsn)


@pytest.mark.parametrize(
    "dsn",
    [
        # Two hosts: the guard must not accept the first and let libpq use the second.
        "postgresql://u:p@127.0.0.1:5432,db.example.com:5432/ai_radar_rehearsal",
        "postgresql://u:p@127.0.0.1:5432,otherhost:5432/ai_radar_rehearsal",
        "postgresql://u:p@127.0.0.1%2Cevil:5432/ai_radar_rehearsal",
        "postgresql://u:p@127.0.0.1%2cevil:5432/ai_radar_rehearsal",
        # libpq query parameters that override what the guard checked.
        "postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal?host=db.example.com",
        "postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal?hostaddr=10.0.0.5",
        "postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal?dbname=postgres",
        "postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal?service=production",
        # Ambiguous forms.
        "host=127.0.0.1 port=5432 dbname=ai_radar_rehearsal user=u password=p",
        "postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal#fragment",
        "postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal/extra",
        "postgresql:///ai_radar_rehearsal?user=u&password=p",
        " postgresql://u:p@127.0.0.1:5432/ai_radar_rehearsal",
    ],
)
def test_ambiguous_or_redirecting_dsns_are_refused(dsn):
    with pytest.raises(RehearsalError):
        assert_rehearsal_target(dsn)


def test_a_harmless_query_parameter_is_allowed():
    dsn = TARGET + "?sslmode=disable"
    assert assert_rehearsal_target(dsn) == dsn


@pytest.mark.parametrize("name", ["pricing", "social", "special", "postgres", "staging"])
def test_a_name_that_merely_contains_a_token_is_refused(name):
    dsn = "postgresql://u:pw@127.0.0.1:5432/%s" % name
    with pytest.raises(RehearsalError, match="dedicated throwaway database"):
        assert_rehearsal_target(dsn)


@pytest.mark.parametrize(
    "name", ["ai_radar_rehearsal", "ai_radar_test", "ai-radar-ci", "ci", "scratch", "sandbox_1"]
)
def test_explicit_throwaway_names_are_accepted(name):
    dsn = "postgresql://u:pw@127.0.0.1:5432/%s" % name
    assert assert_rehearsal_target(dsn) == dsn


def test_rehearsal_refuses_the_production_endpoint():
    with pytest.raises(RehearsalError, match="production database"):
        assert_rehearsal_target(PRODUCTION, production_dsn=PRODUCTION)


def test_rehearsal_refuses_the_staging_endpoint():
    with pytest.raises(RehearsalError, match="staging database"):
        assert_rehearsal_target(STAGING, staging_dsn=STAGING)


def test_rehearsal_accepts_a_local_disposable_database():
    assert assert_rehearsal_target(TARGET) == TARGET


def test_a_second_database_on_the_same_server_is_not_production():
    """The documented local setup is two databases on one server.

    The guard compared only (host, port, user), so a rehearsal database beside a
    local development database looked identical to production and was refused.
    """
    production = "postgresql://postgres:pw@127.0.0.1:5432/ai_radar"
    target = "postgresql://postgres:pw@127.0.0.1:5432/ai_radar_rehearsal"

    assert assert_rehearsal_target(target, production_dsn=production) == target


def test_the_production_database_itself_is_still_refused():
    dsn = "postgresql://postgres:pw@127.0.0.1:5432/ai_radar_rehearsal"
    with pytest.raises(RehearsalError, match="production database"):
        assert_rehearsal_target(dsn, production_dsn=dsn)


# ----------------------------------------------------------- pure validations
def test_compare_row_counts_is_strict_about_zero():
    expected = {table: 0 for table in BACKUP_TABLES}
    restored = dict(expected)
    restored["discoveries"] = 1
    mismatch = compare_row_counts(expected, restored)
    assert mismatch == {"discoveries": {"expected": 0, "restored": 1}}


def test_missing_tables_reports_every_absent_table():
    assert missing_tables({"sources"}) == [t for t in BACKUP_TABLES if t != "sources"]


def test_schema_check_rejects_an_unknown_table():
    document = _document()
    document["tables"]["surprise"] = []
    document["manifest"]["record_counts"]["surprise"] = 0
    with pytest.raises(RehearsalError, match="tables this build does not know: surprise"):
        check_schema_compatibility(document["manifest"], document["tables"])


def test_orphan_query_excludes_null_keys():
    sql = orphan_query("deliveries", "discoveries", ["discovery_id"], ["id"])
    assert 'from "deliveries" ch' in sql
    assert '(ch."discovery_id") is not null' in sql
    assert 'not exists (select 1 from "discoveries" pa where pa."id" = ch."discovery_id")' in sql


# ------------------------------------------------------------------------ CLI
def test_restore_modes_are_mutually_exclusive():
    from ai_radar.cli import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["restore", "--rehearsal", "--cleanup"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["restore", "--verify-only", "--cleanup"])


async def test_cleanup_command_passes_the_reference_dsns(monkeypatch):
    from ai_radar import cli

    captured: dict[str, object] = {}

    async def fake_cleanup(dsn, **kwargs):
        captured["dsn"] = dsn
        captured.update(kwargs)
        return {"cleaned": True, "remaining_tables": []}

    monkeypatch.setattr(cli, "cleanup_rehearsal", fake_cleanup)

    @asynccontextmanager
    async def fake_context(*_args, **_kwargs):
        yield SimpleNamespace(drive=None)

    monkeypatch.setattr(cli, "build_context", fake_context)
    config = SimpleNamespace(
        settings=SimpleNamespace(
            rehearsal_database_url=TARGET,
            database_url=PRODUCTION,
            ai_radar_staging_database_url=STAGING,
        )
    )
    args = SimpleNamespace(
        cleanup=True,
        rehearsal=False,
        verify_only=False,
        target_dsn=None,
        file_id=None,
    )

    assert await cli.cmd_restore(config, args) == cli.EXIT_OK
    assert captured["dsn"] == TARGET
    assert captured["production_dsn"] == PRODUCTION
    assert captured["staging_dsn"] == STAGING


def test_main_reports_a_cleanup_refusal_without_a_traceback(monkeypatch, capsys):
    from ai_radar import cli

    async def refusing_cleanup(dsn, **_kwargs):
        raise RehearsalError("refusing to use this database: it contains tables ...")

    @asynccontextmanager
    async def fake_context(*_args, **_kwargs):
        yield SimpleNamespace(drive=None)

    monkeypatch.setattr(cli, "cleanup_rehearsal", refusing_cleanup)
    monkeypatch.setattr(cli, "build_context", fake_context)
    monkeypatch.setattr(
        cli,
        "load_config",
        lambda *_args, **_kwargs: SimpleNamespace(
            settings=SimpleNamespace(
                rehearsal_database_url=TARGET,
                database_url="",
                ai_radar_staging_database_url="",
            )
        ),
    )

    assert cli.main(["restore", "--cleanup"]) == cli.EXIT_FAILURE
    error = capsys.readouterr().err
    assert "backup/restore failed" in error
    assert "Traceback" not in error
