import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from ctxstore.errors import StorageNotFoundError
from helpers import backdate, drain, run_two_threads, manager_only


def test_dedupe(store):
    jid = store.enqueue_job("code", "index_file", {}, dedupe_key="k")
    assert jid is not None
    assert store.enqueue_job("code", "index_file", {}, dedupe_key="k") is None
    store.claim_job("w")
    assert store.enqueue_job("code", "index_file", {}, dedupe_key="k") is None
    store.complete_job(jid)
    assert store.enqueue_job("code", "index_file", {}, dedupe_key="k") is not None


def test_claim_order_kinds_and_shape(store):
    a = store.enqueue_job("docs", "a", {"名": "值"})
    b = store.enqueue_job("code", "b", {}, priority=0)
    c = store.enqueue_job("code", "c", {})
    assert store.claim_job("w", kinds=[]) is None
    job = store.claim_job("w", kinds=["a", "c"])
    assert (job["id"], job["payload"], job["status"], job["claimed_by"], job["attempts"]) == (
        a, {"名": "值"}, "running", "w", 1)
    assert [store.claim_job("w")["id"] for _ in range(2)] == [b, c]
    assert store.claim_job("w") is None


def test_two_workers_claim_each_job_once(store_factory):
    s = store_factory()
    for i in range(1000):
        s.enqueue_job("code", "index_file", {"i": i})
    # Without lockstep, one worker can drain the queue before the other gets a turn.
    lockstep = threading.Barrier(2, timeout=30)
    counts = {}

    def work(worker_id):
        client = store_factory()
        claim = client.claim_job

        def claim_together(*args, **kwargs):
            lockstep.wait()
            return claim(*args, **kwargs)

        # Wrapped, not patched: both workers may share one client.
        worker = SimpleNamespace(claim_job=claim_together, complete_job=client.complete_job)
        claimed = drain(worker, worker_id)
        counts[worker_id] = len(claimed)
        return claimed

    got = run_two_threads(work)
    assert sorted(got) == list(range(1, 1001))
    assert counts == {"w1": 500, "w2": 500}


def test_requeue_stale(store):
    jid = store.enqueue_job("code", "k", {})
    store.claim_job("w1")
    assert store.requeue_stale_jobs(600) == 0
    backdate(store, "jobs", "updated_at", seconds=601, where=f"id={jid}")
    assert store.requeue_stale_jobs(600) == 1
    assert store.requeue_stale_jobs(600) == 0
    assert store.job_stats()["queued"] == 1
    job = store.claim_job("w2")
    assert (job["id"], job["claimed_by"], job["attempts"]) == (jid, "w2", 2)


@manager_only
def test_fail_waits_before_retry(store):
    jid = store.enqueue_job("code", "k", {})
    store.claim_job("w")
    store.fail_job(jid, "boom")
    assert store.job_stats()["queued"] == 1
    assert store.claim_job("w") is None
    row = store._conn().execute(
        "select error, claimed_by, run_after, updated_at from jobs").fetchone()
    assert (row["error"], row["claimed_by"]) == ("boom", None)
    seconds = (datetime.fromisoformat(row["run_after"])
               - datetime.fromisoformat(row["updated_at"])).total_seconds()
    assert seconds == pytest.approx(2, abs=0.1)


def test_fail_backoff_then_failed(store):
    jid = store.enqueue_job("code", "k", {})
    for _ in range(3):
        backdate(store, "jobs", "run_after", seconds=100, where=f"id={jid}")   # skip the backoff
        assert store.claim_job("w")["id"] == jid
        store.fail_job(jid, "boom")
    assert store.job_stats()["failed"] == 1


def test_fail_ignores_a_job_that_is_not_running(store):
    jid = store.enqueue_job("code", "k", {}, dedupe_key="k")
    store.claim_job("w")
    store.complete_job(jid)
    store.complete_job(jid)
    store.enqueue_job("code", "k", {}, dedupe_key="k")
    store.fail_job(jid, "late")
    assert store.job_stats() == {"queued": 1, "running": 0, "done": 1, "failed": 0}


def test_unknown_job_and_bad_arguments(store):
    with pytest.raises(StorageNotFoundError):
        store.complete_job(99)
    with pytest.raises(StorageNotFoundError):
        store.fail_job(99, "boom")
    with pytest.raises(ValueError):
        store.fail_job(99, "boom", max_attempts=0)
    with pytest.raises(ValueError):
        store.requeue_stale_jobs(-1)
    with pytest.raises(ValueError):
        store.enqueue_job("code", "k", [1])
    with pytest.raises(ValueError):
        store.enqueue_job("code", "k", {"x": float("nan")})


def test_job_stats_by_module(store):
    store.enqueue_job("code", "k", {})
    store.enqueue_job("docs", "k", {})
    assert store.job_stats()["queued"] == 2
    assert store.job_stats("docs") == {"queued": 1, "running": 0, "done": 0, "failed": 0}
    assert store.job_stats("none") == {"queued": 0, "running": 0, "done": 0, "failed": 0}


@manager_only
def test_method_kinds(store):
    specs = {name: getattr(store, name).__storage_method__ for name in (
        "add_edges", "replace_edges_from", "get_neighbors", "enqueue_job", "claim_job",
        "complete_job", "fail_job", "requeue_stale_jobs", "job_stats")}
    assert {name: spec.kind for name, spec in specs.items()} == {
        "add_edges": "idempotent", "replace_edges_from": "idempotent", "get_neighbors": "read",
        "enqueue_job": "write", "claim_job": "write", "complete_job": "idempotent",
        "fail_job": "write", "requeue_stale_jobs": "idempotent", "job_stats": "read"}
    assert [name for name, spec in specs.items() if not spec.batchable] == ["claim_job"]


def _claim_and_lose(store, worker_id, jid, max_attempts):
    assert store.claim_job(worker_id)["id"] == jid
    backdate(store, "jobs", "updated_at", seconds=601, where=f"id={jid}")
    return store.requeue_stale_jobs(600, max_attempts=max_attempts)


@manager_only
def test_stale_job_fails_once_its_claims_reach_the_limit(store):
    jid = store.enqueue_job("code", "k", {}, dedupe_key="k")
    assert _claim_and_lose(store, "w1", jid, 2) == 1
    row = store._conn().execute("select status, attempts, error, claimed_by from jobs").fetchone()
    assert tuple(row) == ("queued", 1, None, None)
    assert _claim_and_lose(store, "w2", jid, 2) == 1
    row = store._conn().execute(
        "select status, attempts, error, claimed_by, run_after from jobs").fetchone()
    assert tuple(row) == ("failed", 2, "stale: worker lost", None, None)
    assert store.claim_job("w3") is None
    assert store.enqueue_job("code", "k", {}, dedupe_key="k") is not None


@pytest.mark.parametrize("finish", [
    lambda store, jid: store.complete_job(jid, worker_id="w1"),
    lambda store, jid: store.fail_job(jid, "late", worker_id="w1"),
])
def test_late_worker_cannot_touch_a_reclaimed_job(store, finish):
    jid = store.enqueue_job("code", "k", {})
    _claim_and_lose(store, "w1", jid, 5)
    store.claim_job("w2")
    finish(store, jid)
    assert store.job_stats()["running"] == 1
    store.complete_job(jid, worker_id="w2")
    assert store.job_stats()["done"] == 1


@manager_only
def test_worker_id_ignores_a_job_that_is_not_running(store):
    jid = store.enqueue_job("code", "k", {})
    store.complete_job(jid, worker_id="w1")
    store.fail_job(jid, "boom", worker_id="w1")
    assert store.job_stats()["queued"] == 1
    store.claim_job("w1")
    store.fail_job(jid, "boom", worker_id="w1")
    assert store._conn().execute("select error from jobs").fetchone()["error"] == "boom"
    with pytest.raises(StorageNotFoundError):
        store.complete_job(99, worker_id="w1")


@manager_only
def test_claim_index_exists(store):
    row = store._conn().execute(
        "select sql from sqlite_master where type='index' and name='idx_jobs_claim'").fetchone()
    assert "jobs(status, priority, id)" in row["sql"]


def test_requeue_rejects_bad_max_attempts(store):
    with pytest.raises(ValueError):
        store.requeue_stale_jobs(600, max_attempts=0)
