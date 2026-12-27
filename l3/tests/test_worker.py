"""The worker's loop and its entry point."""

import asyncio
import json
import logging
import os
import signal
import sqlite3
import time

import pytest

from agentknow import worker
from agentknow.config import DatabaseConfig
from agentknow.modules.db.adapters import make_adapters
from agentknow.worker import HANDLERS, run_worker
from ctxstore_client import (
    StorageInternalError,
    StorageTimeoutError,
    StorageUnavailableError,
    StorageVersionError,
)
from procs import TIMEOUT, read_until, write_config


async def wait_for(read, done, timeout=TIMEOUT):
    """read() until done(its result); L4 being away counts as not yet."""
    async with asyncio.timeout(timeout):
        while True:
            try:
                value = read()
                if asyncio.iscoroutine(value):
                    value = await value
                if done(value):
                    return value
            except StorageUnavailableError:
                pass
            await asyncio.sleep(0.02)


@pytest.fixture
async def start(ctx):
    """start(**options) runs a worker on ctx; all are stopped, and must end, afterwards."""
    running = []

    def start(**options):
        stop = asyncio.Event()
        options = {"idle_sleep": 0.02, "retry_sleep": 0.05, **options}
        task = asyncio.create_task(run_worker(lambda: ctx, worker_id="w", stop=stop, **options))
        running.append((stop, task))
        return stop, task

    yield start
    for stop, task in running:
        stop.set()
        async with asyncio.timeout(TIMEOUT):
            await task


def handler(monkeypatch, work, kind="index_doc"):
    """Make work(ctx, payload) the handler of kind."""
    monkeypatch.setitem(HANDLERS, kind, work)


async def enqueue(ctx, kind="index_doc", payload=None):
    await ctx.storage.enqueue_job("docs", kind, payload or {"file_id": "f"})


async def stats(ctx):
    return await ctx.storage.job_stats("docs")


def spy(monkeypatch, storage, name):
    """The (args, kwargs) of every call of storage.name, which still happens."""
    calls = []
    real = getattr(storage, name)

    async def recorded(*args, **kwargs):
        calls.append((args, kwargs))
        return await real(*args, **kwargs)

    monkeypatch.setattr(storage, name, recorded)
    return calls


async def test_job_is_completed_with_the_worker_id(ctx, start, monkeypatch):
    seen = []

    async def work(job_ctx, payload):
        seen.append(payload)

    handler(monkeypatch, work)
    completed = spy(monkeypatch, ctx.storage, "complete_job")
    await enqueue(ctx)
    start()
    await wait_for(lambda: stats(ctx), lambda s: s["done"] == 1)
    assert seen == [{"file_id": "f"}]
    assert completed[0][1] == {"worker_id": "w"}


async def test_failed_job_is_retried_then_failed(ctx, start, monkeypatch):
    calls = []

    async def work(job_ctx, payload):
        calls.append(time.monotonic())
        raise RuntimeError("x")

    handler(monkeypatch, work)
    failed = spy(monkeypatch, ctx.storage, "fail_job")
    await enqueue(ctx)
    start()
    # L4's own backoff: 2 s, then 4 s.
    await wait_for(lambda: stats(ctx), lambda s: s["failed"] == 1)
    assert len(calls) == 3 and calls[2] - calls[0] >= 4
    assert failed[0][0][1] == "RuntimeError: x" and failed[0][1] == {"worker_id": "w"}


async def test_error_text_that_cannot_be_sent_is_still_reported(ctx, start, monkeypatch):
    async def work(job_ctx, payload):
        raise ValueError("bad name \udcff " + "a" * 100_000)

    handler(monkeypatch, work)
    failed = spy(monkeypatch, ctx.storage, "fail_job")
    await enqueue(ctx)
    start()
    await wait_for(lambda: failed, bool)
    text = failed[0][0][1]
    assert text.startswith("ValueError: bad name \\udcff aaa") and len(text) <= 2000
    await wait_for(lambda: stats(ctx), lambda s: s["running"] == 0 and s["queued"] == 1)


async def test_slow_handler_is_cancelled_and_failed(ctx, start, monkeypatch):
    cancelled = []

    async def work(job_ctx, payload):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    handler(monkeypatch, work)
    failed = spy(monkeypatch, ctx.storage, "fail_job")
    await enqueue(ctx)
    start(job_timeout=0.1)
    await wait_for(lambda: failed, bool)
    assert cancelled and failed[0][0][1] == "TimeoutError: the job did not finish within 0.1 s"


def test_job_timeout_is_below_the_lease():
    assert 300 < worker.JOB_TIMEOUT < 600  # introspection alone may take 300 s


async def test_stop_lets_the_current_job_finish(ctx, start, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def work(job_ctx, payload):
        started.set()
        await release.wait()

    handler(monkeypatch, work)
    await enqueue(ctx, payload={"file_id": "a"})
    await enqueue(ctx, payload={"file_id": "b"})
    stop, task = start()
    async with asyncio.timeout(TIMEOUT):
        await started.wait()
        stop.set()
        await asyncio.sleep(0.05)
        assert not task.done()
        release.set()
        await task
    s = await stats(ctx)
    assert s["done"] == 1 and s["queued"] == 1  # the second was not taken


async def test_stop_wakes_a_sleeping_worker(start):
    stop, task = start(idle_sleep=60)
    await asyncio.sleep(0.1)
    stop.set()
    async with asyncio.timeout(2):
        await task


@pytest.mark.parametrize("error", [
    StorageUnavailableError("x"), StorageTimeoutError("x"),
    StorageInternalError("x"), RuntimeError("S3CRET"),
])
async def test_claim_failure_does_not_stop_the_worker(ctx, start, monkeypatch, caplog, error):
    real, failures = ctx.storage.claim_job, []

    async def claim(*args, **kwargs):
        if len(failures) < 2:
            failures.append(time.monotonic())
            raise error
        return await real(*args, **kwargs)

    async def work(job_ctx, payload):
        pass

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, "claim_job", claim)
    await enqueue(ctx)
    with caplog.at_level(logging.INFO, "agentknow"):
        start(retry_sleep=0.2)
        await wait_for(lambda: stats(ctx), lambda s: s["done"] == 1)
    assert failures[1] - failures[0] >= 0.19
    assert type(error).__name__ in caplog.text and "S3CRET" not in caplog.text


@pytest.mark.parametrize("name, fails", [("complete_job", False), ("fail_job", True)])
@pytest.mark.parametrize("error", [StorageUnavailableError("x"), StorageTimeoutError("x")])
async def test_report_is_sent_again(ctx, start, monkeypatch, name, fails, error):
    real, attempts = getattr(ctx.storage, name), []

    async def report(*args, **kwargs):
        attempts.append(args)
        if len(attempts) < 3:
            raise error
        return await real(*args, **kwargs)

    async def work(job_ctx, payload):
        if fails:
            raise RuntimeError("x")

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, name, report)
    await enqueue(ctx)
    start()
    await wait_for(lambda: stats(ctx), lambda s: not s["running"] and len(attempts) == 3)
    s = await stats(ctx)
    assert s["queued" if fails else "done"] == 1


async def test_stop_gives_up_a_report_that_cannot_be_sent(ctx, start, monkeypatch):
    attempts = []

    async def report(*args, **kwargs):
        attempts.append(args)
        raise StorageUnavailableError("x")

    async def work(job_ctx, payload):
        pass

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, "complete_job", report)
    await enqueue(ctx)
    stop, task = start(retry_sleep=60)
    await wait_for(lambda: attempts, bool)
    stop.set()
    async with asyncio.timeout(2):
        await task
    assert len(attempts) == 2


async def test_refused_report_is_dropped(ctx, start, monkeypatch):
    async def work(job_ctx, payload):
        pass

    async def report(*args, **kwargs):
        raise StorageInternalError("x")

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, "complete_job", report)
    await enqueue(ctx, payload={"file_id": "a"})
    await enqueue(ctx, payload={"file_id": "b"})
    start()
    await wait_for(lambda: stats(ctx), lambda s: s["queued"] == 0 and s["running"] == 2)


@pytest.mark.parametrize("name", ["claim_job", "complete_job"])
async def test_version_mismatch_after_a_failure_ends_the_worker(ctx, start, monkeypatch, name):
    async def fails(*args, **kwargs):
        raise StorageUnavailableError("x")

    async def health():
        raise StorageVersionError("x")

    async def work(job_ctx, payload):
        pass

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, name, fails)
    monkeypatch.setattr(ctx.storage, "health", health)
    await enqueue(ctx)
    stop = asyncio.Event()
    with pytest.raises(StorageVersionError):
        async with asyncio.timeout(TIMEOUT):
            await run_worker(lambda: ctx, worker_id="w", stop=stop, retry_sleep=0.05)


@pytest.mark.parametrize("name", ["claim_job", "complete_job"])
async def test_version_mismatch_from_a_call_ends_the_worker(ctx, monkeypatch, name):
    async def refuses(*args, **kwargs):
        raise StorageVersionError("x")

    async def work(job_ctx, payload):
        pass

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, name, refuses)
    await enqueue(ctx)
    with pytest.raises(StorageVersionError):
        async with asyncio.timeout(TIMEOUT):
            await run_worker(lambda: ctx, worker_id="w", stop=asyncio.Event())


async def test_stop_during_the_health_check_claims_no_new_job(ctx, monkeypatch):
    stop, claims = asyncio.Event(), []

    async def claim(*args, **kwargs):
        claims.append(args)
        raise StorageUnavailableError("x")

    async def health():
        stop.set()  # the signal arrives while L4 is slow to answer

    monkeypatch.setattr(ctx.storage, "claim_job", claim)
    monkeypatch.setattr(ctx.storage, "health", health)
    async with asyncio.timeout(TIMEOUT):
        await run_worker(lambda: ctx, worker_id="w", stop=stop, retry_sleep=0.05)
    assert len(claims) == 1


async def test_version_is_checked_after_a_failed_job(ctx, monkeypatch):
    async def work(job_ctx, payload):
        raise RuntimeError("x")

    async def health():
        raise StorageVersionError("x")

    handler(monkeypatch, work)
    monkeypatch.setattr(ctx.storage, "health", health)
    await enqueue(ctx, payload={"file_id": "a"})
    await enqueue(ctx, payload={"file_id": "b"})
    with pytest.raises(StorageVersionError):
        async with asyncio.timeout(TIMEOUT):
            await run_worker(lambda: ctx, worker_id="w", stop=asyncio.Event())
    s = await stats(ctx)
    assert s["running"] == 0 and s["queued"] == 2  # reported, and the next one not taken


async def test_handler_that_raises_cancelled_error_is_a_failure(ctx, start, monkeypatch):
    async def work(job_ctx, payload):
        cancelled = asyncio.get_running_loop().create_future()
        cancelled.cancel()
        await cancelled

    handler(monkeypatch, work)
    failed = spy(monkeypatch, ctx.storage, "fail_job")
    await enqueue(ctx)
    stop, task = start()
    await wait_for(lambda: failed, bool)
    assert failed[0][0][1].startswith("CancelledError") and not task.done()


async def test_cancelling_the_worker_does_not_fail_the_job(ctx, monkeypatch):
    started = asyncio.Event()

    async def work(job_ctx, payload):
        started.set()
        await asyncio.sleep(60)

    handler(monkeypatch, work)
    failed = spy(monkeypatch, ctx.storage, "fail_job")
    await enqueue(ctx)
    task = asyncio.create_task(run_worker(lambda: ctx, worker_id="w", stop=asyncio.Event()))
    async with asyncio.timeout(TIMEOUT):
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not failed


async def test_database_password_is_not_reported(ctx, cfg, start, monkeypatch, caplog):
    monkeypatch.setenv("L3_W_PG", "postgresql://reader:S3CRET-pw@127.0.0.1:1/erp")
    cfg.databases = [DatabaseConfig(name="erp", type="postgres", dsn_env="L3_W_PG")]
    ctx.db.update(make_adapters(cfg))
    failed = spy(monkeypatch, ctx.storage, "fail_job")
    await ctx.storage.enqueue_job("db", "introspect_db", {"source": "erp"})
    with caplog.at_level(logging.DEBUG):
        start()
        await wait_for(lambda: failed, bool)
    text = failed[0][0][1]
    assert "database erp cannot be reached" in text
    assert "S3CRET" not in text and "S3CRET" not in caplog.text


async def test_worker_survives_l4_restart(l4, ctx, start):
    stop, task = start(retry_sleep=0.1)
    await asyncio.sleep(0.1)
    # Off the loop: L4 waits for a request in flight, which only the loop can finish.
    await asyncio.to_thread(l4.stop)
    await asyncio.sleep(0.3)
    assert not task.done()
    l4.start()
    await ctx.storage.enqueue_job("docs", "index_docs", {"collection": "none"})
    await wait_for(lambda: stats(ctx), lambda s: s["done"] == 1, timeout=5)


async def test_run_jobs_raises_what_a_handler_raised(ctx, run_jobs, monkeypatch):
    async def work(job_ctx, payload):
        raise KeyError("boom")

    handler(monkeypatch, work)
    await enqueue(ctx)
    with pytest.raises(KeyError, match="boom"):
        await run_jobs(ctx)
    assert HANDLERS["index_doc"] is work


# --- python -m agentknow.worker ---

SLOW_WORKER = """
import asyncio, pathlib, sys
from agentknow import worker

async def slow(ctx, payload):
    pathlib.Path(payload["marker"]).write_text("started")
    await asyncio.sleep(60)

worker.HANDLERS["index_doc"] = slow
raise SystemExit(worker.main(sys.argv[1:]))
"""


def test_main_refuses_another_version(l4, tmp_path, caplog):
    assert worker.main(["--config", str(write_config(tmp_path, l4.url, dim=999))]) == 2
    assert "StorageVersionError" in caplog.text


def test_main_with_a_bad_config(tmp_path, capsys):
    path = tmp_path / "server.yaml"
    path.write_text("dsn: postgresql://u:S3CRET@h/db\n")
    assert worker.main(["--config", str(path)]) == 1
    error = capsys.readouterr().err
    assert "dsn" in error and "S3CRET" not in error


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_main_runs_jobs_until_signalled(l4, ctx, tmp_path, process, signum):
    database = tmp_path / "erp.db"
    conn = sqlite3.connect(database)
    conn.execute("create table orders(id integer)")
    conn.close()
    config = write_config(
        tmp_path, l4.url, databases=[{"name": "erp", "type": "sqlite", "dsn_env": "L3_W_ERP"}])
    await ctx.storage.enqueue_job("db", "introspect_db", {"source": "erp"})
    child = process("-m", "agentknow.worker", "--config", config, L3_W_ERP=str(database))
    log = await asyncio.to_thread(read_until, child, "done")
    assert "introspect_db" in log and "HTTP Request" not in log
    # The line is logged just before the report is sent.
    await wait_for(lambda: ctx.storage.job_stats("db"), lambda s: s["done"] == 1)
    child.send_signal(signum)
    assert await asyncio.to_thread(child.wait, TIMEOUT) == 0


async def test_main_waits_for_l4(tmp_path, process):
    config = write_config(tmp_path, "http://127.0.0.1:1/v1")
    child = process("-m", "agentknow.worker", "--config", config)
    await asyncio.to_thread(read_until, child, "claim")
    assert child.poll() is None
    child.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(child.wait, TIMEOUT) == 0


async def test_second_signal_exits_at_once(l4, ctx, tmp_path, process):
    marker = tmp_path / "marker"
    script = tmp_path / "slow_worker.py"
    script.write_text(SLOW_WORKER)
    await enqueue(ctx, payload={"marker": str(marker)})
    child = process(script, "--config", write_config(tmp_path, l4.url))
    await wait_for(marker.exists, bool)
    child.send_signal(signal.SIGTERM)
    await asyncio.to_thread(read_until, child, "stopping")
    assert child.poll() is None  # the job goes on
    child.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(child.wait, TIMEOUT) == 130


def other_version(l4, tmp_path):
    """Make the next l4.start() serve a storage with another embedding_dim."""
    l4.root, l4.embedding_dim = tmp_path / "other-storage", 8


async def test_main_exits_when_l4_comes_up_with_another_version(l4, tmp_path, process):
    await asyncio.to_thread(l4.stop)
    child = process("-m", "agentknow.worker", "--config", write_config(tmp_path, l4.url))
    await asyncio.to_thread(read_until, child, "claim_job failed")
    other_version(l4, tmp_path)
    l4.start()
    assert await asyncio.to_thread(child.wait, TIMEOUT) == 2
    assert "StorageVersionError" in child.stderr.read()


async def test_main_exits_when_l4_restarts_with_another_version(l4, tmp_path, process):
    child = process("-m", "agentknow.worker", "--config", write_config(tmp_path, l4.url))
    await asyncio.to_thread(read_until, child, "started")
    await asyncio.sleep(0.7)  # so that it has been polling
    assert child.poll() is None
    await asyncio.to_thread(l4.stop)
    await asyncio.to_thread(read_until, child, "claim_job failed")
    other_version(l4, tmp_path)
    l4.start()
    assert await asyncio.to_thread(child.wait, TIMEOUT) == 2
    assert "StorageVersionError" in child.stderr.read()


# --- sources of server.yaml are queued at start (final review, item 2) ---

def configured_sources(cfg, tmp_path, monkeypatch):
    """cfg with a repo, a docs folder and a database of its own, as from server.yaml."""
    from agentknow.config import DocsConfig, RepoConfig
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "a.py").write_bytes(b"def f():\n    pass\n")
    (tmp_path / "manual").mkdir()
    (tmp_path / "manual" / "a.md").write_bytes(b"# Alpha\n\nbody\n")
    database = tmp_path / "erp.db"
    conn = sqlite3.connect(database)
    conn.execute("create table orders(id integer)")
    conn.close()
    monkeypatch.setenv("L3_W_ERP", str(database))
    cfg.repos = [RepoConfig(name="r", path=tmp_path / "repo")]
    cfg.docs = [DocsConfig(collection="manual", path=tmp_path / "manual")]
    cfg.databases = [DatabaseConfig(name="erp", type="sqlite", dsn_env="L3_W_ERP")]
    # The same, as server.yaml in tmp_path has it.
    return {"repos": [{"name": "r", "path": "repo"}],
            "docs": [{"collection": "manual", "path": "manual"}],
            "databases": [{"name": "erp", "type": "sqlite", "dsn_env": "L3_W_ERP"}]}


async def test_queue_configured_queues_each_source_once(ctx, cfg, tmp_path, monkeypatch):
    from agentknow.modules.sources import queue_configured
    configured_sources(cfg, tmp_path, monkeypatch)
    first = await queue_configured(ctx)
    assert len(first) == 3
    assert await queue_configured(ctx) == []  # the same jobs are still queued
    kinds = {m: await ctx.storage.job_stats(m) for m in ("code", "docs", "db")}
    assert all(s["queued"] == 1 for s in kinds.values())


async def test_queue_configured_skips_disabled_modules(ctx, cfg, tmp_path, monkeypatch):
    from agentknow.modules.sources import queue_configured
    configured_sources(cfg, tmp_path, monkeypatch)
    cfg.modules.db = False
    assert len(await queue_configured(ctx)) == 2
    assert (await ctx.storage.job_stats("db"))["queued"] == 0


async def test_on_ready_is_tried_again_until_it_succeeds(ctx, start):
    calls = []

    async def on_ready(job_ctx):
        calls.append(job_ctx)
        if len(calls) == 1:
            raise StorageUnavailableError("away")

    start(on_ready=on_ready)
    await wait_for(lambda: len(calls), lambda n: n == 2)
    await asyncio.sleep(0.2)
    assert len(calls) == 2


async def test_main_indexes_the_configured_sources(l4, ctx, cfg, tmp_path, process, monkeypatch):
    yaml = configured_sources(cfg, tmp_path, monkeypatch)
    child = process("-m", "agentknow.worker", "--config", write_config(tmp_path, l4.url, **yaml))
    for uri in ("code://r/a.py#f", "doc://manual/a.md#s1", "db://erp/main/orders"):
        await wait_for(lambda: ctx.storage.get_item(uri), lambda item: item is not None)
    child.send_signal(signal.SIGTERM)
    assert await asyncio.to_thread(child.wait, TIMEOUT) == 0
