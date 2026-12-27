"""The file registry: copied files under <root>/files and registered external files."""

import hashlib
import os
import unicodedata
from pathlib import Path
from uuid import uuid4

from ctxstore.errors import StorageConflictError, StorageNotFoundError
from ctxstore.registry import method

_CATEGORIES = ("doc", "code")
_CAS_ATTEMPTS = 3  # update_file_status rounds before giving up on a busy row
_FORBIDDEN_CHARS = frozenset('/\\<>:"|?*')
# Device names on Windows, with or without an extension.
_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL", *(f"{port}{n}" for port in ("COM", "LPT") for n in range(1, 10))]
)


def _check_category(category: str) -> None:
    if category not in _CATEGORIES:
        raise ValueError(f"invalid category: {category!r}")


def _check_file_name(name: str) -> None:
    """The name becomes part of a path, so it must be legal on Windows too, on every OS."""
    if (
        not name
        or any(c in _FORBIDDEN_CHARS or unicodedata.category(c) == "Cc" for c in name)
        or name[-1] in ". "
        or name.split(".")[0].rstrip(" ").upper() in _RESERVED_NAMES
        or len(name.encode()) > 240  # leaves room for the id prefix
    ):
        raise ValueError(f"invalid file name: {name!r}")


def sha256_file(path: str | Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class FilesMixin:
    def _file_row(self, file_id: str) -> dict | None:
        row = self._conn().execute(
            "SELECT * FROM file_registry WHERE file_id = ?", (file_id,)
        ).fetchone()
        return dict(row) if row else None

    def _disk_path(self, row: dict) -> Path:
        """Copied files are stored relative to root; external paths are absolute."""
        return self.root / row["file_path"]

    @method("write", batchable=False)
    def save_file(self, category: str, file_name: str, content: bytes) -> str:
        _check_category(category)
        _check_file_name(file_name)
        file_id = f"f_{uuid4().hex[:12]}"
        relative = f"files/{category}/{file_id}_{file_name}"
        path = self.root / relative
        try:
            path.write_bytes(content)
            with self._write() as conn:
                conn.execute(
                    "INSERT INTO file_registry(file_id, category, file_name, file_path, source_type,"
                    " content_hash, size_bytes, mtime) VALUES (?, ?, ?, ?, 'copied', ?, ?, ?)",
                    (file_id, category, file_name, relative, hashlib.sha256(content).hexdigest(),
                     len(content), path.stat().st_mtime),
                )
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return file_id

    @method("read")
    def read_file(self, file_id: str) -> bytes:
        row = self._file_row(file_id)
        if row is None:
            raise StorageNotFoundError(f"file not found: {file_id}")
        try:
            return self._disk_path(row).read_bytes()
        except FileNotFoundError:
            raise StorageNotFoundError(f"file is missing on disk: {file_id}") from None

    @method("idempotent", batchable=False)
    def delete_file(self, file_id: str) -> bool:
        """Unregister a file; only a copied file is removed from disk."""
        with self._write() as conn:
            row = self._file_row(file_id)
            if row is None:
                return False
            conn.execute("DELETE FROM file_registry WHERE file_id = ?", (file_id,))
        # After the commit, so a failure leaves a stray file rather than a row without one.
        if row["source_type"] == "copied":
            self._disk_path(row).unlink(missing_ok=True)
        return True

    @method("idempotent")
    def register_external_file(self, category: str, collection: str, abs_path: str) -> str:
        _check_category(category)
        path = Path(abs_path)
        if not path.is_absolute():
            raise ValueError(f"path must be absolute: {abs_path!r}")

        def registered(conn) -> str | None:
            row = conn.execute(
                "SELECT file_id FROM file_registry WHERE collection = ? AND file_path = ?",
                (collection, str(path)),
            ).fetchone()
            return row["file_id"] if row else None

        if (file_id := registered(self._conn())) is not None:
            return file_id
        # Hash before the write transaction, so a large file does not hold up other writers.
        try:
            stat = path.stat()
            content_hash = sha256_file(path) if path.is_file() else None
        except (FileNotFoundError, NotADirectoryError):
            content_hash = None
        with self._write() as conn:
            if (file_id := registered(conn)) is not None:
                return file_id
            if content_hash is None:
                raise StorageNotFoundError(f"no such file: {abs_path}")
            file_id = f"f_{uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO file_registry(file_id, category, file_name, file_path, source_type,"
                " collection, content_hash, size_bytes, mtime)"
                " VALUES (?, ?, ?, ?, 'external', ?, ?, ?, ?)",
                (file_id, category, path.name, str(path), collection, content_hash,
                 stat.st_size, stat.st_mtime),
            )
        return file_id

    @method("read")
    def get_file_info(self, file_id: str) -> dict | None:
        return self._file_row(file_id)

    @method("read")
    def list_files(self, collection: str, *, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM file_registry WHERE collection = ?"
        params = [collection]
        if status is not None:
            sql += " AND index_status = ?"
            params.append(status)
        rows = self._conn().execute(sql + " ORDER BY file_path", params).fetchall()
        return [dict(row) for row in rows]

    @method("read")
    def detect_changes(self, collection: str, current_paths: list[str]) -> dict:
        """Compare the collection's registered files with the paths that exist now."""
        # normalised path -> the caller's spelling
        current = {str(Path(p)): p for p in current_paths}
        modified, deleted = [], []
        for row in self.list_files(collection):
            entry = {"file_id": row["file_id"], "path": row["file_path"]}
            if current.pop(row["file_path"], None) is None:
                deleted.append(entry)
                continue
            path = self._disk_path(row)
            try:
                stat = path.stat()
                if (stat.st_mtime, stat.st_size) == (row["mtime"], row["size_bytes"]):
                    continue
                if sha256_file(path) != row["content_hash"]:
                    modified.append(entry)
            except FileNotFoundError:
                deleted.append(entry)
        return {"added": list(current.values()), "modified": modified, "deleted": deleted}

    @method("idempotent")
    def update_file_status(
        self, file_id: str, index_status: str, content_hash: str | None = None
    ) -> None:
        if content_hash is None:
            with self._write() as conn:
                if self._file_row(file_id) is None:
                    raise StorageNotFoundError(f"file not found: {file_id}")
                self._set_file_columns(conn, file_id, {"index_status": index_status})
            return
        # The file is hashed outside the write transaction; the row is then updated only if
        # it still holds what was read (compare-and-set), else it is read and hashed again.
        for _ in range(_CAS_ATTEMPTS):
            row = self._file_row(file_id)
            if row is None:
                raise StorageNotFoundError(f"file not found: {file_id}")
            size = mtime = None
            try:
                path = self._disk_path(row)
                stat = os.stat(path)
                size = stat.st_size
                # If the file no longer matches the hash, keep no mtime so that
                # detect_changes hashes it again instead of trusting size and mtime.
                if sha256_file(path) == content_hash:
                    mtime = stat.st_mtime
            except FileNotFoundError:
                pass
            changes = {"index_status": index_status, "content_hash": content_hash,
                       "size_bytes": size, "mtime": mtime}
            with self._write() as conn:
                if self._set_file_columns(
                    conn, file_id, changes,
                    " AND content_hash IS ? AND mtime IS ?", (row["content_hash"], row["mtime"]),
                ):
                    return
                if self._file_row(file_id) is None:
                    raise StorageNotFoundError(f"file not found: {file_id}")
        raise StorageConflictError(f"file {file_id} kept changing while it was hashed")

    @staticmethod
    def _set_file_columns(conn, file_id: str, changes: dict, where: str = "",
                          params: tuple = ()) -> bool:
        assignments = ", ".join(f"{column} = ?" for column in changes)
        cursor = conn.execute(
            f"UPDATE file_registry SET {assignments},"
            " updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE file_id = ?" + where,
            (*changes.values(), file_id, *params),
        )
        return cursor.rowcount > 0
