"""`python -m agentknow.server`: the three MCP endpoints on a loopback port.

Exit codes: 0 stopped by a signal, 1 bad config or it cannot listen, 2 the host is not
loopback or L4 is of another version, 130 a second signal.
"""

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from agentknow.adapters.mcp import build_app
from agentknow.app.pipeline import Ctx
from agentknow.config import ServerConfig, load_config, why_invalid
from agentknow.core.embed import make_embedder
from agentknow.modules.db.adapters import make_adapters
from agentknow.tools import build_registry
from ctxstore_client import AsyncStorageClient, StorageVersionError

log = logging.getLogger("agentknow.server")

_EXIT_FAILED = 1
_EXIT_REFUSED = 2  # not loopback, or L4 of another version (D19)
_EXIT_FORCED = 130  # a second signal
_SIGNALS = [signal.SIGINT, signal.SIGTERM]


class _Server(uvicorn.Server):
    """The first signal stops serving, the second ends the process at once.

    uvicorn's own handler raises the signal again once it has stopped, which would end the
    process before the storage client is closed, and with another exit code.
    """

    def handle_exit(self, sig, frame) -> None:
        if self.should_exit:
            os._exit(_EXIT_FORCED)
        self.should_exit = True


@contextlib.contextmanager
def _startup_signals(stopping: asyncio.Event):
    """Until uvicorn takes the signals over, as _Server does: the first sets stopping, a
    second ends the process at once."""
    loop = asyncio.get_running_loop()
    received = []

    def handle(signum, frame) -> None:
        if received:
            os._exit(_EXIT_FORCED)
        received.append(signum)
        loop.call_soon_threadsafe(stopping.set)

    previous = {signum: signal.signal(signum, handle) for signum in _SIGNALS}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


async def _health(storage: AsyncStorageClient, stopping: asyncio.Event) -> bool:
    """L4's health check, cut short by a signal; False if a signal came."""
    check = asyncio.create_task(storage.health())
    wait = asyncio.create_task(stopping.wait())
    try:
        await asyncio.wait({check, wait}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        wait.cancel()
    if stopping.is_set():
        check.cancel()
        await asyncio.gather(check, return_exceptions=True)
        return False
    await check  # what it raised, it raises here
    return True


async def _serve(config: ServerConfig) -> int:
    stopping = asyncio.Event()
    with _startup_signals(stopping):
        return await _serve_until(config, stopping)


async def _serve_until(config: ServerConfig, stopping: asyncio.Event) -> int:
    # One client for the whole process: code_edit's lock per storage relies on it. The
    # database adapters connect for each query, so they have nothing to close.
    async with AsyncStorageClient(
            config.storage_url, embedding_dim=config.embedding.dim) as storage:
        try:
            if not await _health(storage, stopping):
                log.info("stopped before serving")
                return 0
        except StorageVersionError as error:
            log.error("%s: %s", type(error).__name__, error)
            return _EXIT_REFUSED
        except Exception as error:  # D19: the tools say SOURCE_UNAVAILABLE until it is up
            log.warning("L4 is not ready: %s", type(error).__name__)
        ctx = Ctx(request_id="", storage=storage, config=config,
                  embedder=make_embedder(config), db=make_adapters(config))
        server = _Server(uvicorn.Config(
            build_app(build_registry(config), lambda: ctx),
            host=config.host,
            port=config.port,
            log_config=None,
            access_log=False,  # run_tool logs every call
            lifespan="on",
            ws="none",
            # A client that keeps a stream open must not keep the process up for ever.
            timeout_graceful_shutdown=int(config.tool_timeout_seconds) + 5,
        ))
        if stopping.is_set():
            return 0

        async def stop_on_signal():  # one that came before uvicorn took the signals over
            await stopping.wait()
            server.should_exit = True

        watch = asyncio.create_task(stop_on_signal())
        try:
            await server.serve()
        except SystemExit:
            pass  # uvicorn cannot listen; it has logged why and left server.started False
        finally:
            watch.cancel()
        return 0 if server.started or stopping.is_set() else _EXIT_FAILED


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # or a line for every call to L4
    parser = argparse.ArgumentParser(prog="python -m agentknow.server",
                                     description="L3 Agent Knowledge Gateway")
    parser.add_argument("--config", type=Path, default=Path("server.yaml"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except Exception as error:
        print(f"agentknow.server: invalid config {args.config}: {why_invalid(error)}",
              file=sys.stderr)
        not_loopback = isinstance(error, ValidationError) and any(
            detail["loc"] == ("host",) for detail in error.errors())
        return _EXIT_REFUSED if not_loopback else _EXIT_FAILED
    return asyncio.run(_serve(config))


if __name__ == "__main__":
    raise SystemExit(main())
