"""`backup --local-dir` must write an archive that `restore --local-dir` accepts.

It used to take a shortcut (`run_local`) that wrote the file but no checksum
beside it, so the archive looked fine and every restore refused it with
"backup carries no recorded SHA-256".
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import ai_radar.cli as cli


async def test_local_backup_runs_the_verified_store_path(tmp_path, monkeypatch):
    seen: dict[str, object] = {}

    class _SpyService:
        def __init__(self, repository, destination):
            seen["destination"] = destination

        async def run(self, *, retention: int = 12):
            seen["run"] = True
            seen["retention"] = retention
            return SimpleNamespace(model_dump=lambda mode="json": {"status": "VALIDATED"})

        async def run_local(self, directory):  # must not be used by the CLI
            seen["run_local"] = directory

    @asynccontextmanager
    async def _fake_context(config, **_kwargs):
        yield SimpleNamespace(repo=object(), drive=None)

    monkeypatch.setattr(cli, "build_context", _fake_context)
    monkeypatch.setattr(cli, "BackupService", _SpyService)

    args = SimpleNamespace(local_dir=str(tmp_path), retention=7)
    code = await cli.cmd_backup(SimpleNamespace(), args)

    assert code == cli.EXIT_OK
    assert "run" in seen, "the verified upload path was bypassed"
    assert "run_local" not in seen, "the unverified shortcut came back"
    assert seen["retention"] == 7
    assert isinstance(seen["destination"], cli.LocalBackupStore)
