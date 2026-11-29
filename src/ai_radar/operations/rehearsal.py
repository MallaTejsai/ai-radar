"""Strict restore rehearsal into a throwaway PostgreSQL instance.

The weekly backup job proves a file was uploaded and hashed. It does not prove the
file can rebuild a working database. This module closes that gap without going
anywhere near production:

* it only ever connects to a *dedicated rehearsal* database - the target guard
  parses the DSN strictly (no multi-host lists, no query-string overrides), refuses
  any host that is not loopback or a service container, any database whose name is
  not an explicit throwaway pattern, any database holding tables that are not part
  of this application's schema, and any endpoint matching the production or
  staging DSN;
* it picks the newest backup whose archive verifies and whose manifest matches its
  rows, skipping (and reporting) a newer file that does not;
* it applies the migrations to an empty database, loads every table, then compares
  row counts with the manifest, checks primary keys and foreign keys, and reads
  real rows back;
* it drops the entire ``public`` schema afterwards, on success and on failure.

Nothing here writes to ``backup_manifests``: marking a production backup as
restore-tested is a separate, deliberate act.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlsplit

from psycopg import Error as PsycopgError
from psycopg.types.json import Jsonb

from ..storage.db import Database, DatabaseError, database_identity, validate_dsn
from ..storage.migrations import MigrationError, apply_migrations
from ..utils.logging import get_logger
from ..utils.redact import scrub
from ..utils.timeutil import utcnow
from .backup import BACKUP_TABLES, EXCLUDED_TABLES, SCHEMA_VERSION
from .drive import DriveClient, DriveError
from .restore import RestoreError, RestoreService, resync_sequences

logger = get_logger(__name__)

#: Schema versions this build can rebuild.
#:
#: Limitation, stated plainly: ``SCHEMA_VERSION`` is a constant written by every
#: backup this build produces, so this tuple cannot currently differ from the
#: version in any archive made by the same build. The check only becomes meaningful
#: when a release deliberately bumps ``SCHEMA_VERSION`` (or adds older versions
#: here) after a breaking schema change; until then it is documentation of intent,
#: not drift detection. Column-level drift is caught by the archive/row checks and
#: by the ``jsonb_populate_recordset`` load, not by this comparison.
SUPPORTED_SCHEMA_VERSIONS: tuple[str, ...] = (SCHEMA_VERSION,)

#: Tokens that mark a database name as throwaway. They are matched as whole
#: ``-``/``_`` delimited words, never as substrings: "pricing" and "social" must
#: not qualify just because they contain the letters "ci".
DISPOSABLE_NAME_TOKENS: tuple[str, ...] = (
    "rehearsal",
    "test",
    "tests",
    "ci",
    "scratch",
    "sandbox",
)

DISPOSABLE_NAME_RE = re.compile(
    r"(?:^|[_-])(?:" + "|".join(DISPOSABLE_NAME_TOKENS) + r")(?:$|[_-])",
    re.IGNORECASE,
)

#: Connection-string query parameters that can redirect a URL somewhere else.
#: libpq honours these after the URL authority has been parsed, so a guard that
#: only inspects host and path would be defeated by e.g. ``?dbname=postgres``.
UNSAFE_QUERY_KEYS = frozenset(
    {
        "host",
        "hostaddr",
        "dbname",
        "database",
        "db",
        "service",
        "services",
        "target_session_attrs",
        "passfile",
    }
)

#: Hosts a rehearsal may reach. A GitHub Actions service container is addressed as
#: ``127.0.0.1`` (ports mapped) or by its single-label service name on a job
#: container network. Everything else - in particular any ``*.supabase.com``
#: endpoint - is refused before a socket is opened.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: Every table this application creates. A database holding anything else is not a
#: dedicated rehearsal database, and cleanup must not drop its schema.
KNOWN_SCHEMA_TABLES: frozenset[str] = frozenset(BACKUP_TABLES) | frozenset(EXCLUDED_TABLES)

#: Foreign keys the restored schema must carry, as (child, parent) pairs. A schema
#: that lost its constraints would restore rows happily and pass a row-count check.
REQUIRED_FOREIGN_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        ("discoveries", "sources"),
        ("discovery_sources", "discoveries"),
        ("discovery_sources", "sources"),
        ("analysis_results", "discoveries"),
        ("pricing_history", "discoveries"),
        ("deliveries", "discoveries"),
    }
)

#: Read-back checks. Each must return a row with an ``n`` column; together they
#: prove the rows are queryable, not merely present.
SMOKE_QUERIES: tuple[tuple[str, str], ...] = (
    ("sources", "select count(*) as n from sources"),
    ("discoveries", "select count(*) as n from discoveries"),
    ("discovery_sources", "select count(*) as n from discovery_sources"),
    ("analysis_results", "select count(*) as n from analysis_results"),
    ("pricing_history", "select count(*) as n from pricing_history"),
    ("deliveries", "select count(*) as n from deliveries"),
    ("workflow_runs", "select count(*) as n from workflow_runs"),
    ("daily_digests", "select count(*) as n from daily_digests"),
    ("backup_manifests", "select count(*) as n from backup_manifests"),
    ("system_state", "select count(*) as n from system_state"),
    (
        "discoveries_join_sources",
        "select count(*) as n from discoveries d join sources s on s.source_id = d.source_id",
    ),
    (
        "discoveries_jsonb",
        "select count(*) as n from discoveries where score_breakdown is not null",
    ),
)

INSERT_SQL = "insert into {table} select * from jsonb_populate_recordset(null::{table}, %s)"

FOREIGN_KEY_QUERY = """
select child.relname as child_table,
       parent.relname as parent_table,
       c.conname as constraint_name,
       (select array_agg(a.attname order by k.ord)
          from unnest(c.conkey) with ordinality as k(attnum, ord)
          join pg_attribute a on a.attrelid = c.conrelid and a.attnum = k.attnum) as child_columns,
       (select array_agg(a.attname order by k.ord)
          from unnest(c.confkey) with ordinality as k(attnum, ord)
          join pg_attribute a on a.attrelid = c.confrelid and a.attnum = k.attnum) as parent_columns
  from pg_constraint c
  join pg_class child on child.oid = c.conrelid
  join pg_class parent on parent.oid = c.confrelid
  join pg_namespace n on n.oid = child.relnamespace
 where c.contype = 'f' and n.nspname = 'public' and child.relname = any(%s)
 order by child.relname, c.conname
"""

# `relname` belongs to pg_class, not pg_constraint: the constraint catalog only
# stores conrelid. Selecting it from the constraint alias is an UndefinedColumn
# error on every real server, so the table name always comes from the join.
PRIMARY_KEY_QUERY = """
select c2.relname as table_name
  from pg_constraint c
  join pg_class c2 on c2.oid = c.conrelid
  join pg_namespace n on n.oid = c2.relnamespace
 where c.contype = 'p' and n.nspname = 'public' and c2.relname = any(%s)
"""

TABLE_QUERY = "select table_name from information_schema.tables where table_schema = 'public'"


class RehearsalError(RestoreError):
    """A rehearsal that cannot prove the backup restores correctly."""


# --------------------------------------------------------------------- guards
def _database_name(dsn: str) -> str:
    return (urlsplit(dsn).path or "").lstrip("/").split("?")[0]


def _is_isolated_host(host: str) -> bool:
    host = host.lower()
    if host in LOOPBACK_HOSTS:
        return True
    # A single-label name is a container service name (e.g. "postgres"); anything
    # with a dot is a DNS name that routes off the runner.
    return bool(host) and "." not in host


def is_disposable_database_name(name: str) -> bool:
    """Whether a database name is an explicit throwaway name."""
    return bool(DISPOSABLE_NAME_RE.search(name))


def parse_rehearsal_dsn(dsn: str) -> str:
    """Reject anything but one unambiguous PostgreSQL URL.

    The connection is not made here. Every rule below fails closed, before libpq
    sees the string, because libpq accepts several forms (multi-host lists,
    percent-encoded characters, keyword/value strings and query parameters) that
    would let a URL that *looks* local connect somewhere else.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL is not configured - the rehearsal needs a dedicated "
            "throwaway database and will never fall back to DATABASE_URL"
        )
    if dsn != dsn.strip() or any(character.isspace() for character in dsn):
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must be a single URL with no whitespace; keyword/value "
            "connection strings and pasted fragments are refused"
        )
    if dsn.count("://") != 1:
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must be exactly one postgresql:// URL, not a "
            "keyword/value connection string or a list of them"
        )
    try:
        parts = urlsplit(dsn)
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError as exc:
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL is malformed; percent-encode reserved characters in "
            "the password or use a letters-and-digits password"
        ) from exc

    if parts.scheme not in ("postgres", "postgresql"):
        raise RehearsalError("REHEARSAL_DATABASE_URL must start with postgresql://")
    if parts.fragment:
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must not carry a #fragment; the target is ambiguous"
        )

    netloc = parts.netloc
    lowered = netloc.lower()
    if "," in netloc or "%2c" in lowered:
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must name one host: multi-host lists (and encoded "
            "commas) are refused, because a fallback host is not on this machine"
        )
    if netloc.count("@") > 1:
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL is ambiguous: more than one @ separates credentials "
            "from the host"
        )
    if not parts.hostname:
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must include an explicit host (localhost or a "
            "service-container name); unix-socket and empty-host forms are refused"
        )

    path = parts.path or ""
    database = path.lstrip("/")
    if not database or "/" in database or "%2f" in database.lower():
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must name exactly one database in its path"
        )

    for pair in parts.query.split("&"):
        if not pair:
            continue
        key = unquote(pair.split("=", 1)[0]).strip().lower()
        if not key:
            raise RehearsalError(
                "REHEARSAL_DATABASE_URL has an empty query parameter, which is ambiguous"
            )
        if key in UNSAFE_QUERY_KEYS or "host" in key or "service" in key:
            raise RehearsalError(
                f"REHEARSAL_DATABASE_URL must not set '{key}' in its query string: libpq "
                "would let it override the host or database the guard just checked"
            )

    return dsn


def assert_rehearsal_target(
    dsn: str,
    *,
    production_dsn: str = "",
    staging_dsn: str = "",
) -> str:
    """Refuse a target that is not a dedicated throwaway database on this machine.

    Five independent checks, so a mistaken variable cannot reach a real project:

    1. the string must be one unambiguous URL (``parse_rehearsal_dsn``);
    2. the host must be loopback or a container service name - this alone excludes
       every Supabase endpoint, before DNS is consulted;
    3. the database name must match an explicit throwaway pattern;
    4. if production or staging DSNs are known, the endpoint must differ from both;
    5. the URL must pass the project's own DSN validation (password present, no
       transaction pooler).

    Messages never include the DSN.
    """
    dsn = parse_rehearsal_dsn(dsn)
    try:
        dsn = validate_dsn(dsn, label="REHEARSAL_DATABASE_URL")
    except DatabaseError as exc:
        raise RehearsalError(scrub(str(exc))) from exc

    host = (urlsplit(dsn).hostname or "").lower()
    if "supabase" in host:
        raise RehearsalError(
            "refusing to rehearse against a Supabase host: the rehearsal must use a "
            "local, throwaway PostgreSQL instance, never production or staging"
        )
    if not _is_isolated_host(host):
        raise RehearsalError(
            "refusing to rehearse against a remote host: REHEARSAL_DATABASE_URL must "
            "point at localhost or a service container (a single-label host name)"
        )
    # Identity comes before the name pattern: pointing the rehearsal at the
    # production DSN must say "this is production", not "this name is not
    # disposable". Full identity, not just the server, because a rehearsal
    # database beside a local development database is the documented setup.
    # Supabase names every database "postgres", so this still refuses production.
    for label, other in (("production", production_dsn), ("staging", staging_dsn)):
        if other and database_identity(dsn) == database_identity(other):
            raise RehearsalError(
                f"refusing to rehearse into the {label} database - point "
                "REHEARSAL_DATABASE_URL at a separate throwaway database"
            )
    name = _database_name(dsn)
    if not is_disposable_database_name(name):
        raise RehearsalError(
            "REHEARSAL_DATABASE_URL must name a dedicated throwaway database (an "
            "explicit word such as ai_radar_rehearsal, ai_radar_test or ai_radar_ci); "
            "a name that merely contains those letters is not enough"
        )
    return dsn


# ---------------------------------------------------------- pure validations
def check_schema_compatibility(manifest: dict[str, Any], tables: dict[str, Any]) -> None:
    """Validate the backup's schema version and table coverage before any SQL.

    See ``SUPPORTED_SCHEMA_VERSIONS`` for what this check can and cannot detect
    today: it refuses a version this build does not know, but every archive this
    build writes carries the same constant, so it is not drift detection.
    """
    version = str(manifest.get("schema_version") or "")
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        supported = ", ".join(SUPPORTED_SCHEMA_VERSIONS)
        raise RehearsalError(
            f"backup schema version {version or '(missing)'} is not supported by this "
            f"build (supported: {supported}); restore it with a matching release"
        )

    unknown = sorted(set(tables) - set(BACKUP_TABLES))
    if unknown:
        raise RehearsalError(
            f"backup contains tables this build does not know: {', '.join(unknown)}"
        )

    missing_data = [table for table in BACKUP_TABLES if table not in tables]
    if missing_data:
        raise RehearsalError(
            f"backup is missing data for tables: {', '.join(missing_data)}"
        )

    counts = manifest.get("record_counts") or {}
    missing_counts = [table for table in BACKUP_TABLES if table not in counts]
    if missing_counts:
        raise RehearsalError(
            "backup manifest has no record count for tables: " + ", ".join(missing_counts)
        )


def check_backup_correspondence(
    manifest: dict[str, Any],
    tables: dict[str, Any],
    *,
    app_properties: dict[str, Any] | None,
) -> None:
    """Prove the chosen Drive file, its manifest and its rows describe one backup.

    ``RestoreService.fetch`` has already matched the downloaded bytes against the
    recorded SHA-256 and recomputed the inner table checksum; this closes the
    remaining gaps - a file whose Drive metadata was never written, or metadata and
    manifest that name different backups.
    """
    props = app_properties or {}
    recorded_sha = str(props.get("sha256") or "")
    if not recorded_sha:
        raise RehearsalError(
            "backup file carries no recorded SHA-256 in Drive - refusing to treat it "
            "as a validated backup"
        )

    backup_id = str(manifest.get("backup_id") or "")
    if not backup_id:
        raise RehearsalError("backup manifest has no backup_id")

    manifest_sha = str(manifest.get("sha256") or "")
    if manifest_sha and manifest_sha != recorded_sha:
        raise RehearsalError(
            "backup manifest checksum does not match the checksum stored with the Drive file"
        )

    recorded_id = str(props.get("backup_id") or "")
    if recorded_id and recorded_id != backup_id:
        raise RehearsalError(
            f"Drive file metadata names backup {recorded_id} but the archive contains "
            f"{backup_id}"
        )

    recorded_version = str(props.get("schema_version") or "")
    manifest_version = str(manifest.get("schema_version") or "")
    if recorded_version and recorded_version != manifest_version:
        raise RehearsalError(
            f"Drive file metadata records schema {recorded_version} but the archive "
            f"contains {manifest_version}"
        )

    counts = manifest.get("record_counts") or {}
    for table in BACKUP_TABLES:
        archived = len(tables.get(table) or [])
        recorded = counts.get(table)
        if recorded is None or int(recorded) != archived:
            raise RehearsalError(
                f"archive rows for {table} ({archived}) do not match its manifest "
                f"count ({recorded})"
            )


def compare_row_counts(
    expected: dict[str, int], restored: dict[str, int]
) -> dict[str, dict[str, int | None]]:
    """Every backed-up table must match the manifest exactly, including zero."""
    return {
        table: {"expected": expected.get(table), "restored": restored.get(table)}
        for table in BACKUP_TABLES
        if expected.get(table) != restored.get(table)
    }


def missing_tables(created: set[str], *, required: tuple[str, ...] = BACKUP_TABLES) -> list[str]:
    return [table for table in required if table not in created]


def unknown_tables(created: Iterable[str]) -> list[str]:
    """Tables that are not part of this application's schema."""
    return sorted(set(created) - KNOWN_SCHEMA_TABLES)


def orphan_query(
    child: str, parent: str, child_columns: list[str], parent_columns: list[str]
) -> str:
    """Count child rows whose foreign key value points at no parent row.

    NULL keys are excluded: a nullable FK is not an orphan.
    """
    if not child_columns or len(child_columns) != len(parent_columns):
        raise RehearsalError("cannot build a foreign-key check without matching columns")
    not_null = ", ".join(f'ch."{column}"' for column in child_columns)
    matches = " and ".join(
        f'pa."{parent_column}" = ch."{child_column}"'
        for child_column, parent_column in zip(child_columns, parent_columns)
    )
    return (
        f'select count(*) as n from "{child}" ch '
        f"where ({not_null}) is not null "
        f'and not exists (select 1 from "{parent}" pa where {matches})'
    )


# ------------------------------------------------------------------- service
class RestoreRehearsal:
    def __init__(
        self,
        drive: DriveClient | None,
        *,
        production_dsn: str = "",
        staging_dsn: str = "",
        database_factory: Callable[..., Database] = Database,
    ) -> None:
        self._drive = drive
        self._production_dsn = production_dsn
        self._staging_dsn = staging_dsn
        self._database_factory = database_factory

    def _guard(self, dsn: str) -> str:
        return assert_rehearsal_target(
            dsn,
            production_dsn=self._production_dsn,
            staging_dsn=self._staging_dsn,
        )

    async def run(
        self,
        *,
        target_dsn: str,
        file_id: str | None = None,
        cleanup: bool = True,
    ) -> dict[str, Any]:
        target = self._guard(target_dsn)

        service = RestoreService(self._drive, production_dsn=self._production_dsn)
        # fetch() verifies the Drive checksum and the inner table checksum, and
        # refuses a file with no recorded SHA-256. Nothing has connected yet.
        manifest, payload, tables, candidate, skipped = await self._select_backup(
            service, file_id
        )
        check_schema_compatibility(manifest, tables)

        try:
            report = await self._restore_and_verify(
                target, manifest=manifest, payload=payload, tables=tables
            )
        except BaseException:  # noqa: BLE001 - cleanup must run either way
            if cleanup:
                await self._attempt_cleanup(target)
            raise

        report["backup_file"] = candidate.name if candidate is not None else file_id
        report["skipped_candidates"] = skipped
        if cleanup:
            report["cleanup"] = await cleanup_rehearsal(
                target,
                production_dsn=self._production_dsn,
                staging_dsn=self._staging_dsn,
                database_factory=self._database_factory,
            )
        else:
            report["cleanup"] = {"cleaned": False, "skipped": True}
        return report

    async def _select_backup(
        self, service: RestoreService, file_id: str | None
    ) -> tuple[dict[str, Any], bytes, dict[str, Any], Any, list[dict[str, str]]]:
        """Pick the newest Drive file that verifies, skipping and reporting others.

        "Newest" is Drive's ``createdTime`` order (``list_backups`` asks for it
        descending); the sort here is explicit so an unsorted client cannot change
        which archive is rehearsed. There is no database in this job, so the
        ``VALIDATED`` status recorded by the backup job is not readable; validation
        means the archive passes the integrity chain this module can check itself.
        A newer file that fails is never silently used: it is reported in
        ``skipped_candidates``.
        """
        if self._drive is None or not self._drive.configured:
            raise RehearsalError("Google Drive is not configured")

        skipped: list[dict[str, str]] = []
        if file_id:
            candidates: list[Any] = [None]
        else:
            try:
                files = await self._drive.list_backups()
            except DriveError as exc:
                raise RehearsalError(f"could not list backups: {exc}") from exc
            if not files:
                raise RehearsalError("no backup files found in the configured Drive folder")
            candidates = sorted(files, key=lambda item: item.created_time or "", reverse=True)

        for candidate in candidates:
            identifier = candidate.id if candidate is not None else str(file_id)
            label = candidate.name if candidate is not None else identifier
            try:
                manifest, payload, tables = await service.fetch(identifier)
                properties = (
                    candidate.app_properties
                    if candidate is not None
                    else (await self._metadata(identifier)).app_properties
                )
                check_backup_correspondence(
                    manifest, tables, app_properties=properties
                )
            except RestoreError as exc:
                skipped.append({"file": label, "reason": scrub(str(exc))})
                logger.warning("restore_rehearsal_backup_skipped", file=label, error=str(exc))
                continue
            return manifest, payload, tables, candidate, skipped

        newest = skipped[0]["reason"] if skipped else "no candidate backup"
        raise RehearsalError(
            "no backup passed verification; the newest candidate failed: " + newest
        )

    async def _metadata(self, file_id: str):
        try:
            return await self._drive.metadata(file_id)
        except DriveError as exc:
            raise RehearsalError(f"could not read backup metadata: {exc}") from exc

    async def _restore_and_verify(
        self,
        target: str,
        *,
        manifest: dict[str, Any],
        payload: bytes,
        tables: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            database = self._database_factory(target, min_size=1, max_size=2)
            await database.connect()
        except DatabaseError as exc:
            raise RehearsalError(
                f"could not connect to the rehearsal database: {scrub(str(exc))}"
            ) from exc

        try:
            await _assert_dedicated_schema(database)
            applied = await apply_migrations(database)
            created = await _table_names(database)
            missing = missing_tables(created)
            if missing:
                raise RehearsalError(
                    "the migrated rehearsal schema is missing tables: " + ", ".join(missing)
                )

            async with database.transaction() as cursor:
                await cursor.execute(
                    "truncate table " + ", ".join(BACKUP_TABLES) + " restart identity cascade"
                )
                for table in BACKUP_TABLES:
                    rows = tables.get(table) or []
                    if not rows:
                        continue
                    await cursor.execute(INSERT_SQL.format(table=table), (Jsonb(rows),))

            # A restored database must accept the next write, not merely hold the
            # backed-up rows: explicit ids leave the sequences at 1 otherwise.
            sequences = await resync_sequences(database)

            restored = await _row_counts(database)
            mismatches = compare_row_counts(manifest.get("record_counts") or {}, restored)
            if mismatches:
                raise RehearsalError(
                    f"row counts do not match the manifest: {mismatches}"
                )

            constraints = await _verify_constraints(database)
            smoke = await _smoke_queries(database)
            sample = await _sample_row(database)

            report = {
                "backup_id": manifest.get("backup_id"),
                "backup_created_at": manifest.get("created_at"),
                "schema_version": manifest.get("schema_version"),
                "tables_sha256": manifest.get("tables_sha256"),
                "payload_bytes": len(payload),
                "rehearsed_at": utcnow().isoformat(),
                "migrations_applied": applied,
                "tables": restored,
                "sequences_resynced": sequences,
                "total_rows": sum(restored.values()),
                "primary_keys": constraints["primary_keys"],
                "foreign_keys_checked": constraints["foreign_keys"],
                "smoke_queries": smoke,
                "sample_discovery_id": sample,
            }
            logger.info(
                "restore_rehearsal_completed",
                backup_id=report["backup_id"],
                tables=len(restored),
                rows=report["total_rows"],
                foreign_keys=len(constraints["foreign_keys"]),
            )
            return report
        except RehearsalError:
            raise
        except (PsycopgError, MigrationError, DatabaseError) as exc:
            # Domain error with the cause preserved for logs, never the DSN: the
            # message is scrubbed, the exception chain keeps the detail.
            raise RehearsalError(
                "rehearsal SQL step failed: " + scrub(str(exc))
            ) from exc
        finally:
            await database.close()

    async def _attempt_cleanup(self, target: str) -> None:
        """Best-effort wipe after a failure; never masks the original error."""
        try:
            await cleanup_rehearsal(
                target,
                production_dsn=self._production_dsn,
                staging_dsn=self._staging_dsn,
                database_factory=self._database_factory,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("restore_rehearsal_cleanup_failed", error=scrub(str(exc)))


async def _table_names(database: Database) -> set[str]:
    async with database.transaction() as cursor:
        await cursor.execute(TABLE_QUERY)
        return {str(row["table_name"]) for row in await cursor.fetchall()}


async def _assert_dedicated_schema(database: Database) -> None:
    """Refuse a database that holds anything outside this application's schema."""
    foreign = unknown_tables(await _table_names(database))
    if foreign:
        raise RehearsalError(
            "refusing to use this database: it contains tables that are not part of "
            "this application's schema (" + ", ".join(foreign) + "); point "
            "REHEARSAL_DATABASE_URL at a dedicated rehearsal database"
        )


async def _row_counts(database: Database) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with database.transaction() as cursor:
        for table in BACKUP_TABLES:
            await cursor.execute(f"select count(*) as n from {table}")  # noqa: S608 - allowlist
            row = await cursor.fetchone()
            counts[table] = int(row["n"])
    return counts


async def _verify_constraints(database: Database) -> dict[str, list[str]]:
    """Prove the schema kept its primary and foreign keys, and that no row is orphaned."""
    expected = list(BACKUP_TABLES)
    async with database.transaction() as cursor:
        await cursor.execute(PRIMARY_KEY_QUERY, (expected,))
        primary_keys = sorted(str(row["table_name"]) for row in await cursor.fetchall())
        await cursor.execute(FOREIGN_KEY_QUERY, (expected,))
        foreign_keys = [dict(row) for row in await cursor.fetchall()]

    without_pk = [table for table in BACKUP_TABLES if table not in primary_keys]
    if without_pk:
        raise RehearsalError(
            "restored tables have no primary key: " + ", ".join(without_pk)
        )

    present = {(row["child_table"], row["parent_table"]) for row in foreign_keys}
    absent = sorted(REQUIRED_FOREIGN_KEYS - present)
    if absent:
        raise RehearsalError(
            "restored schema is missing required foreign keys: "
            + ", ".join(f"{child}->{parent}" for child, parent in absent)
        )

    checked: list[str] = []
    async with database.transaction() as cursor:
        for row in foreign_keys:
            sql = orphan_query(
                str(row["child_table"]),
                str(row["parent_table"]),
                [str(column) for column in row["child_columns"]],
                [str(column) for column in row["parent_columns"]],
            )
            await cursor.execute(sql)
            orphans = int((await cursor.fetchone())["n"])
            if orphans:
                raise RehearsalError(
                    f"{orphans} orphan row(s) in {row['child_table']}.{row['constraint_name']} "
                    f"after restore"
                )
            checked.append(str(row["constraint_name"]))
    return {"primary_keys": primary_keys, "foreign_keys": checked}


async def _smoke_queries(database: Database) -> dict[str, int]:
    results: dict[str, int] = {}
    async with database.transaction() as cursor:
        for name, sql in SMOKE_QUERIES:
            await cursor.execute(sql)
            row = await cursor.fetchone()
            results[name] = int(row["n"]) if row else 0
    return results


async def _sample_row(database: Database) -> str | None:
    """Read one real row back, so a successful restore is not just counts."""
    async with database.transaction() as cursor:
        await cursor.execute("select id::text as id from discoveries limit 1")
        row = await cursor.fetchone()
    return str(row["id"]) if row else None


async def cleanup_rehearsal(
    target_dsn: str,
    *,
    production_dsn: str = "",
    staging_dsn: str = "",
    database_factory: Callable[..., Database] = Database,
) -> dict[str, Any]:
    """Drop the rehearsal schema and prove the database is empty again.

    Destructive and deliberately blunt: this removes the whole ``public`` schema,
    with every object in it. It therefore refuses to run unless the target is a
    dedicated rehearsal database - the same URL/host/name/endpoint guard as a
    rehearsal, plus every existing table must belong to this application. A
    database holding anything else is left untouched.
    """
    target = assert_rehearsal_target(
        target_dsn,
        production_dsn=production_dsn,
        staging_dsn=staging_dsn,
    )
    try:
        database = database_factory(target, min_size=1, max_size=1)
        await database.connect()
    except DatabaseError as exc:
        raise RehearsalError(
            f"could not connect to the rehearsal database: {scrub(str(exc))}"
        ) from exc

    try:
        await _assert_dedicated_schema(database)
        async with database.transaction() as cursor:
            await cursor.execute("drop schema public cascade")
            await cursor.execute("create schema public")
        remaining = sorted(await _table_names(database))
        if remaining:
            raise RehearsalError(
                "rehearsal cleanup left tables behind: " + ", ".join(remaining)
            )
        logger.info("restore_rehearsal_cleaned")
        return {"cleaned": True, "remaining_tables": remaining}
    except RehearsalError:
        raise
    except (PsycopgError, DatabaseError) as exc:
        raise RehearsalError(
            "could not clear the rehearsal schema: " + scrub(str(exc))
        ) from exc
    finally:
        await database.close()
