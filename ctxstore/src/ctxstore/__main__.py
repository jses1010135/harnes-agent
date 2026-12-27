"""The L4 Storage Gateway process: python -m ctxstore [--config storage.yaml].

Exit codes: 0 stopped by SIGINT/SIGTERM, 1 failed while running, 2 listen.host is not
loopback, 3 the storage directory is in use, 4 it could not start (bad config, database,
port in use, ...), 130 a second SIGINT/SIGTERM while starting.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

import uvicorn
from filelock import FileLock, Timeout
from pydantic import ValidationError

from ctxstore.config import StorageConfig, load_config
from ctxstore.errors import StorageInitError
from ctxstore.executor import Executor
from ctxstore.http import create_app
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry

EXIT_RUNTIME_FAILED = 1
EXIT_NOT_LOOPBACK = 2
EXIT_IN_USE = 3
EXIT_INIT_FAILED = 4
EXIT_FORCED = 130  # a second signal before serving

_SIGNALS = [signal.SIGINT, signal.SIGTERM]
if hasattr(signal, "SIGBREAK"):  # Windows
    _SIGNALS.append(signal.SIGBREAK)

log = logging.getLogger("ctxstore")


class _StopSignal:
    """The handler for SIGINT and SIGTERM, from before the storage is opened.

    It never interrupts what is running: a server that exists, or is made later, is told to
    exit. A second signal before the server has started (opening the storage can be slow)
    calls force_exit, which ends the process at once.
    """

    def __init__(self, force_exit=lambda: os._exit(EXIT_FORCED)):
        self.received = False
        self.server: uvicorn.Server | None = None
        self._force_exit = force_exit

    def __call__(self, signum, frame) -> None:
        starting = self.server is None or not self.server.started
        if self.received and starting:
            self._force_exit()
            return
        self.received = True
        if self.server is not None:
            self.server.should_exit = True


class _LogFormat(logging.Formatter):
    """The request log ("ctxstore.http") stays one bare JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        if record.name == "ctxstore.http" and record.levelno == logging.INFO:
            return record.getMessage()
        return super().format(record)


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(_LogFormat("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])


def _fail(code: int, message: str) -> int:
    print(f"ctxstore: {message}", file=sys.stderr)
    return code


async def _serve(server: uvicorn.Server, executor: Executor) -> None:
    """Serve until told to stop, then finish the queued writes."""
    try:
        await server.serve()
    except SystemExit:
        pass  # uvicorn cannot listen; it has logged why and left server.started False
    finally:
        await asyncio.to_thread(executor.stop)


def _run(config: StorageConfig, stop: _StopSignal) -> int:
    """Open the storage and serve it, with the lock held."""
    server = None
    try:
        manager = StorageManager(
            config.root,
            embedding_dim=config.embedding_dim,
            dictionary=config.dictionary,
            backup_timeout_seconds=config.backup_timeout_seconds,
        )
        try:
            executor = Executor(
                manager,
                MethodRegistry.from_manager(),
                queue_max=config.queue_max,
                pool_size=config.pool_size,
                timeout=config.call_timeout_seconds,
                requeue_stale_seconds=config.requeue_stale_seconds,
                requeue_interval_seconds=config.requeue_interval_seconds,
            )
            try:
                executor.start()
                # uvicorn makes the socket from host and port, so asyncio sets TCP_NODELAY.
                server = uvicorn.Server(uvicorn.Config(
                    create_app(executor, config),
                    host=config.host,
                    port=config.port,
                    log_config=None,
                    access_log=False,  # create_app logs every request
                    lifespan="off",
                    ws="none",
                    # A client that stalls mid-request must not keep the process up for ever.
                    timeout_graceful_shutdown=int(config.call_timeout_seconds) + 5,
                ))
                stop.server = server
                if stop.received:
                    return 0
                asyncio.run(_serve(server, executor))
            finally:
                executor.stop()  # does nothing if _serve has stopped it
        finally:
            manager.close()
    except StorageInitError as error:  # says what is wrong; a traceback would add nothing
        return _fail(EXIT_INIT_FAILED, f"cannot open the storage: {error}")
    except Exception:
        if server is not None and server.started:
            log.exception("the gateway failed")
            return EXIT_RUNTIME_FAILED
        log.exception("cannot start the gateway")
        return EXIT_INIT_FAILED
    if not server.started and not stop.received:
        return _fail(EXIT_INIT_FAILED, f"cannot listen on {config.host}:{config.port}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ctxstore", description="L4 Storage Gateway")
    parser.add_argument("--config", type=Path, default=Path("storage.yaml"))
    args = parser.parse_args(argv)
    _configure_logging()

    try:
        config = load_config(args.config)
    except ValidationError as error:
        not_loopback = any(detail["loc"] == ("host",) for detail in error.errors())
        code = EXIT_NOT_LOOPBACK if not_loopback else EXIT_INIT_FAILED
        return _fail(code, f"invalid config {args.config}: {error}")
    except Exception as error:
        return _fail(EXIT_INIT_FAILED, f"cannot read config {args.config}: {error}")

    try:
        config.root.mkdir(parents=True, exist_ok=True)
        lock = FileLock(config.root / ".gateway.lock")  # D10
        lock.acquire(timeout=0)
    except Timeout:
        return _fail(EXIT_IN_USE, f"storage is in use by another process or client: {config.root}")
    except Exception as error:
        return _fail(EXIT_INIT_FAILED, f"cannot lock {config.root}: {error}")

    # uvicorn handles the signals while serving, then raises them again for the handlers it
    # found. With the default ones the process would die before cleaning up.
    def force_exit() -> None:
        print("ctxstore: second signal while starting, forced exit", file=sys.stderr)
        try:
            lock.release(force=True)
        finally:
            os._exit(EXIT_FORCED)

    stop = _StopSignal(force_exit)
    previous = {sig: signal.signal(sig, stop) for sig in _SIGNALS}
    try:
        return _run(config, stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
