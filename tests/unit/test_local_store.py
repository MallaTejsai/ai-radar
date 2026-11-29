"""Filesystem backup destination used to prove the chain without Drive."""

from __future__ import annotations

import os
import time

import pytest

from ai_radar.operations.drive import DriveError
from ai_radar.operations.local_store import LocalBackupStore


async def test_round_trip_keeps_the_recorded_checksum(tmp_path):
    store = LocalBackupStore(tmp_path)
    payload = b"compressed-bytes"
    uploaded = await store.upload(
        "ai-radar-backup-20260101T000000Z.json.gz",
        payload,
        app_properties={"sha256": "abc123", "backup_id": "backup-1"},
    )

    assert uploaded.id == "ai-radar-backup-20260101T000000Z.json.gz"
    assert uploaded.size == len(payload)
    assert uploaded.created_time, "a listing needs a creation time to sort by"
    assert await store.download(uploaded.id) == payload

    described = await store.metadata(uploaded.id)
    assert described.app_properties == {"sha256": "abc123", "backup_id": "backup-1"}


async def test_listing_is_newest_first_and_ignores_other_files(tmp_path):
    store = LocalBackupStore(tmp_path)
    older = await store.upload("ai-radar-backup-01.json.gz", b"older")
    newer = await store.upload("ai-radar-backup-02.json.gz", b"newer")
    (tmp_path / "notes.txt").write_text("not a backup", encoding="utf-8")

    now = time.time()
    os.utime(tmp_path / older.name, (now - 600, now - 600))
    os.utime(tmp_path / newer.name, (now, now))

    listed = await store.list_backups()
    assert [item.name for item in listed] == [newer.name, older.name]

    # A checksum sidecar must never be offered as a backup candidate.
    await store.upload("ai-radar-backup-03.json.gz", b"x", app_properties={"sha256": "y"})
    names = [item.name for item in await store.list_backups()]
    assert all(not name.endswith(".meta.json") for name in names), names
    assert "ai-radar-backup-03.json.gz" in names


async def test_an_archive_outside_the_directory_is_refused(tmp_path):
    store = LocalBackupStore(tmp_path)
    with pytest.raises(DriveError):
        await store.download("../outside.json.gz")


async def test_a_missing_archive_is_an_error_not_an_empty_read(tmp_path):
    store = LocalBackupStore(tmp_path)
    with pytest.raises(DriveError, match="no such local backup"):
        await store.download("ai-radar-backup-missing.json.gz")


async def test_delete_removes_the_archive_and_its_metadata(tmp_path):
    store = LocalBackupStore(tmp_path)
    uploaded = await store.upload(
        "ai-radar-backup-03.json.gz", b"data", app_properties={"sha256": "x"}
    )
    assert await store.delete(uploaded.id) is True
    assert not (tmp_path / uploaded.name).exists()
    assert not (tmp_path / (uploaded.name + ".meta.json")).exists()
    assert await store.delete(uploaded.id) is False
