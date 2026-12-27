"""Records of code edits, one row per changed file, kept for listing and undo."""

import json

from ctxstore.errors import StorageConflictError
from ctxstore.registry import method
from ctxstore.timeutil import days_ago_iso, now_iso

_EDIT_COLUMNS = "edit_id, repo, uri, op, status, created_at, undone_at"
_FILE_COLUMNS = ("path", "before_hash", "after_hash", "before_content", "diff")


def _check_files(files: list[dict]) -> None:
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list")
    paths = set()
    for file in files:
        if not isinstance(file, dict) or not set(file) <= set(_FILE_COLUMNS):
            raise ValueError(f"each file may only have {', '.join(_FILE_COLUMNS)}")
        if not isinstance(file.get("path"), str) or file["path"] in paths:
            raise ValueError("each file needs its own path")
        paths.add(file["path"])
        # A str would be stored as TEXT and read back as str.
        if not isinstance(file.get("before_content"), (bytes, type(None))):
            raise ValueError("before_content must be bytes")


class CodeEditsMixin:
    @method("write")
    def record_code_edit(
        self, edit_id: str, *, repo: str, uri: str, op: str, files: list[dict]
    ) -> None:
        _check_files(files)
        columns = ("edit_id", "repo", "uri", "op", "created_at", *_FILE_COLUMNS)
        sql = (f"INSERT INTO code_edits({', '.join(columns)})"
               f" VALUES ({', '.join('?' * len(columns))})")
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM code_edits WHERE edit_id = ?", (edit_id,)).fetchone():
                raise StorageConflictError(f"edit_id already recorded: {edit_id}")
            # One time for the whole edit, so that its rows are purged together.
            edit = (edit_id, repo, uri, op, now_iso())
            conn.executemany(
                sql, [(*edit, *(file.get(key) for key in _FILE_COLUMNS)) for file in files]
            )

    @method("read")
    def get_code_edit(self, edit_id: str) -> dict | None:
        rows = self._conn().execute(
            f"SELECT {_EDIT_COLUMNS}, {', '.join(_FILE_COLUMNS)} FROM code_edits"
            " WHERE edit_id = ? ORDER BY rowid",
            (edit_id,),
        ).fetchall()
        if not rows:
            return None
        return {
            **{key: rows[0][key] for key in _EDIT_COLUMNS.split(", ")},
            "files": [{key: row[key] for key in _FILE_COLUMNS} for row in rows],
        }

    @method("write")
    def mark_code_edit_undone(self, edit_id: str) -> bool:
        """False if there is no such edit or it is undone already."""
        with self._write() as conn:
            return conn.execute(
                "UPDATE code_edits SET status = 'undone', undone_at = ?"
                " WHERE edit_id = ? AND status = 'applied'",
                (now_iso(), edit_id),
            ).rowcount > 0

    @method("read")
    def list_code_edits(
        self, *, repo: str | None = None, path: str | None = None, limit: int = 50
    ) -> list[dict]:
        """Newest first, one entry per edit with the paths it changed."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        try:
            rows = self._conn().execute(
                f"SELECT {_EDIT_COLUMNS}, json_group_array(path) AS paths FROM code_edits"
                " WHERE (?1 IS NULL OR repo = ?1) AND (?2 IS NULL OR edit_id IN"
                "   (SELECT edit_id FROM code_edits WHERE path = ?2))"
                " GROUP BY edit_id ORDER BY created_at DESC, max(rowid) DESC LIMIT ?3",
                (repo, path, limit),
            ).fetchall()
        except OverflowError as error:
            raise ValueError(f"number too large: {error}") from None
        return [{**dict(row), "paths": sorted(json.loads(row["paths"]))} for row in rows]

    @method("idempotent")
    def purge_code_edits(self, older_than_days: int = 30) -> int:
        """Delete old records; returns how many edits they made up."""
        if type(older_than_days) is not int or older_than_days < 0:
            raise ValueError("older_than_days must be a non-negative integer")
        try:
            cutoff = days_ago_iso(older_than_days)
        except OverflowError:
            raise ValueError("older_than_days is too large") from None
        with self._write() as conn:
            count = conn.execute(
                "SELECT count(DISTINCT edit_id) FROM code_edits WHERE created_at < ?", (cutoff,)
            ).fetchone()[0]
            conn.execute("DELETE FROM code_edits WHERE created_at < ?", (cutoff,))
        return count
