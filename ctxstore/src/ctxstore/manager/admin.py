"""Health report and online backup."""

import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from ctxstore.errors import StorageBusyError
from ctxstore.registry import method

API_VERSION = "1.0"
_SQLITE_DONE = 101  # the sqlite3 module has no constant for it


class AdminMixin:
    # Set by whoever runs a write queue in front of the manager; on its own there is none.
    writer_queue_depth_source: Callable[[], int] | None = None
    # How long a backup may take before it gives up with STORAGE_BUSY (R17).
    backup_timeout_seconds: float = 300

    @method("read")
    def health(self) -> dict:
        source = self.writer_queue_depth_source
        return {
            "status": "ok",
            "api_version": API_VERSION,
            "schema_version": self._conn().execute(
                "SELECT max(version) FROM schema_version"
            ).fetchone()[0],
            "embedding_dim": self.embedding_dim,
            "writer_queue_depth": 0 if source is None else source(),
        }

    @method("write", batchable=False, http=False)
    def backup(self, dest_path: str) -> None:
        """Copy the live database to a file under <root>/backups.

        A relative dest_path is relative to <root>/backups; an absolute one must be under it.

        It reads through a connection of its own, in one step (WAL lets writers go on; a paged
        copy would restart after every commit). A destination that stays locked ends in
        STORAGE_BUSY after backup_timeout_seconds. A file this call created is removed if the
        backup fails.
        """
        backups = (self.root / "backups").resolve()
        dest = (backups / dest_path).resolve()  # an absolute dest_path replaces backups
        if backups not in dest.parents or dest.is_dir():
            raise ValueError(f"backup destination must be a file under {backups}")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError):
            raise ValueError(f"backup destination is under a file: {dest}") from None
        timeout = self.backup_timeout_seconds
        deadline = time.monotonic() + timeout

        def progress(status: int, remaining: int, total: int) -> None:
            # Also called after the last step: a finished copy is never too late.
            if status != _SQLITE_DONE and time.monotonic() > deadline:
                raise StorageBusyError(f"backup did not finish within {timeout} s: {dest}")

        existed = dest.exists()
        try:
            try:
                # timeout=0: a locked destination makes each step return at once, so the
                # deadline is checked between retries instead of waiting in SQLite.
                with closing(sqlite3.connect(self._db_path, timeout=0)) as source, \
                        closing(sqlite3.connect(dest, timeout=0)) as target:
                    source.backup(target, pages=-1, progress=progress, sleep=0.05)
            except sqlite3.DatabaseError as error:
                if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_NOTADB:
                    raise
                raise ValueError(f"backup destination is not a database: {dest}") from None
        except BaseException:
            if not existed:
                dest.unlink(missing_ok=True)
            raise
