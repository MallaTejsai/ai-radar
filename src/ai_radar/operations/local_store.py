"""A filesystem backup destination with the same contract as :class:`DriveClient`.

Google Drive needs an OAuth grant, which is an operator credential, not code. That
made the entire backup -> verify -> restore chain untestable without it, and the
`backup --local-dir` shortcut only wrote a file: nothing could restore from it.

This store implements the same five methods the backup and restore services call
(``upload``, ``download``, ``metadata``, ``list_backups``, ``delete``), so
``BackupService``, ``RestoreService`` and ``RestoreRehearsal`` run unchanged against
a directory. The recorded SHA-256 lives in a sidecar ``.meta.json`` exactly as it
lives in Drive ``appProperties``: outside the bytes it describes, so a restore into
a fresh database can still verify it.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from ..utils.logging import get_logger
from .drive import DriveError, DriveFile

logger = get_logger(__name__)

META_SUFFIX = ".meta.json"


class LocalBackupStore:
    """Directory-backed backup store, interface-compatible with ``DriveClient``."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory).expanduser().resolve()

    @property
    def configured(self) -> bool:
        return True

    # ------------------------------------------------------------------ helpers
    def _path(self, file_id: str) -> Path:
        """Resolve one file inside the store, refusing anything path-like."""
        name = str(file_id)
        if not name or Path(name).name != name or name in {".", ".."}:
            raise DriveError(f"invalid local backup id: {file_id!r}")
        return self.directory / name

    def _describe(self, path: Path) -> DriveFile:
        stat = path.stat()
        properties: dict[str, str] = {}
        meta = path.with_name(path.name + META_SUFFIX)
        if meta.exists():
            try:
                loaded = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise DriveError(f"unreadable metadata for {path.name}: {exc}") from exc
            if isinstance(loaded, dict):
                properties = {str(k): str(v) for k, v in loaded.items()}
        created = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        return DriveFile(
            id=path.name,
            name=path.name,
            size=stat.st_size,
            created_time=created.isoformat().replace("+00:00", "Z"),
            app_properties=properties,
        )

    # --------------------------------------------------------------------- API
    async def upload(
        self,
        name: str,
        data: bytes,
        *,
        mime_type: str = "application/gzip",
        app_properties: dict[str, str] | None = None,
    ) -> DriveFile:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(name)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(data)
        temporary.replace(path)
        if app_properties:
            path.with_name(path.name + META_SUFFIX).write_text(
                json.dumps(app_properties, sort_keys=True), encoding="utf-8"
            )
        logger.info("local_backup_stored", file=path.name, bytes=len(data))
        return self._describe(path)

    async def download(self, file_id: str) -> bytes:
        path = self._path(file_id)
        if not path.exists():
            raise DriveError(f"no such local backup: {file_id}")
        return path.read_bytes()

    async def metadata(self, file_id: str) -> DriveFile:
        path = self._path(file_id)
        if not path.exists():
            raise DriveError(f"no such local backup: {file_id}")
        return self._describe(path)

    async def list_backups(self, name_prefix: str = "ai-radar-backup-") -> list[DriveFile]:
        if not self.directory.exists():
            return []
        files = [
            self._describe(path)
            for path in self.directory.iterdir()
            # The sidecar carries the checksum; it is not an archive. Listing it
            # made every restore try to gunzip JSON metadata first and report a
            # spurious "skipped candidate".
            if path.is_file()
            and path.name.startswith(name_prefix)
            and not path.name.endswith(META_SUFFIX)
        ]
        return sorted(files, key=lambda item: item.created_time or "", reverse=True)

    async def delete(self, file_id: str) -> bool:
        path = self._path(file_id)
        if not path.exists():
            return False
        path.unlink()
        meta = path.with_name(path.name + META_SUFFIX)
        if meta.exists():
            meta.unlink()
        return True
