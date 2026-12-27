import asyncio
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from ctxstore.errors import (
    StorageBusyError,
    StorageInvalidArgument,
    StorageNotFoundError,
    StorageTimeoutError,
)
from ctxstore.executor import Executor, _ReadJob
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry

WAIT = 10  # upper bound for waits on events that the test itself will set


def msg(content, session_id="s1"):
    return {"method": "save_message",
            "args": {"session_id": session_id, "role": "user", "content": content}}


@pytest.fixture
def manager(tmp_path):
    m = StorageManager(tmp_path / "storage", embedding_dim=4)
    yield m
    m.close()


@pytest.fixture
def make_executor(manager):
    made = []

    def make(**options):
        ex = Executor(manager, MethodRegistry.from_manager(), **options)
        ex.start()
        made.append(ex)
        return ex

    yield make
    for ex in made:
        ex.stop()


@pytest.fixture
def executor(make_executor):
    return make_executor()


@pytest.fixture
def gate(manager, monkeypatch):
    """The first save_json waits on the writer thread until gate.release is set."""
    entered, release = threading.Event(), threading.Event()
    original = manager.save_json
    first = [True]

    def save_json(name, data):
        if first:
            first.clear()
            entered.set()
            release.wait(WAIT)
        return original(name, data)

    monkeypatch.setattr(manager, "save_json", save_json)
    yield SimpleNamespace(entered=entered, release=release)
    release.set()


@pytest.fixture
def slow_executor(make_executor, gate):
    # The accepted calls time out instead of waiting for the end of the test.
    ex = make_executor(queue_max=10, timeout=0.5)
    yield ex
    gate.release.set()  # before make_executor's teardown stops it


@pytest.fixture
def slow_executor_timeout_01(make_executor, gate):
    ex = make_executor(timeout=0.1)
    yield ex
    gate.release.set()


async def entered(event):
    assert await asyncio.to_thread(event.wait, WAIT)


# --- from the brief ---

async def test_batch_rolls_back_and_reports_index(executor):
    ops = [{"method": "save_message", "args": {"session_id": "s1", "role": "user", "content": f"m{i}"}} for i in range(3)]
    ops += [{"method": "upsert_item", "args": {"item": {"module": "docs"}}},          # 缺 uri → ValueError
            {"method": "save_message", "args": {"session_id": "s1", "role": "user", "content": "m9"}}]
    with pytest.raises(StorageInvalidArgument) as e:
        await executor.batch(ops)
    assert e.value.op_index == 3
    assert await executor.call("get_messages", {"session_id": "s1"}) == []


@pytest.mark.parametrize("m", ["get_item", "claim_job", "save_json", "save_file", "delete_file"])
async def test_batch_rejects_read_and_claim(executor, m):
    with pytest.raises(StorageInvalidArgument):
        await executor.batch([{"method": m, "args": {}}])


async def test_batch_max_ops(executor):
    with pytest.raises(StorageInvalidArgument):
        await executor.batch([{"method": "complete_job", "args": {"job_id": 1}}] * 501)


async def test_queue_full_busy_while_reads_work(slow_executor):   # queue_max=10，寫入執行緒被測試用的 Event 卡住
    results = await asyncio.gather(*[slow_executor.call("save_json", {"name": f"n{i}", "data": {}}) for i in range(50)], return_exceptions=True)
    assert sum(isinstance(r, StorageBusyError) for r in results) >= 39
    assert (await slow_executor.call("health", {}))["status"] == "ok"


async def test_timeout(slow_executor_timeout_01):
    with pytest.raises(StorageTimeoutError):
        await slow_executor_timeout_01.call("save_json", {"name": "x", "data": {}})


# --- calls ---

async def test_calls_return_results(executor):
    first = await executor.call("save_message", {"session_id": "s1", "role": "user", "content": "a"})
    assert isinstance(first, int)
    assert [m["content"] for m in await executor.call("get_messages", {"session_id": "s1"})] == ["a"]


async def test_unknown_method_and_bad_arguments(executor):
    with pytest.raises(StorageNotFoundError):
        await executor.call("drop_everything", {})
    with pytest.raises(StorageInvalidArgument):
        await executor.call("get_messages", {"session_id": 5})
    with pytest.raises(StorageInvalidArgument):
        await executor.call("save_message", {"session_id": "s", "role": "user"})


async def test_handlers_are_looked_up_at_call_time(executor, monkeypatch):     # R6
    monkeypatch.setattr(executor.manager, "job_stats", lambda module=None: {"patched": 1})
    assert await executor.call("job_stats", {}) == {"patched": 1}


async def test_writes_on_one_thread_reads_on_the_pool(executor, monkeypatch):
    manager = executor.manager
    writers, readers = set(), set()
    save_message, get_messages = manager.save_message, manager.get_messages

    def recording(fn, threads):
        def wrapper(*args, **kwargs):
            threads.add(threading.current_thread().name)
            return fn(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(manager, "save_message", recording(save_message, writers))
    monkeypatch.setattr(manager, "get_messages", recording(get_messages, readers))
    await asyncio.gather(
        *[executor.call("save_message", {"session_id": "s", "role": "user", "content": str(i)})
          for i in range(20)],
        *[executor.call("get_messages", {"session_id": "s"}) for _ in range(20)])
    assert writers == {"ctxstore-writer"}
    assert readers and all(name.startswith("ctxstore-reader") for name in readers)
    assert len(readers) <= 4


async def test_reads_run_in_parallel(make_executor, manager, monkeypatch):
    ex = make_executor(pool_size=2)
    barrier = threading.Barrier(2, timeout=WAIT)
    get_messages = manager.get_messages

    def both_at_once(*args, **kwargs):
        barrier.wait()  # breaks, failing the test, unless two reads run together
        return get_messages(*args, **kwargs)

    monkeypatch.setattr(manager, "get_messages", both_at_once)
    assert await asyncio.gather(*[ex.call("get_messages", {"session_id": "s"}) for _ in range(2)]) == [[], []]


async def test_reads_go_on_while_a_write_is_stuck(slow_executor, gate):
    task = asyncio.create_task(slow_executor.call("save_json", {"name": "a", "data": {}}))
    await entered(gate.entered)
    assert await slow_executor.call("load_json", {"name": "a"}) is None
    gate.release.set()
    await task


async def test_write_that_times_out_in_the_queue_never_runs(slow_executor_timeout_01, gate, manager):
    ex = slow_executor_timeout_01
    first = asyncio.create_task(ex.call("save_json", {"name": "started", "data": {"v": 1}}))
    await entered(gate.entered)
    with pytest.raises(StorageTimeoutError):
        await ex.call("save_json", {"name": "queued", "data": {"v": 2}})
    with pytest.raises(StorageTimeoutError):
        await first                         # timed out too, but it had started
    gate.release.set()
    await asyncio.to_thread(ex.stop)        # runs whatever is queued
    assert manager.load_json("started") == {"v": 1}
    assert manager.load_json("queued") is None


async def test_stop_drains_the_queue_and_depth_is_reported(make_executor, gate, manager):
    ex = make_executor(timeout=WAIT)
    tasks = [asyncio.create_task(ex.call("save_json", {"name": f"n{i}", "data": {"i": i}}))
             for i in range(5)]
    await entered(gate.entered)             # n0 is running; n1..n4 are queued
    assert ex.queue_depth() == 4
    assert (await ex.call("health", {}))["writer_queue_depth"] == 4
    gate.release.set()
    await asyncio.to_thread(ex.stop)
    await asyncio.gather(*tasks)
    assert [manager.load_json(f"n{i}") for i in range(5)] == [{"i": i} for i in range(5)]
    assert manager.health()["writer_queue_depth"] == 0


async def test_calls_after_stop_are_refused(make_executor):
    ex = make_executor()
    ex.stop()
    ex.stop()
    for name, args in [("health", {}), ("save_json", {"name": "n", "data": {}})]:
        with pytest.raises(StorageBusyError):
            await ex.call(name, args)
    with pytest.raises(StorageBusyError):
        await ex.batch([msg("a")])


async def test_requeue_timer_queues_a_write(make_executor, manager, monkeypatch):
    called = threading.Event()
    seen = []

    def requeue_stale_jobs(timeout_seconds=600, *, max_attempts=3):
        seen.append((timeout_seconds, threading.current_thread().name))
        called.set()
        return 0

    monkeypatch.setattr(manager, "requeue_stale_jobs", requeue_stale_jobs)
    make_executor(requeue_stale_seconds=123, requeue_interval_seconds=0.01)
    await entered(called)
    assert seen[0] == (123, "ctxstore-writer")


async def test_requeue_timer_really_requeues(make_executor, manager):
    job_id = manager.enqueue_job("docs", "index", {})
    assert manager.claim_job("w1")["id"] == job_id
    make_executor(requeue_stale_seconds=0, requeue_interval_seconds=0.01)
    deadline = time.monotonic() + WAIT
    while manager.job_stats()["queued"] != 1:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)


# --- batch ---

async def test_batch_runs_in_order_in_one_transaction(executor, monkeypatch):
    manager = executor.manager
    begins = []
    write = manager._write

    def counting_write():
        begins.append(manager._conn().in_transaction)
        return write()

    monkeypatch.setattr(manager, "_write", counting_write)
    results = await executor.batch([msg("a"), msg("b"),
                                    {"method": "upsert_item",
                                     "args": {"item": {"uri": "u", "module": "docs", "kind": "doc"}}}])
    assert len(results) == 3 and results[0] < results[1]
    assert begins[0] is False and all(begins[1:])     # one BEGIN; the ops joined it
    assert [m["content"] for m in await executor.call("get_messages", {"session_id": "s1"})] == ["a", "b"]


async def test_empty_batch(executor):
    assert await executor.batch([]) == []


@pytest.mark.parametrize("ops, index", [
    ("nope", None),
    ([msg("a"), "nope"], 1),
    ([msg("a"), {"method": "save_message"}], 1),
    ([{"method": "save_message", "args": [], }], 0),
    ([msg("a"), {"method": "drop_everything", "args": {}}], 1),
    ([msg("a"), {"method": "backup", "args": {"dest_path": "x"}}], 1),
])
async def test_batch_shape_errors(executor, ops, index):
    with pytest.raises(StorageInvalidArgument) as caught:
        await executor.batch(ops)
    assert caught.value.op_index == index
    assert await executor.call("get_messages", {"session_id": "s1"}) == []


async def test_batch_bad_arguments_carry_op_index(executor):
    with pytest.raises(StorageInvalidArgument) as caught:
        await executor.batch([msg("a"), {"method": "save_message", "args": {"role": "user"}}])
    assert caught.value.op_index == 1


async def test_batch_keeps_the_error_type(executor):
    with pytest.raises(StorageNotFoundError) as caught:
        await executor.batch([msg("a"), {"method": "complete_job", "args": {"job_id": 99}}])
    assert caught.value.op_index == 1
    assert await executor.call("get_messages", {"session_id": "s1"}) == []


async def test_batch_limit_is_inclusive(executor):
    assert len(await executor.batch([msg(str(i)) for i in range(500)])) == 500
    with pytest.raises(StorageInvalidArgument):
        await executor.batch([msg("x")] * 3, max_ops=2)


async def test_batch_queue_full(slow_executor, gate):
    task = asyncio.create_task(slow_executor.call("save_json", {"name": "a", "data": {}}))
    await entered(gate.entered)
    queued = [asyncio.create_task(slow_executor.batch([msg(str(i))])) for i in range(10)]
    await asyncio.sleep(0)                    # let them queue
    with pytest.raises(StorageBusyError):
        await slow_executor.batch([msg("x")])
    gate.release.set()
    await asyncio.gather(task, *queued, return_exceptions=True)


# --- backup (R17) ---

async def test_backup_through_the_executor(executor, manager):
    dest = manager.root / "backups" / "b.db"
    await executor.call("backup", {"dest_path": str(dest)})
    with closing(sqlite3.connect(dest)) as conn:
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == 1
    with pytest.raises(StorageInvalidArgument):
        await executor.backup(str(manager.root / "elsewhere.db"))
    with pytest.raises(StorageInvalidArgument):
        await executor.call("backup", {"dest_path": str(dest), "nope": 1})


async def test_backup_to_a_locked_destination_is_busy(executor, manager):
    manager.backup_timeout_seconds = 0.3
    dest = manager.root / "backups" / "locked.db"
    with closing(sqlite3.connect(dest, isolation_level=None)) as holder:
        holder.execute("CREATE TABLE t(x)")
        holder.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        with pytest.raises(StorageBusyError):
            await executor.backup(str(dest))
        assert time.monotonic() - started < 3
        holder.execute("ROLLBACK")


async def test_backup_has_its_own_thread_and_no_call_timeout(make_executor, manager, monkeypatch):
    ex = make_executor(pool_size=1, timeout=0.05)
    entered_backup, release = threading.Event(), threading.Event()
    threads = []

    def slow_backup(dest_path):
        threads.append(threading.current_thread().name)
        entered_backup.set()
        release.wait(WAIT)

    monkeypatch.setattr(manager, "backup", slow_backup)
    task = asyncio.create_task(ex.call("backup", {"dest_path": "x"}))
    await entered(entered_backup)
    # The only reader slot is free, and writes go on.
    assert (await ex.call("health", {}))["status"] == "ok"
    await ex.call("save_message", {"session_id": "s", "role": "user", "content": "a"})
    await asyncio.sleep(0.2)                  # well past the 0.05 s call timeout
    release.set()
    assert await task is None
    assert threads == ["ctxstore-backup"]


# --- timeouts (Y2, Y5) ---

async def test_write_timeout_says_the_write_may_still_complete(slow_executor_timeout_01):
    with pytest.raises(StorageTimeoutError, match="the write may still complete"):
        await slow_executor_timeout_01.call("save_json", {"name": "x", "data": {}})


async def test_batch_timeout_says_the_write_may_still_complete(slow_executor_timeout_01, gate):
    ex = slow_executor_timeout_01
    first = asyncio.create_task(ex.call("save_json", {"name": "a", "data": {}}))
    await entered(gate.entered)
    with pytest.raises(StorageTimeoutError, match="the write may still complete"):
        await ex.batch([msg("a")])
    with pytest.raises(StorageTimeoutError):
        await first


@pytest.fixture
def bounded_queries(manager, monkeypatch):
    """SLOW_SQL gives up after 8 s by itself, so a lost interrupt fails a test (at
    pool_is_free's 3 s) instead of hanging the teardown that waits for the reader."""
    give_up = time.monotonic() + 8
    open_connection = manager._open

    def bounded():
        conn = open_connection()
        conn.set_progress_handler(lambda: time.monotonic() > give_up, 10_000)
        return conn

    monkeypatch.setattr(manager, "_open", bounded)


# Counts for a very long time unless it is interrupted.
SLOW_SQL = ("SELECT count(*) FROM (WITH RECURSIVE c(x) AS "
            "(SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 1000000000) SELECT x FROM c)")


async def pool_is_free(ex):
    deadline = time.monotonic() + 3
    while True:
        try:
            return await ex.call("get_messages", {"session_id": "s"})
        except StorageTimeoutError:
            assert time.monotonic() < deadline, "the reader thread is still busy"


async def test_read_timeout_interrupts_the_query(make_executor, bounded_queries):
    ex = make_executor(pool_size=1, timeout=0.2)
    with pytest.raises(StorageTimeoutError) as caught:
        await ex.call("execute_query", {"sql": SLOW_SQL})
    assert "write" not in caught.value.message
    assert await pool_is_free(ex) == []


async def test_read_timeout_reaches_a_query_that_starts_later(
        make_executor, manager, monkeypatch, bounded_queries):
    """The timeout fires between statements, where one interrupt() would be lost."""
    ex = make_executor(pool_size=1, timeout=0.1)

    def job_stats(module=None):
        with manager._read() as conn:
            time.sleep(0.2)
            conn.execute(SLOW_SQL).fetchone()

    monkeypatch.setattr(manager, "job_stats", job_stats)
    with pytest.raises(StorageTimeoutError):
        await ex.call("job_stats", {})
    assert await pool_is_free(ex) == []
    # The interrupted thread's connection is not left inside the old transaction.
    await ex.call("save_message", {"session_id": "s", "role": "user", "content": "a"})
    assert len(await ex.call("get_messages", {"session_id": "s"})) == 1


# --- the read job's connections ---

async def test_a_read_does_not_open_the_query_only_connection(make_executor, manager, monkeypatch):
    ex = make_executor(pool_size=1)
    opened = []
    open_connection = manager._open
    monkeypatch.setattr(manager, "_open", lambda: opened.append(1) or open_connection())
    await ex.call("get_messages", {"session_id": "s"})
    assert len(opened) == 1                    # the reader's own connection, no second one


def test_a_failing_cleanup_rollback_does_not_hide_the_error(caplog):
    class Broken:
        in_transaction = True

        def execute(self, sql):
            raise sqlite3.OperationalError("rollback failed")

    def fail():
        raise StorageNotFoundError("the original")

    job = _ReadJob(SimpleNamespace(_thread_connections=lambda: [Broken()]), fail)
    with pytest.raises(StorageNotFoundError, match="the original"):
        job.run()
    assert "rollback failed" in caplog.text
