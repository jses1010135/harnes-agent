"""The index worker: the handler of each job kind (D15), the loop that runs L4's jobs
through them, and `python -m agentknow.worker`.

A job is reported with the worker's id, so that once L4 has taken it back (600 s without
an update) and given it to another worker, a late report is ignored.

L4 may come back from being away as another version, so after a claim, job or report that
failed its health is checked before the next claim; a version that does not fit ends the
worker.
"""

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from agentknow.app.pipeline import Ctx, CtxFactory
from agentknow.config import ServerConfig, load_config, why_invalid
from agentknow.core.embed import make_embedder
from agentknow.modules.code.index import handle_index_file, handle_index_repo
from agentknow.modules.db.adapters import make_adapters
from agentknow.modules.db.index import handle_introspect_db
from agentknow.modules.docs.index import handle_index_doc, handle_index_docs
from agentknow.modules.sources import queue_configured
from ctxstore_client import (
    AsyncStorageClient,
    StorageBusyError,
    StorageTimeoutError,
    StorageUnavailableError,
    StorageVersionError,
)

log = logging.getLogger("agentknow.worker")

Handler = Callable[[Ctx, dict], Awaitable[None]]

HANDLERS: dict[str, Handler] = {
    "index_repo": handle_index_repo,
    "index_file": handle_index_file,
    "index_docs": handle_index_docs,
    "index_doc": handle_index_doc,
    "introspect_db": handle_introspect_db,
}

JOB_TIMEOUT = 540.0  # below L4's 600 s lease, with time left to report
_MAX_ERROR_CHARS = 2000
# L4 is away or too busy: the same report can succeed later.
_TRANSIENT = (StorageUnavailableError, StorageTimeoutError, StorageBusyError)
_EXIT_WRONG_VERSION = 2  # D19
_EXIT_BAD_CONFIG = 1
_EXIT_FORCED = 130  # a second signal

_SIGNALS = [signal.SIGINT, signal.SIGTERM]
if hasattr(signal, "SIGBREAK"):  # Windows
    _SIGNALS.append(signal.SIGBREAK)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    """Sleep, or less if told to stop."""
    try:
        async with asyncio.timeout(seconds):
            await stop.wait()
    except TimeoutError:
        pass


def _error_text(error: Exception) -> str:
    """What L4 keeps of a failure. A lone surrogate, as in a file name that is not UTF-8,
    cannot be sent as it is."""
    text = f"{type(error).__name__}: {error}"[:_MAX_ERROR_CHARS]
    return text.encode("utf-8", "backslashreplace").decode("utf-8")[:_MAX_ERROR_CHARS]


async def _l4_ready(storage: AsyncStorageClient) -> bool:
    """Whether L4 answers its health check. StorageVersionError, raised here or by any
    call, is not caught by the worker."""
    try:
        await storage.health()
    except StorageVersionError:
        raise
    except Exception as error:
        log.warning("L4 is not ready: %s", type(error).__name__)
        return False
    return True


async def _report(storage: AsyncStorageClient, send: Callable[[], Awaitable[None]], job: dict,
                  stop: asyncio.Event, retry_sleep: float) -> bool:
    """Tell L4 how a job went, again while L4 is away; a job left unreported stays
    running until L4 takes it back. Returns False if L4 did not get the report."""
    failed = False
    while True:
        last = stop.is_set()
        if not failed or await _l4_ready(storage):
            try:
                await send()
                return True
            except StorageVersionError:
                raise
            except _TRANSIENT as error:
                log.warning("cannot report job %s: %s", job["id"], type(error).__name__)
                failed = True
            except Exception as error:
                log.error("job %s is not reported: %s", job["id"], type(error).__name__)
                return False
        if last:
            return False
        await _sleep(stop, retry_sleep)


async def _run_job(ctx: Ctx, job: dict, worker_id: str, stop: asyncio.Event,
                   retry_sleep: float, job_timeout: float) -> bool:
    """Run one job and report it; False if it failed or the report did not reach L4."""
    started = time.perf_counter()
    failure = None
    try:
        async with asyncio.timeout(job_timeout) as timeout:
            await HANDLERS[job["kind"]](ctx, job["payload"])
    except StorageVersionError:
        raise
    except (Exception, asyncio.CancelledError) as error:
        # A CancelledError of the handler's own is its failure; one for this task is not.
        if isinstance(error, asyncio.CancelledError) and asyncio.current_task().cancelling():
            raise
        if isinstance(error, TimeoutError) and timeout.expired():
            error = TimeoutError(f"the job did not finish within {job_timeout:g} s")
        failure = _error_text(error)
        log.warning("job %s %s failed: %s", job["id"], job["kind"], failure,
                    exc_info=not isinstance(error, TimeoutError))
    else:
        log.info("job %s %s done in %.0f ms", job["id"], job["kind"],
                 (time.perf_counter() - started) * 1000)

    async def send() -> None:
        if failure is None:
            await ctx.storage.complete_job(job["id"], worker_id=worker_id)
        else:
            await ctx.storage.fail_job(job["id"], failure, worker_id=worker_id)

    reported = await _report(ctx.storage, send, job, stop, retry_sleep)
    return reported and failure is None


async def run_worker(make_ctx: CtxFactory, *, worker_id: str, stop: asyncio.Event,
                     idle_sleep: float = 0.5, retry_sleep: float = 5.0,
                     job_timeout: float = JOB_TIMEOUT,
                     on_ready: Callable[[Ctx], Awaitable[object]] | None = None) -> None:
    """Run jobs, one at a time, until stop is set; the job in hand is finished first.
    on_ready runs before the first claim, again until it succeeds. StorageVersionError
    ends it."""
    check = False  # whether something failed since L4 was last known to fit
    while not stop.is_set():
        ctx = make_ctx()
        if check:
            if not await _l4_ready(ctx.storage):
                await _sleep(stop, retry_sleep)
                continue
            check = False
            if stop.is_set():  # told to stop while L4 was slow to answer
                break
        if on_ready is not None:
            try:
                await on_ready(ctx)
                on_ready = None
            except StorageVersionError:
                raise
            except Exception as error:  # L4 away, most often
                log.warning("start-up work failed: %s", type(error).__name__)
                check = True
                await _sleep(stop, retry_sleep)
                continue
        try:
            job = await ctx.storage.claim_job(worker_id, kinds=list(HANDLERS))
        except StorageVersionError:
            raise
        except Exception as error:  # L4 away, most often
            log.warning("claim_job failed: %s", type(error).__name__)
            check = True
            await _sleep(stop, retry_sleep)
            continue
        if job is None:
            await _sleep(stop, idle_sleep)
        else:
            check = not await _run_job(ctx, job, worker_id, stop, retry_sleep, job_timeout)


# --- python -m agentknow.worker ---

async def _queue_configured(ctx: Ctx) -> None:
    jobs = await queue_configured(ctx)
    log.info("queued %d indexing jobs for the sources of server.yaml", len(jobs))


def _install_signals(stop: asyncio.Event) -> dict:
    """The first SIGINT or SIGTERM sets stop; a second one ends the process at once.
    Returns the handlers to restore.

    signal.signal, not the loop's handlers: it also runs while a job keeps the loop busy.
    """
    loop = asyncio.get_running_loop()
    received = []

    def first() -> None:
        log.info("stopping after the current job; signal again to exit at once")
        stop.set()

    def handle(signum, frame) -> None:
        if received:
            os._exit(_EXIT_FORCED)  # L4 takes the job back when its lease runs out
        received.append(signum)
        loop.call_soon_threadsafe(first)

    return {signum: signal.signal(signum, handle) for signum in _SIGNALS}


async def _serve(config: ServerConfig) -> int:
    stop = asyncio.Event()
    previous = _install_signals(stop)
    try:
        async with AsyncStorageClient(
                config.storage_url, embedding_dim=config.embedding.dim) as storage:
            ctx = Ctx(request_id="", storage=storage, config=config,
                      embedder=make_embedder(config), db=make_adapters(config))
            worker_id = f"{socket.gethostname()}-{os.getpid()}"
            try:
                await _l4_ready(storage)  # if it is away, the loop waits for it (D19)
                log.info("worker %s started", worker_id)
                # server.yaml's sources are indexed without an index_refresh.
                await run_worker(lambda: ctx, worker_id=worker_id, stop=stop,
                                 on_ready=_queue_configured)
            except StorageVersionError as error:
                log.error("%s: %s", type(error).__name__, error)
                return _EXIT_WRONG_VERSION
            log.info("worker %s stopped", worker_id)
            return 0
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # or a line for every idle poll
    parser = argparse.ArgumentParser(prog="python -m agentknow.worker",
                                     description="L3 index worker")
    parser.add_argument("--config", type=Path, default=Path("server.yaml"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except Exception as error:
        print(f"agentknow.worker: invalid config {args.config}: {why_invalid(error)}", file=sys.stderr)
        return _EXIT_BAD_CONFIG
    return asyncio.run(_serve(config))


if __name__ == "__main__":
    raise SystemExit(main())
