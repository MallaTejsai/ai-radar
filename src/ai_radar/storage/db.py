"""PostgreSQL access: pooling, transactions and the run lock.

Supabase Postgres is reached with a standard connection string over TLS. There is
no in-memory fallback in production paths: if the database is unreachable the
pipeline fails loudly rather than pretending to remember things.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator

import psycopg
from psycopg import AsyncConnection, AsyncCursor
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from ..utils.logging import get_logger

logger = get_logger(__name__)


class DatabaseError(RuntimeError):
    """Raised when the database cannot be reached or a statement fails."""


class Database:
    """Thin async wrapper around a bounded connection pool."""

    def __init__(
        self,
        dsn: str,
        *,
        min_size: int = 1,
        max_size: int = 6,
        connect_timeout: float = 20.0,
    ) -> None:
        if not dsn:
            raise DatabaseError("DATABASE_URL is not configured")
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._connect_timeout = connect_timeout
        self._pool: AsyncConnectionPool | None = None

    async def connect(self) -> None:
        if self._pool is not None:
            return
        self._pool = AsyncConnectionPool(
            conninfo=self._dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            open=False,
            # Supabase's pooler needs a short keepalive; a long-idle connection is
            # routinely dropped server-side.
            kwargs={"application_name": "ai-radar", "connect_timeout": int(self._connect_timeout)},
            timeout=self._connect_timeout,
        )
        try:
            await self._pool.open(wait=True, timeout=self._connect_timeout)
        except Exception as exc:  # noqa: BLE001
            await self._pool.close()
            self._pool = None
            raise DatabaseError(f"could not connect to PostgreSQL: {exc}") from exc

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise DatabaseError("database is not connected - call connect() first")
        return self._pool

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncCursor[dict]]:
        """Yield a dict cursor inside a transaction that commits on success."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor(row_factory=dict_row) as cursor:
                    yield cursor

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncConnection]:
        """Hold one connection open (needed for session-scoped advisory locks)."""
        async with self.pool.connection() as conn:
            yield conn

    async def ping(self) -> bool:
        try:
            async with self.pool.connection() as conn:
                async with conn.cursor() as cursor:
                    await cursor.execute("select 1")
                    row = await cursor.fetchone()
                    return bool(row and row[0] == 1)
        except (psycopg.Error, DatabaseError) as exc:
            logger.error("database_ping_failed", error=str(exc))
            return False

    async def server_time(self):
        async with self.pool.connection() as conn:
            async with conn.cursor() as cursor:
                await cursor.execute("select now()")
                row = await cursor.fetchone()
                return row[0] if row else None


class RunLock:
    """Session-scoped PostgreSQL advisory lock.

    GitHub Actions can start two runs within seconds of each other (schedule plus
    manual dispatch, or a delayed run overlapping the next slot). The lock makes
    the second run exit immediately instead of double-sending notifications.
    """

    def __init__(self, database: Database, name: str, *, timeout_seconds: int = 20) -> None:
        self._database = database
        self._name = name
        self._timeout = timeout_seconds
        self._conn: AsyncConnection | None = None
        self.acquired = False

    async def __aenter__(self) -> "RunLock":
        self._conn = await self._database.pool.getconn()
        deadline = asyncio.get_running_loop().time() + max(1, self._timeout)
        try:
            while True:
                async with self._conn.cursor() as cursor:
                    await cursor.execute(
                        "select pg_try_advisory_lock(hashtext(%s))", (self._name,)
                    )
                    row = await cursor.fetchone()
                    acquired = bool(row and row[0])
                if acquired:
                    self.acquired = True
                    logger.info("run_lock_acquired", lock=self._name)
                    return self
                if asyncio.get_running_loop().time() >= deadline:
                    logger.warning("run_lock_busy", lock=self._name)
                    return self
                await asyncio.sleep(1.0)
        except Exception:
            await self._release_connection()
            raise
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._conn is not None:
            try:
                if self.acquired:
                    async with self._conn.cursor() as cursor:
                        await cursor.execute(
                            "select pg_advisory_unlock(hashtext(%s))", (self._name,)
                        )
                    self.acquired = False
            finally:
                await self._release_connection()

    async def _release_connection(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await self._database.pool.putconn(conn)
