"""A failed connection must name the cause, not the pool's generic timeout.

The pool reports "pool initialization incomplete after 20.0 sec" for a rejected
password, an unknown tenant and an unresolvable host alike, which is how a wrong
credential was mistaken for a network problem.
"""

from __future__ import annotations

import pytest

from ai_radar.storage import db

DSN = (
    "postgresql://postgres.abcdefghijklmnopqrst:s3cr3t-value"
    "@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres?sslmode=require"
)
ENDPOINT = (
    "postgres.abcdefghijklmnopqrst@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres"
)


class _FailingPool:
    def __init__(self, **_kwargs) -> None:
        pass

    async def open(self, **_kwargs) -> None:
        raise RuntimeError("pool initialization incomplete after 20.0 sec")

    async def close(self) -> None:
        return None


@pytest.fixture
def failing_pool(monkeypatch):
    monkeypatch.setattr(db, "AsyncConnectionPool", lambda **kwargs: _FailingPool(**kwargs))
    return monkeypatch


def _probe_raises(monkeypatch, message: str) -> None:
    class _Conn:
        @staticmethod
        async def connect(*_args, **_kwargs):
            raise RuntimeError(message)

    monkeypatch.setattr(db, "AsyncConnection", _Conn)


async def test_a_rejected_password_is_named_and_the_secret_stays_out(failing_pool):
    _probe_raises(
        failing_pool,
        'connection failed: FATAL:  password authentication failed for user "postgres"',
    )
    database = db.Database(DSN)

    with pytest.raises(db.DatabaseError) as caught:
        await database.connect()

    message = str(caught.value)
    assert "rejected the password" in message
    assert ENDPOINT in message
    assert "password authentication failed" in message
    assert "s3cr3t-value" not in message


async def test_an_unknown_tenant_is_not_reported_as_a_bad_password(failing_pool):
    _probe_raises(
        failing_pool,
        "connection failed: FATAL:  (ENOTFOUND) tenant/user postgres.abcdefghijklmnopqrst not found",
    )
    database = db.Database(DSN)

    with pytest.raises(db.DatabaseError) as caught:
        await database.connect()

    message = str(caught.value)
    assert "does not know this project tenant" in message
    assert "rejected the password" not in message


async def test_a_missing_pooler_username_form_is_called_out(failing_pool):
    _probe_raises(
        failing_pool,
        "connection failed: FATAL:  (ENOIDENTIFIER) no tenant identifier provided "
        "(external_id or sni_hostname required)",
    )
    database = db.Database(DSN)

    with pytest.raises(db.DatabaseError) as caught:
        await database.connect()

    assert "postgres.<project-reference>" in str(caught.value)


async def test_an_unresolvable_host_is_reported_as_such(failing_pool):
    _probe_raises(
        failing_pool,
        "failed to resolve host 'db.example.supabase.co': [Errno 11001] getaddrinfo failed",
    )
    database = db.Database(DSN)

    with pytest.raises(db.DatabaseError) as caught:
        await database.connect()

    assert "the host does not resolve" in str(caught.value)
