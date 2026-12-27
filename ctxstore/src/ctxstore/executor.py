"""Runs manager calls for the Gateway: every write on one thread, reads on a pool.

SQLite allows one writer at a time, so writes queue for a single thread instead of
contending for the lock. Reads run on a pool of threads, each with its own connection
(StorageManager._conn() is per thread), and see WAL snapshots while a write is going on.
"""

import asyncio
import concurrent.futures
import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from ctxstore.errors import StorageBusyError, StorageTimeoutError
from ctxstore.errors_map import to_storage_error
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry

log = logging.getLogger(__name__)

_STOP = object()  # tells the writer thread to end


def _mapped(fn: Callable[[], Any]) -> Callable[[], Any]:
    """fn, raising StorageErrors only (mapped in the thread that ran it)."""

    def run():
        try:
            return fn()
        except Exception as error:
            raise to_storage_error(error) from error

    return run


class Timing:
    """How long one call waited for a thread and ran on it, for the caller's log."""

    def __init__(self):
        self._submitted = self._started = self._finished = None

    def wrap(self, fn: Callable[[], Any]) -> Callable[[], Any]:
        """fn, timed from now."""
        self._submitted = time.monotonic()

        def run():
            self._started = time.monotonic()
            try:
                return fn()
            finally:
                self._finished = time.monotonic()

        return run

    @property
    def queued_ms(self) -> float:
        return _ms(self._submitted, self._started)

    @property
    def run_ms(self) -> float:
        return _ms(self._started, self._finished)


def _ms(start: float | None, end: float | None) -> float:
    """Milliseconds from start to end (now, if not ended); 0 if not started."""
    if start is None:
        return 0.0
    return round(((time.monotonic() if end is None else end) - start) * 1000, 3)


class _ReadJob:
    """One read on a reader thread, which a timed-out caller can interrupt."""

    def __init__(self, manager: StorageManager, fn: Callable[[], Any]):
        self._manager = manager
        self._fn = fn
        # Held while interrupting, so that the thread's next job is never interrupted.
        self._lock = threading.Lock()
        self._connections: list = []

    def run(self) -> Any:
        # The live list: a connection that fn is the first on this thread to open (the
        # query-only one) joins it, so interrupt() reaches it too.
        connections = self._manager._thread_connections()
        with self._lock:
            self._connections = connections
        try:
            return self._fn()
        finally:
            with self._lock:
                self._connections = []
            # An interrupted COMMIT would leave this thread reading an old snapshot.
            for conn in connections:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except Exception:
                    log.exception("cannot roll back after a read")

    def interrupt(self) -> None:
        with self._lock:
            for conn in list(self._connections):
                conn.interrupt()


def _interrupt_until_done(job: _ReadJob, future: Future) -> None:
    # interrupt() only stops statements running right now, and the job may be between two.
    if not future.done():
        job.interrupt()
        asyncio.get_running_loop().call_later(0.05, _interrupt_until_done, job, future)


class Executor:
    def __init__(
        self,
        manager: StorageManager,
        registry: MethodRegistry,
        *,
        queue_max: int = 1000,
        pool_size: int = 4,
        timeout: float = 10.0,
        requeue_stale_seconds: int = 600,
        requeue_interval_seconds: float = 60,
    ):
        self.manager = manager
        self.registry = registry
        self._timeout = timeout
        self._pool_size = pool_size
        self._requeue_stale_seconds = requeue_stale_seconds
        self._requeue_interval_seconds = requeue_interval_seconds
        self._queue: queue.Queue = queue.Queue(maxsize=queue_max)
        # Guards _running, so that nothing is queued after stop() queued _STOP.
        self._state_lock = threading.Lock()
        self._running = False
        self._stopping = threading.Event()
        self._readers: ThreadPoolExecutor | None = None
        self._writer: threading.Thread | None = None
        self._timer: threading.Thread | None = None
        self._backups: set[threading.Thread] = set()

    # --- lifecycle ---

    def start(self) -> None:
        with self._state_lock:
            if self._running:
                return
            self._readers = ThreadPoolExecutor(self._pool_size, thread_name_prefix="ctxstore-reader")
            self._writer = threading.Thread(target=self._write_loop, name="ctxstore-writer", daemon=True)
            self._writer.start()
            self._stopping.clear()
            if self._requeue_interval_seconds > 0:
                self._timer = threading.Thread(
                    target=self._requeue_loop, name="ctxstore-requeue", daemon=True)
                self._timer.start()
            self._running = True
        self.manager.writer_queue_depth_source = self.queue_depth

    def stop(self) -> None:
        """Run what is already queued, then end the threads; calls after this are refused.

        Blocks until then, running backups included: on an event loop, use
        ``await asyncio.to_thread(executor.stop)``.
        """
        with self._state_lock:
            if not self._running:
                return
            self._running = False
        self._stopping.set()
        if self._timer is not None:
            self._timer.join()
        self._queue.put(_STOP)  # waits for room: the writer is still taking work
        self._writer.join()
        self._readers.shutdown(wait=True)
        for thread in list(self._backups):
            thread.join()
        if self.manager.writer_queue_depth_source == self.queue_depth:
            self.manager.writer_queue_depth_source = None

    def queue_depth(self) -> int:
        """Writes waiting for the writer thread (not counting the one it is running)."""
        return self._queue.qsize()

    # --- calls ---

    async def call(self, name: str, args: dict, *, timing: Timing | None = None) -> Any:
        """Run one method. The timeout counts time spent in the queue.

        A call that times out while queued normally never runs. A write that has started runs
        to its commit or rollback whatever the caller does; a read that has started is
        interrupted, to free its thread.
        """
        spec = self.registry.get(name)
        timing = timing or Timing()
        if name == "backup":
            return await self.backup(**spec.validate(args), timing=timing)

        def run():
            # Looked up now, not when the executor was built (R6).
            return self.registry.dispatch(self.manager, name, args)

        if spec.kind != "read":
            return await self._wait(self._submit_write(timing.wrap(_mapped(run))), write=True)
        job = _ReadJob(self.manager, run)
        future = self._submit_read(timing.wrap(_mapped(job.run)))
        try:
            return await self._wait(future)
        except StorageTimeoutError:
            _interrupt_until_done(job, future)
            raise

    async def batch(
        self, ops: list[dict], max_ops: int = 500, *, timing: Timing | None = None
    ) -> list[Any]:
        """Run write ops in order in one transaction on the writer thread.

        If op i fails, everything is rolled back and its error is raised with op_index=i.
        """
        checked = self.registry.check_batch(ops, max_ops)

        def run():
            results = []
            with self.manager._write():
                for index, (spec, args) in enumerate(checked):
                    try:
                        results.append(self.registry.dispatch(self.manager, spec.name, args))
                    except Exception as error:
                        raise to_storage_error(error, op_index=index) from error
            return results

        timing = timing or Timing()
        return await self._wait(self._submit_write(timing.wrap(_mapped(run))), write=True)

    async def backup(self, dest_path: str, *, timing: Timing | None = None) -> None:
        """Back up on a thread of its own: not a reader slot, and not the call timeout.

        The manager's backup_timeout_seconds bounds it instead (R17).
        """
        self.registry.get("backup").validate({"dest_path": dest_path})
        future: Future = Future()
        run = _mapped(lambda: self.registry.dispatch(self.manager, "backup", {"dest_path": dest_path}))
        run = (timing or Timing()).wrap(run)

        def thread_main():
            try:
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(run())
                    except BaseException as error:
                        future.set_exception(error)
            finally:
                self._backups.discard(threading.current_thread())

        with self._state_lock:
            self._check_running()
            thread = threading.Thread(target=thread_main, name="ctxstore-backup", daemon=True)
            self._backups.add(thread)
            thread.start()
        return await asyncio.wrap_future(future)

    # --- internals ---

    def _check_running(self) -> None:
        if not self._running:
            raise StorageBusyError("the storage gateway is not running")

    def _submit_read(self, fn: Callable[[], Any]) -> Future:
        with self._state_lock:
            self._check_running()
            return self._readers.submit(fn)

    def _submit_write(self, fn: Callable[[], Any]) -> Future:
        future: Future = Future()
        with self._state_lock:
            self._check_running()
            try:
                self._queue.put_nowait((fn, future))
            except queue.Full:
                raise StorageBusyError(
                    f"write queue is full ({self._queue.maxsize} waiting)") from None
        return future

    async def _wait(self, future: Future, *, write: bool = False) -> Any:
        try:
            # On timeout, wait_for cancels the wrapper, which cancels the future if it has
            # not started.
            return await asyncio.wait_for(asyncio.wrap_future(future), self._timeout)
        except TimeoutError:
            message = f"no result within {self._timeout} s"
            if write:
                message += "; the write may still complete"
            raise StorageTimeoutError(message) from None

    def _write_loop(self) -> None:
        while True:
            job = self._queue.get()
            if job is _STOP:
                return
            fn, future = job
            if not future.set_running_or_notify_cancel():
                continue  # its caller timed out while it waited
            try:
                future.set_result(fn())
            except BaseException as error:
                future.set_exception(error)

    def _requeue_loop(self) -> None:
        def run():
            return self.registry.dispatch(
                self.manager, "requeue_stale_jobs", {"timeout_seconds": self._requeue_stale_seconds})

        while not self._stopping.wait(self._requeue_interval_seconds):
            try:
                future = self._submit_write(_mapped(run))
            except StorageBusyError as error:
                log.warning("requeue_stale_jobs skipped: %s", error)
                continue
            future.add_done_callback(_log_failure)


def _log_failure(future: concurrent.futures.Future) -> None:
    if not future.cancelled() and future.exception() is not None:
        log.error("requeue_stale_jobs failed: %s", future.exception())
