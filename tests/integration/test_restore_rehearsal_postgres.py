"""Restore rehearsal against a real PostgreSQL database.

Eligibility is deliberately the rehearsal's own rule, not a looser one: the target
must be a loopback/service-container host whose database name is an explicit
throwaway name (``ai_radar_rehearsal`` in practice). Staging and production can
never qualify, and the suite skips - with the reason printed - when no such
instance is available.

The test truncates and reloads every backed-up table and one test drops the whole
``public`` schema, so it must never see a database that holds anything real.

A disposable server is easy to provide without Docker::

    $env:TEST_DATABASE_URL = "postgresql://postgres:@127.0.0.1:5432/ai_radar_rehearsal"
    python -m pytest tests/integration/test_restore_rehearsal_postgres.py -m postgres
"""

from __future__ import annotations

import os

import pytest

from ai_radar.operations.backup import BACKUP_TABLES, BackupService
from ai_radar.operations.local_store import LocalBackupStore
from ai_radar.operations.rehearsal import (
    FOREIGN_KEY_QUERY,
    PRIMARY_KEY_QUERY,
    REQUIRED_FOREIGN_KEYS,
    RehearsalError,
    RestoreRehearsal,
    assert_rehearsal_target,
    cleanup_rehearsal,
)
from ai_radar.storage import Database, Repository, apply_migrations
from support.fakes import FakeDrive

DSN = os.environ.get("TEST_DATABASE_URL", "")


def _ineligible_reason() -> str:
    if not DSN:
        return (
            "TEST_DATABASE_URL is not set; point it at a local disposable PostgreSQL "
            "16 database whose name contains 'rehearsal' (e.g. ai_radar_rehearsal)"
        )
    try:
        assert_rehearsal_target(DSN)
    except RehearsalError as exc:
        return f"TEST_DATABASE_URL is not a safe rehearsal target: {exc}"
    return ""


INELIGIBLE = _ineligible_reason()

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(bool(INELIGIBLE), reason=INELIGIBLE or "eligible"),
]

TABLES = (
    "deliveries, discovery_sources, analysis_results, pricing_history, discoveries, "
    "workflow_runs, daily_digests, backup_manifests, system_state, analysis_cache, "
    "provider_usage, sources"
)

SEED = (
    """
    insert into sources (source_id, name, category, tier, method, url)
    values ('test_feed', 'Test Feed', 'ai_models', 'A', 'rss', 'https://example.com/feed')
    on conflict (source_id) do nothing
    """,
    """
    insert into discoveries (
        canonical_key, title_fingerprint, title, category, source_id, tier,
        score_breakdown
    ) values (
        'url:integration-restore-0000000000000', 'fp-restore', 'A restored model',
        'ai_models', 'test_feed', 'A', '{"total": 72}'::jsonb
    )
    on conflict (canonical_key) do nothing
    """,
    """
    insert into discovery_sources (discovery_id, source_id, evidence_url, tier)
    select d.id, 'test_feed', 'https://example.com/model-x', 'A'
      from discoveries d
     where d.canonical_key = 'url:integration-restore-0000000000000'
    on conflict do nothing
    """,
    "insert into system_state (key, value) values ('heartbeat', '{\"ok\": true}'::jsonb) "
    "on conflict (key) do nothing",
    # A row id of 1 in each bigserial table: after a restore the sequence must be
    # past it, or the next insert collides on the primary key.
    """
    insert into analysis_results (
        discovery_id, provider, prompt_version, input_fingerprint, payload
    )
    select id, 'deterministic', 'seed-v1', 'fp-seed', '{}'::jsonb
      from discoveries
     where canonical_key = 'url:integration-restore-0000000000000'
    on conflict (discovery_id, prompt_version) do nothing
    """,
    """
    insert into pricing_history (discovery_id, pricing_status, evidence)
    select id, 'UNVERIFIED', 'seed'
      from discoveries
     where canonical_key = 'url:integration-restore-0000000000000'
    """,
)


async def _prepare() -> Database:
    database = Database(DSN, min_size=1, max_size=3)
    await database.connect()
    await apply_migrations(database)
    async with database.transaction() as cursor:
        await cursor.execute(f"truncate table {TABLES} restart identity cascade")
        for statement in SEED:
            await cursor.execute(statement)
    return database


@pytest.fixture
async def repository():
    database = await _prepare()
    try:
        yield Repository(database)
    finally:
        await database.close()


async def test_the_real_catalog_queries_return_the_expected_keys():
    """Executes PRIMARY_KEY_QUERY and FOREIGN_KEY_QUERY on a real server.

    This is the regression test for the audit's C1 finding: the primary-key query
    selected `relname` from `pg_constraint`, which does not have that column, so
    every real rehearsal failed with UndefinedColumn while the in-memory double
    passed.
    """
    database = await _prepare()
    try:
        async with database.transaction() as cursor:
            await cursor.execute(PRIMARY_KEY_QUERY, (list(BACKUP_TABLES),))
            primary_keys = {str(row["table_name"]) for row in await cursor.fetchall()}
            await cursor.execute(FOREIGN_KEY_QUERY, (list(BACKUP_TABLES),))
            foreign_keys = [
                (str(row["child_table"]), str(row["parent_table"]))
                for row in await cursor.fetchall()
            ]
    finally:
        await database.close()

    assert set(BACKUP_TABLES) <= primary_keys
    assert REQUIRED_FOREIGN_KEYS <= set(foreign_keys)


async def test_round_trip_restores_a_real_export_and_verifies_it(repository):
    drive = FakeDrive()
    manifest = await BackupService(repository, drive).run()
    assert manifest.status == "VALIDATED"

    # cleanup=False: the caller's pool is open on the same database. Cleanup is
    # asserted by its own test below.
    report = await RestoreRehearsal(drive).run(target_dsn=DSN, cleanup=False)

    assert report["backup_id"] == manifest.backup_id
    assert report["tables"] == manifest.record_counts
    assert report["total_rows"] == sum(manifest.record_counts.values())
    assert report["tables"]["discoveries"] == 1
    assert report["tables_sha256"]
    assert report["smoke_queries"]["discoveries_join_sources"] == 1
    assert report["sample_discovery_id"]
    assert "discoveries_source_id_fkey" in report["foreign_keys_checked"]
    assert report["cleanup"] == {"cleaned": False, "skipped": True}


async def test_a_restored_database_accepts_its_next_rows(repository):
    """Regression: explicit ids used to leave the bigserial sequences at 1.

    A backup stores primary-key values, and the load starts from a truncated table,
    so without ``resync_sequences`` the first row the pipeline inserts in the
    recovered database raised ``UniqueViolation`` on ``analysis_results_pkey`` - a
    restore that reported every count as correct and produced an unusable system.
    """
    drive = FakeDrive()
    manifest = await BackupService(repository, drive).run()
    assert manifest.record_counts["analysis_results"] == 1

    report = await RestoreRehearsal(drive).run(target_dsn=DSN, cleanup=False)

    assert "analysis_results.id" in report["sequences_resynced"]
    assert "pricing_history.id" in report["sequences_resynced"]

    async with repository.database.transaction() as cursor:
        # Exactly the shape the pipeline uses: no explicit id.
        await cursor.execute(
            "insert into analysis_results (discovery_id, provider, prompt_version, "
            "input_fingerprint, payload) select id, 'deterministic', "
            "'after-restore', 'fp-after', '{}'::jsonb from discoveries limit 1"
        )
        await cursor.execute(
            "insert into pricing_history (discovery_id, pricing_status, evidence) "
            "select id, 'UNVERIFIED', 'after restore' from discoveries limit 1"
        )
        await cursor.execute("select count(*) as n from analysis_results")
        assert int((await cursor.fetchone())["n"]) == 2
        await cursor.execute("select count(*) as n from pricing_history")
        assert int((await cursor.fetchone())["n"]) == 2


async def test_a_local_directory_backup_rehearses_identically(repository, tmp_path):
    """The Drive-free destination exercises the identical backup/restore path.

    Google Drive needs an OAuth grant, which left this chain unproven. The archive
    is written, listed, downloaded and checksum-verified through
    ``LocalBackupStore``, then restored by the same ``RestoreRehearsal`` the weekly
    workflow runs - including the sequence resync that makes the result writable.
    """
    store = LocalBackupStore(tmp_path)
    manifest = await BackupService(repository, store).run()

    assert manifest.status == "VALIDATED"
    assert (tmp_path / manifest.file_name).exists()
    assert (tmp_path / (manifest.file_name + ".meta.json")).exists(), (
        "the checksum must be recorded beside the archive, as Drive appProperties does"
    )

    report = await RestoreRehearsal(store).run(target_dsn=DSN, cleanup=False)

    assert report["tables"]["discoveries"] == 1
    assert "analysis_results.id" in report["sequences_resynced"]
    assert report["skipped_candidates"] == []

    async with repository.database.transaction() as cursor:
        # No explicit id: exactly the insert the pipeline performs. It collides on
        # the primary key unless the sequence was advanced past the restored rows.
        await cursor.execute(
            "insert into analysis_results (discovery_id, provider, prompt_version, "
            "input_fingerprint, payload) select id, 'deterministic', "
            "'local-store', 'fp-local', '{}'::jsonb from discoveries limit 1"
        )
        await cursor.execute("select count(*) as n from analysis_results")
        assert int((await cursor.fetchone())["n"]) == 2


async def test_full_rehearsal_drops_the_schema_when_it_finishes(repository):
    drive = FakeDrive()
    await BackupService(repository, drive).run()
    # Release the fixture's pool so the rehearsal owns the database while it wipes
    # the schema, exactly as the workflow's `if: always()` sequence does.
    await repository.database.close()

    report = await RestoreRehearsal(drive).run(target_dsn=DSN)

    assert report["tables"]["discoveries"] == 1
    assert report["cleanup"] == {"cleaned": True, "remaining_tables": []}

    database = Database(DSN, min_size=1, max_size=1)
    await database.connect()
    try:
        async with database.transaction() as cursor:
            await cursor.execute(
                "select table_name from information_schema.tables "
                "where table_schema = 'public'"
            )
            assert await cursor.fetchall() == []
    finally:
        await database.close()


async def test_cleanup_leaves_an_empty_schema():
    database = Database(DSN, min_size=1, max_size=1)
    await database.connect()
    await apply_migrations(database)
    await database.close()

    result = await cleanup_rehearsal(DSN)

    assert result["cleaned"] is True
    assert result["remaining_tables"] == []
