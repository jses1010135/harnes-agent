"""Health report and online backup."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from ctxstore.registry import method

API_VERSION = "1.0"


class AdminMixin:
    # Set by whoever runs a write queue in front of the manager; on its own there is none.
    writer_queue_depth_source: Callable[[], int] | None = None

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
        """Copy the live database to a file under <root>/backups."""
        backups = (self.root / "backups").resolve()
        dest = Path(dest_path).resolve()
        if backups not in dest.parents or dest.is_dir():
            raise ValueError(f"backup destination must be a file under {backups}")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except (FileExistsError, NotADirectoryError):
            raise ValueError(f"backup destination is under a file: {dest}") from None
        try:
            with closing(sqlite3.connect(dest)) as target:
                self._conn().backup(target)
        except sqlite3.DatabaseError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_NOTADB:
                raise
            raise ValueError(f"backup destination is not a database: {dest}") from None
