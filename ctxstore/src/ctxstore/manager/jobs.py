"""The work queue: queued -> running -> done or failed."""

import json

from ctxstore.errors import StorageNotFoundError
from ctxstore.registry import method
from ctxstore.timeutil import days_ago_iso, now_iso, seconds_from_now_iso

_STATUSES = ("queued", "running", "done", "failed")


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
    def complete_job(self, job_id: int) -> None:
        with self._write() as conn:
            updated = conn.execute(
                "UPDATE jobs SET status = 'done', error = NULL, updated_at = ? WHERE id = ?",
                (now_iso(), job_id),
            ).rowcount
            if not updated:
                raise StorageNotFoundError(f"no job: {job_id}")

    @method("write")
    def fail_job(self, job_id: int, error: str, *, max_attempts: int = 3) -> None:
        """Queue a running job again after 2**attempts seconds, or fail it for good."""
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        with self._write() as conn:
            row = conn.execute(
                "SELECT status, attempts FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise StorageNotFoundError(f"no job: {job_id}")
            # A late report must not revive a finished job, nor requeue one twice.
            if row["status"] != "running":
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
    def requeue_stale_jobs(self, timeout_seconds: int = 600) -> int:
        """Queue again the running jobs not updated for that long; returns how many."""
        if timeout_seconds < 0:
            raise ValueError("timeout_seconds must not be negative")
        with self._write() as conn:
            return conn.execute(
                "UPDATE jobs SET status = 'queued', claimed_by = NULL, updated_at = ?"
                " WHERE status = 'running' AND updated_at < ?",
                (now_iso(), days_ago_iso(timeout_seconds / 86400)),
            ).rowcount

    @method("read")
    def job_stats(self, module: str | None = None) -> dict[str, int]:
        rows = self._conn().execute(
            "SELECT status, count(*) AS n FROM jobs WHERE ?1 IS NULL OR module = ?1"
            " GROUP BY status",
            (module,),
        ).fetchall()
        return {**dict.fromkeys(_STATUSES, 0), **{row["status"]: row["n"] for row in rows}}
