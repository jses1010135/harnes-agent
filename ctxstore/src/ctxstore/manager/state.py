"""Sessions, their runs, run events, and the idempotent commit of a run's state."""

import json
import sqlite3
import uuid

from ctxstore.errors import StorageConflictError, StorageNotFoundError
from ctxstore.manager.checkpoints import _write_checkpoint, _write_writes
from ctxstore.manager.messages import to_json
from ctxstore.registry import method
from ctxstore.timeutil import now_iso

RUN_COLUMNS = ("session_id", "parent_run_id", "status", "pause_reason", "loop",
               "pending_approvals")
_REQUIRED_RUN = ("session_id", "status")
# Set by the store itself; as data keys they would be shadowed on reading.
_RESERVED_RUN = ("run_id", "created_at", "updated_at")
_EVENT_KEYS = {"type", "ts", "data"}
# What groups flat writes into _write_writes calls; task_path is optional.
_WRITE_GROUP = ("thread_id", "checkpoint_ns", "checkpoint_id", "task_id")


def _split_run(fields: dict) -> tuple[dict, dict]:
    """A run's fields as (column values, data), after checking the column values."""
    if not isinstance(fields, dict):
        raise ValueError("run must be an object")
    reserved = [key for key in _RESERVED_RUN if key in fields]
    if reserved:
        raise ValueError(f"run fields cannot be set: {', '.join(reserved)}")
    columns, data = {}, {}
    for key, value in fields.items():
        if key not in RUN_COLUMNS:
            data[key] = value
            continue
        if key == "pending_approvals":
            if type(value) is not int or not 0 <= value < 2**63:
                raise ValueError("pending_approvals must be a non-negative integer")
        elif not (isinstance(value, str) or (value is None and key not in _REQUIRED_RUN)):
            raise ValueError(f"run {key} must be a string")
        columns[key] = value
    return columns, data


def _event_rows(events: list[dict]) -> list[tuple[str, str, str]]:
    if not isinstance(events, list):
        raise ValueError("events must be a list")
    rows = []
    for event in events:
        if not isinstance(event, dict) or set(event) != _EVENT_KEYS:
            raise ValueError("each event needs exactly type, ts, data")
        if not isinstance(event["type"], str) or not isinstance(event["ts"], str):
            raise ValueError("event type and ts must be strings")
        rows.append((event["type"], event["ts"], to_json(event["data"])))
    return rows


def _group_writes(writes: list[dict]) -> dict[tuple, list[dict]]:
    """Flat writes by (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path)."""
    if not isinstance(writes, list):
        raise ValueError("writes must be a list")
    groups: dict[tuple, list[dict]] = {}
    for write in writes:
        if not isinstance(write, dict) or not all(key in write for key in _WRITE_GROUP):
            raise ValueError(f"each write needs {', '.join(_WRITE_GROUP)}")
        rest = dict(write)
        key = (*(rest.pop(name) for name in _WRITE_GROUP), rest.pop("task_path", ""))
        if not all(isinstance(part, str) for part in key):
            raise ValueError(f"{', '.join(_WRITE_GROUP)} and task_path must be strings")
        groups.setdefault(key, []).append(rest)  # _write_writes checks what is left
    return groups


def _touch_session(conn: sqlite3.Connection, session_id: str, now: str) -> None:
    """Move the session to the front of list_sessions; it must exist."""
    updated = conn.execute(
        "UPDATE conversations SET updated_at = ? WHERE session_id = ?", (now, session_id)
    ).rowcount
    if not updated:
        raise StorageNotFoundError(f"no session: {session_id}")


def _title(meta: dict) -> str | None:
    if not isinstance(meta, dict):
        raise ValueError("session meta must be an object")
    title = meta.get("title")
    if not (title is None or isinstance(title, str)):
        raise ValueError("session title must be a string")
    return title


def _session(row: sqlite3.Row) -> dict:
    return {
        "session_id": row["session_id"], "meta": json.loads(row["meta"]),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def _run(row: sqlite3.Row) -> dict:
    run = dict(row)
    return {**json.loads(run.pop("data")), **run}


class StateMixin:
    @method("write")
    def create_session(self, meta: dict) -> str:
        session_id = str(uuid.uuid4())
        title = _title(meta)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO conversations(session_id, title, meta) VALUES (?, ?, ?)",
                (session_id, title, to_json(meta)),
            )
        return session_id

    @method("read")
    def get_session(self, session_id: str) -> dict | None:
        row = self._conn().execute(
            "SELECT * FROM conversations WHERE session_id = ?", (session_id,)
        ).fetchone()
        return None if row is None else _session(row)

    @method("idempotent")
    def update_session(self, session_id: str, meta: dict) -> None:
        """Replace the session's meta."""
        title = _title(meta)
        with self._write() as conn:
            updated = conn.execute(
                "UPDATE conversations SET meta = ?, title = ?, updated_at = ?"
                " WHERE session_id = ?",
                (to_json(meta), title, now_iso(), session_id),
            ).rowcount
            if not updated:
                raise StorageNotFoundError(f"no session: {session_id}")

    @method("read")
    def list_sessions(self) -> list[dict]:
        """Most recently updated first, with the latest main run and all pending approvals."""
        rows = self._conn().execute(
            "SELECT s.*, r.run_id, r.status, r.pause_reason, r.loop,"
            " (SELECT coalesce(sum(pending_approvals), 0) FROM runs"
            "   WHERE session_id = s.session_id) AS pending_approvals"
            " FROM conversations s LEFT JOIN runs r ON r.run_id ="
            " (SELECT run_id FROM runs"
            "   WHERE session_id = s.session_id AND parent_run_id IS NULL"
            "   ORDER BY created_at DESC, rowid DESC LIMIT 1)"
            " ORDER BY s.updated_at DESC, s.rowid DESC"
        ).fetchall()
        return [
            {
                **_session(row),
                "title": row["title"],
                "latest_run": None if row["run_id"] is None else {
                    key: row[key] for key in ("run_id", "status", "pause_reason", "loop")
                },
                "pending_approvals": row["pending_approvals"],
            }
            for row in rows
        ]

    @method("write")
    def create_run(self, run: dict) -> str:
        columns, data = _split_run(run)
        missing = [key for key in _REQUIRED_RUN if key not in columns]
        if missing:
            raise ValueError(f"run is missing {', '.join(missing)}")
        run_id = str(uuid.uuid4())
        values = {"run_id": run_id, **columns, "data": to_json(data)}
        with self._write() as conn:
            _touch_session(conn, columns["session_id"], now_iso())
            conn.execute(
                f"INSERT INTO runs({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                tuple(values.values()),
            )
        return run_id

    @method("read")
    def get_run(self, run_id: str) -> dict | None:
        row = self._conn().execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else _run(row)

    @method("read")
    def list_runs(
        self, *, session_id: str | None = None, status: str | list[str] | None = None
    ) -> list[dict]:
        """Oldest first."""
        sql, params = "SELECT * FROM runs WHERE 1", []
        if session_id is not None:
            sql += " AND session_id = ?"
            params.append(session_id)
        if status is not None:
            statuses = [status] if isinstance(status, str) else status
            if not isinstance(statuses, list) or not all(isinstance(s, str) for s in statuses):
                raise ValueError("status must be a string or a list of strings")
            sql += f" AND status IN ({', '.join('?' * len(statuses))})"
            params += statuses
        rows = self._conn().execute(sql + " ORDER BY created_at, rowid", params).fetchall()
        return [_run(row) for row in rows]

    @method("idempotent")
    def commit_run_state(
        self,
        commit_id: str,
        run_id: str,
        *,
        run_fields: dict | None = None,
        events: list[dict] | None = None,
        checkpoint: dict | None = None,
        writes: list[dict] | None = None,
    ) -> list[int]:
        """Apply all of it in one transaction and return the events' seqs.

        A commit_id seen before changes nothing and returns the seqs it got then; one seen
        with another run is a conflict. A run cannot move to another session.
        """
        with self._write() as conn:
            done = conn.execute(
                "SELECT run_id, seqs FROM state_commits WHERE commit_id = ?", (commit_id,)
            ).fetchone()
            if done is not None:
                if done["run_id"] != run_id:
                    raise StorageConflictError(f"commit_id already used by another run: {commit_id}")
                return json.loads(done["seqs"])
            run = conn.execute(
                "SELECT session_id, data FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if run is None:
                raise StorageNotFoundError(f"no run: {run_id}")

            columns, extra = _split_run({} if run_fields is None else run_fields)
            if "session_id" in columns:
                raise ValueError("a run's session_id cannot be changed")
            now = now_iso()
            values = {
                **columns,
                "data": to_json({**json.loads(run["data"]), **extra}),
                "updated_at": now,
            }
            conn.execute(
                f"UPDATE runs SET {', '.join(f'{key} = ?' for key in values)} WHERE run_id = ?",
                (*values.values(), run_id),
            )
            _touch_session(conn, run["session_id"], now)

            last = conn.execute(
                "SELECT coalesce(max(seq), 0) FROM run_events WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            seqs = []
            for seq, row in enumerate(_event_rows([] if events is None else events), last + 1):
                conn.execute(
                    "INSERT INTO run_events(run_id, seq, type, ts, data) VALUES (?, ?, ?, ?, ?)",
                    (run_id, seq, *row),
                )
                seqs.append(seq)

            if checkpoint is not None:
                _write_checkpoint(conn, checkpoint)
            for (*key, task_path), group in _group_writes([] if writes is None else writes).items():
                _write_writes(conn, *key, group, task_path)

            conn.execute(
                "INSERT INTO state_commits(commit_id, run_id, seqs) VALUES (?, ?, ?)",
                (commit_id, run_id, to_json(seqs)),
            )
        return seqs

    @method("read")
    def read_run_events(self, run_id: str, after_seq: int = 0, limit: int = 500) -> list[dict]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        try:
            rows = self._conn().execute(
                "SELECT seq, type, ts, data FROM run_events WHERE run_id = ? AND seq > ?"
                " ORDER BY seq LIMIT ?",
                (run_id, after_seq, limit),
            ).fetchall()
        except OverflowError as error:
            raise ValueError(f"number too large: {error}") from None
        return [{**dict(row), "data": json.loads(row["data"])} for row in rows]
