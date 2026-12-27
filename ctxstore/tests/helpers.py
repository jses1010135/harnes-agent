"""Test helpers that reach around the client."""

import sqlite3
import threading
from contextlib import closing

import pytest

from ctxstore.timeutil import days_ago_iso


def backdate(store, table, column, *, seconds=0, days=0, where):
    """Set the column to that long ago."""
    with closing(sqlite3.connect(store.root / "db/agent_system.db")) as conn, conn:
        conn.execute(
            f"UPDATE {table} SET {column} = ? WHERE {where}",
            (days_ago_iso(days + seconds / 86400),),
        )


def drain(client, worker_id) -> list[int]:
    """Claim and complete jobs until none is left; returns the claimed ids."""
    claimed = []
    while (job := client.claim_job(worker_id)) is not None:
        client.complete_job(job["id"])
        claimed.append(job["id"])
    return claimed


def run_two_threads(fn) -> list:
    """Run fn("w1") and fn("w2") in two threads and concatenate their results."""
    results, errors = {}, []

    def run(worker_id):
        try:
            results[worker_id] = fn(worker_id)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=run, args=(name,)) for name in ("w1", "w2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]
    return results["w1"] + results["w2"]


# For tests that reach into StorageManager itself, which other clients do not expose.
manager_only = pytest.mark.parametrize("store", ["manager"], indirect=True)
