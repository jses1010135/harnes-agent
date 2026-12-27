"""Checkpoints of a thread and the writes pending on them; payloads are opaque bytes."""

import json
import sqlite3

from ctxstore.manager.messages import metadata_conditions, to_json
from ctxstore.registry import method

_KEY = ("thread_id", "checkpoint_ns", "checkpoint_id")
_COLUMNS = (*_KEY, "parent_checkpoint_id", "type", "checkpoint", "metadata")
_WRITE_REQUIRED = ("idx", "channel", "type", "value")
_WHERE_KEY = " AND ".join(f"{key} = ?" for key in _KEY)


def _check_str(name: str, value, *, optional: bool = False) -> None:
    if not (isinstance(value, str) or (optional and value is None)):
        raise ValueError(f"{name} must be a string")


def _check_bytes(name: str, value) -> None:
    if not isinstance(value, (bytes, bytearray)):
        raise ValueError(f"{name} must be bytes")


def _write_checkpoint(conn: sqlite3.Connection, cp: dict) -> None:
    """Insert or overwrite a checkpoint inside the caller's transaction.

    `cp` has the parameters of put_checkpoint as keys; thread_id, checkpoint_id and
    checkpoint are required.
    """
    if not isinstance(cp, dict):
        raise ValueError("checkpoint must be an object")
    missing = [key for key in ("thread_id", "checkpoint_id", "checkpoint") if key not in cp]
    unknown = [key for key in cp if key not in _COLUMNS]
    if missing or unknown:
        raise ValueError(f"invalid checkpoint: missing {missing}, unknown {unknown}")
    values = {"checkpoint_ns": "", **cp}
    for key in _KEY:
        _check_str(key, values[key])
    for key in ("parent_checkpoint_id", "type"):
        _check_str(key, values.get(key), optional=True)
    _check_bytes("checkpoint", values["checkpoint"])
    metadata = values.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("checkpoint metadata must be an object")
    values["metadata"] = to_json(metadata or {})
    updates = ", ".join(f"{key} = excluded.{key}" for key in _COLUMNS[len(_KEY):])
    conn.execute(
        f"INSERT INTO checkpoints({', '.join(_COLUMNS)})"
        f" VALUES ({', '.join('?' * len(_COLUMNS))})"
        f" ON CONFLICT({', '.join(_KEY)}) DO UPDATE SET {updates}",
        tuple(values.get(key) for key in _COLUMNS),
    )


def _write_row(write: dict) -> tuple:
    if not isinstance(write, dict) or set(write) != set(_WRITE_REQUIRED):
        raise ValueError(f"each write needs exactly {', '.join(_WRITE_REQUIRED)}")
    idx = write["idx"]
    if type(idx) is not int or not -(2**63) <= idx < 2**63:
        raise ValueError("write idx must be a 64-bit integer")
    _check_str("write channel", write["channel"])
    _check_str("write type", write["type"], optional=True)
    _check_bytes("write value", write["value"])
    return tuple(write[key] for key in _WRITE_REQUIRED)


def _write_writes(
    conn: sqlite3.Connection,
    thread_id: str,
    checkpoint_ns: str,
    checkpoint_id: str,
    task_id: str,
    writes: list[dict],
    task_path: str = "",
) -> None:
    """Store one task's pending writes inside the caller's transaction.

    A negative idx (a special channel) replaces an earlier write; otherwise the first one wins.
    """
    key = (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path)
    for name, value in zip((*_KEY, "task_id", "task_path"), key):
        _check_str(name, value)
    if not isinstance(writes, list):
        raise ValueError("writes must be a list")
    for row in [_write_row(write) for write in writes]:
        conflict = "REPLACE" if row[0] < 0 else "IGNORE"
        conn.execute(
            f"INSERT OR {conflict} INTO checkpoint_writes(thread_id, checkpoint_ns,"
            " checkpoint_id, task_id, task_path, idx, channel, type, value)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, *row),
        )


def _checkpoint(row: sqlite3.Row) -> dict:
    return {**dict(row), "metadata": json.loads(row["metadata"])}


def _pending_writes(
    conn: sqlite3.Connection, thread_id: str, checkpoint_ns: str, checkpoint_id: str
) -> list[dict]:
    rows = conn.execute(
        "SELECT task_id, task_path, idx, channel, type, value FROM checkpoint_writes"
        f" WHERE {_WHERE_KEY} ORDER BY task_id, idx",
        (thread_id, checkpoint_ns, checkpoint_id),
    ).fetchall()
    return [dict(row) for row in rows]


class CheckpointsMixin:
    @method("idempotent")
    def put_checkpoint(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        *,
        parent_checkpoint_id: str | None,
        type: str | None,
        checkpoint: bytes,
        metadata: dict,
    ) -> None:
        with self._write() as conn:
            _write_checkpoint(conn, {
                "thread_id": thread_id, "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id, "parent_checkpoint_id": parent_checkpoint_id,
                "type": type, "checkpoint": checkpoint, "metadata": metadata,
            })

    @method("idempotent")
    def put_checkpoint_writes(
        self,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: str,
        task_id: str,
        writes: list[dict],
        *,
        task_path: str = "",
    ) -> None:
        with self._write() as conn:
            _write_writes(
                conn, thread_id, checkpoint_ns, checkpoint_id, task_id, writes, task_path
            )

    @method("read")
    def get_checkpoint(
        self, thread_id: str, checkpoint_ns: str = "", checkpoint_id: str | None = None
    ) -> dict | None:
        """The given checkpoint, or the one with the greatest id, with its pending writes."""
        sql = "SELECT * FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ?"
        params = [thread_id, checkpoint_ns]
        if checkpoint_id is not None:
            sql += " AND checkpoint_id = ?"
            params.append(checkpoint_id)
        # One snapshot, so a concurrent delete cannot separate the row from its writes.
        with self._read() as conn:
            row = conn.execute(sql + " ORDER BY checkpoint_id DESC LIMIT 1", params).fetchone()
            if row is None:
                return None
            writes = _pending_writes(conn, thread_id, checkpoint_ns, row["checkpoint_id"])
        return {**_checkpoint(row), "pending_writes": writes}

    @method("read")
    def list_checkpoints(
        self,
        thread_id: str | None = None,
        *,
        checkpoint_ns: str | None = None,
        before: str | None = None,
        filter: dict | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Greatest checkpoint_id first; every filter entry must match the metadata."""
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        sql = "SELECT * FROM checkpoints WHERE 1"
        params: list = []
        for condition, value in (
            ("thread_id = ?", thread_id),
            ("checkpoint_ns = ?", checkpoint_ns),
            ("checkpoint_id < ?", before),
        ):
            if value is not None:
                sql += f" AND {condition}"
                params.append(value)
        if filter is not None:
            conditions, values = metadata_conditions(filter)
            sql += conditions
            params += values
        sql += " ORDER BY checkpoint_id DESC, thread_id, checkpoint_ns LIMIT ?"
        params.append(-1 if limit is None else limit)
        try:
            rows = self._conn().execute(sql, params).fetchall()
        except OverflowError as error:
            raise ValueError(f"number too large: {error}") from None
        return [_checkpoint(row) for row in rows]

    @method("idempotent")
    def delete_checkpoint_thread(self, thread_id: str) -> int:
        """Returns the number of checkpoints deleted."""
        with self._write() as conn:
            conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = ?", (thread_id,))
            return conn.execute(
                "DELETE FROM checkpoints WHERE thread_id = ?", (thread_id,)
            ).rowcount
