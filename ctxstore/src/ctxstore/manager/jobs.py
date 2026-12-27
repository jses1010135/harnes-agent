"""The work queue: queued -> running -> done or failed."""

import json
import sqlite3

from ctxstore.errors import StorageNotFoundError
from ctxstore.registry import method
from ctxstore.timeutil import days_ago_iso, now_iso, seconds_from_now_iso

_STATUSES = ("queued", "running", "done", "failed")


def _job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT status, attempts, claimed_by FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if row is None:
        raise StorageNotFoundError(f"no job: {job_id}")
    return row


def _held_by(row: sqlite3.Row, worker_id: str) -> bool:
    return row["status"] == "running" and row["claimed_by"] == worker_id


class JobsMixin:
    @method("write")
    def enqueue_job(
        self,
        module: str,
        kind: str,
        payload: dict,
        *,
        priority: int = 100,
        dedupe_key: str | None = None,
    ) -> int | None:
        """Returns None if a queued or running job already has this dedupe_key."""
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        with self._write() as conn:
            rows = conn.execute(
                "INSERT INTO jobs(module, kind, payload, priority, dedupe_key)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(dedupe_key) WHERE status IN ('queued', 'running') DO NOTHING"
                " RETURNING id",
                (module, kind, text, priority, dedupe_key),
            ).fetchall()
        return rows[0]["id"] if rows else None

    @method("write", batchable=False)
    def claim_job(self, worker_id: str, *, kinds: list[str] | None = None) -> dict | None:
        """Take the next runnable job: lowest priority number first, then oldest."""
        with self._write() as conn:
            now = now_iso()
            where = "status = 'queued' AND (run_after IS NULL OR run_after <= ?)"
            params = [worker_id, now, now]
            if kinds is not None:
                where += " AND kind IN (SELECT value FROM json_each(?))"
                params.append(json.dumps(kinds))
            # fetchall, so that the statement is finished before COMMIT.
            rows = conn.execute(
                "UPDATE jobs SET status = 'running', claimed_by = ?, attempts = attempts + 1,"
                " updated_at = ?"
                f" WHERE id = (SELECT id FROM jobs WHERE {where} ORDER BY priority, id LIMIT 1)"
                " RETURNING *",
                params,
            ).fetchall()
        return {**dict(rows[0]), "payload": json.loads(rows[0]["payload"])} if rows else None

    @method("idempotent")
    def complete_job(self, job_id: int, *, worker_id: str | None = None) -> None:
        """With a worker_id, only that worker's running job is completed."""
        with self._write() as conn:
            row = _job(conn, job_id)
            if worker_id is not None and not _held_by(row, worker_id):
                return
            conn.execute(
                "UPDATE jobs SET status = 'done', error = NULL, updated_at = ? WHERE id = ?",
                (now_iso(), job_id),
            )

    @method("write")
    def fail_job(
        self, job_id: int, error: str, *, worker_id: str | None = None, max_attempts: int = 3
    ) -> None:
        """Queue a running job again after 2**attempts seconds, or fail it for good."""
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        with self._write() as conn:
            row = _job(conn, job_id)
            # A late report must not revive a finished job, nor requeue one twice.
            if row["status"] != "running" or (
                worker_id is not None and not _held_by(row, worker_id)
            ):
                return
            if row["attempts"] < max_attempts:
                status, run_after = "queued", seconds_from_now_iso(2 ** row["attempts"])
            else:
                status, run_after = "failed", None
            conn.execute(
                "UPDATE jobs SET status = ?, run_after = ?, claimed_by = NULL, error = ?,"
                " updated_at = ? WHERE id = ?",
                (status, run_after, error, now_iso(), job_id),
            )

    @method("idempotent")
    def requeue_stale_jobs(self, timeout_seconds: int = 600, *, max_attempts: int = 3) -> int:
        """Take back the running jobs not updated for that long; returns how many.

        Losing a job counts as an attempt: one that reaches max_attempts fails for good,
        so that a job which kills its worker does not loop forever.
        """
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must not be negative")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        with self._write() as conn:
            return conn.execute(
                "UPDATE jobs SET attempts = attempts + 1, claimed_by = NULL, updated_at = :now,"
                " status = CASE WHEN attempts + 1 >= :max THEN 'failed' ELSE 'queued' END,"
                " error = CASE WHEN attempts + 1 >= :max THEN 'stale: worker lost' ELSE error END"
                " WHERE status = 'running' AND updated_at < :cutoff",
                {"now": now_iso(), "max": max_attempts,
                 "cutoff": days_ago_iso(timeout_seconds / 86400)},
            ).rowcount

    @method("read")
    def job_stats(self, module: str | None = None) -> dict[str, int]:
        rows = self._conn().execute(
            "SELECT status, count(*) AS n FROM jobs WHERE ?1 IS NULL OR module = ?1"
            " GROUP BY status",
            (module,),
        ).fetchall()
        return {**dict.fromkeys(_STATUSES, 0), **{row["status"]: row["n"] for row in rows}}
