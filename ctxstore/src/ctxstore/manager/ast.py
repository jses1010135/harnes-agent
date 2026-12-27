"""One compressed syntax tree per registered file; deleting the file drops it."""

import json
import zlib

from ctxstore.errors import StorageNotFoundError
from ctxstore.manager.messages import to_json
from ctxstore.registry import method
from ctxstore.timeutil import now_iso

# The format whose data is JSON text; any other format is returned as the str given.
_JSON_FORMAT = "json_zlib"


def _ast_text(ast_data: dict | str, ast_format: str) -> str:
    if isinstance(ast_data, dict) and ast_format == _JSON_FORMAT:
        return to_json(ast_data)
    if not isinstance(ast_data, str):
        raise ValueError(f"ast_data must be a str, or an object for {_JSON_FORMAT}")
    if ast_format == _JSON_FORMAT:
        try:
            json.loads(ast_data)  # or get_ast could not read it back
        except RecursionError:
            raise ValueError("ast_data is nested too deeply") from None
    return ast_data


class AstMixin:
    @method("idempotent")
    def save_ast(
        self,
        file_id: str,
        language: str,
        content_hash: str,
        ast_data: dict | str,
        *,
        ast_format: str = _JSON_FORMAT,
        has_errors: bool = False,
        node_count: int | None = None,
    ) -> None:
        blob = zlib.compress(_ast_text(ast_data, ast_format).encode("utf-8"))
        with self._write() as conn:
            if self._file_row(file_id) is None:
                raise StorageNotFoundError(f"file not found: {file_id}")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO file_asts(file_id, language, content_hash,"
                    " ast_format, ast_blob, has_errors, node_count, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (file_id, language, content_hash, ast_format, blob, bool(has_errors),
                     node_count, now_iso()),
                )
            except OverflowError as error:
                raise ValueError(f"number too large: {error}") from None

    @method("read")
    def get_ast(self, file_id: str, *, expected_hash: str | None = None) -> dict | None:
        """None if there is none, or it was built from other content than expected_hash."""
        row = self._conn().execute(
            "SELECT * FROM file_asts WHERE file_id = ?", (file_id,)
        ).fetchone()
        if row is None or (expected_hash is not None and row["content_hash"] != expected_hash):
            return None
        ast = dict(row)
        text = zlib.decompress(ast.pop("ast_blob")).decode("utf-8")
        ast["ast_data"] = json.loads(text) if ast["ast_format"] == _JSON_FORMAT else text
        ast["has_errors"] = bool(ast["has_errors"])
        return ast

    @method("idempotent")
    def delete_ast(self, file_id: str) -> bool:
        with self._write() as conn:
            return conn.execute("DELETE FROM file_asts WHERE file_id = ?", (file_id,)).rowcount > 0

    @method("read")
    def list_ast_errors(self, collection: str | None = None) -> list[dict]:
        rows = self._conn().execute(
            "SELECT a.file_id, f.file_path, a.language FROM file_asts a"
            " JOIN file_registry f USING (file_id)"
            " WHERE a.has_errors AND (?1 IS NULL OR f.collection = ?1)"
            " ORDER BY f.file_path",
            (collection,),
        ).fetchall()
        return [dict(row) for row in rows]
