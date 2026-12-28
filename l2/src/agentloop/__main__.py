"""`python -m agentloop`: the L2 Web Server and Agent Loop on a loopback port.

Exit codes: 0 stopped by a signal, 1 it cannot listen, 2 bad config, a host that is not
loopback, or a bad command line, 130 a second signal.
"""

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import uvicorn
from starlette.responses import JSONResponse

from agentloop.config import L2Config, load_config
from agentloop.llm.client import AnthropicLLM
from agentloop.mcp.state_store import InMemoryStateStore, L3StateStore, StateStore
from agentloop.mcp.tool_gateway import ToolGateway
from agentloop.mcp.urls import origin_of
from agentloop.web.app import Services, create_app

log = logging.getLogger("agentloop")

_EXIT_CANNOT_LISTEN = 1
_EXIT_BAD_CONFIG = 2
_EXIT_FORCED = 130  # a second signal
_SIGNALS = (signal.SIGINT, signal.SIGTERM)

# How long serving waits for the MCP servers and the recovery of runs, which go on after it.
_START_SECONDS = 5.0
# From the first signal: the process is gone by _STOP_SECONDS, whatever hangs. Within that,
# requests under way have _DRAIN_SECONDS to end, and the runs then _RUNS_SECONDS to stop, which
# leaves some time to close the connections, up to _CLOSE_SECONDS.
_STOP_SECONDS = 10.0
_CLOSE_SECONDS = 8.0
_DRAIN_SECONDS = 2
_RUNS_SECONDS = 3.0


class _Shutdown:
    """The one deadline of all that is done to stop."""

    def __init__(self):
        self._begun: float | None = None
        self._watchdog = threading.Timer(_STOP_SECONDS, self._give_up)
        self._watchdog.daemon = True

    def begin(self) -> None:
        if self._begun is None:
            self._begun = time.monotonic()
            self._watchdog.start()

    def left(self) -> float:
        """The seconds until everything should be closed."""
        self.begin()
        return max(0.0, self._begun + _CLOSE_SECONDS - time.monotonic())

    def done(self) -> None:
        self._watchdog.cancel()

    def _give_up(self) -> None:
        """Nothing is lost: what is stored is as after any end of the process."""
        log.warning("while stopping: not everything ended within %g s", _STOP_SECONDS)
        os._exit(0)


class _Server(uvicorn.Server):
    """The first signal stops serving, the second ends the process at once.

    uvicorn's own handler raises the signal again once it has stopped, which would end the
    process before the services are shut down, and with another exit code. sse-starlette ends
    the open event streams when it sees should_exit.
    """

    def __init__(self, app, shutdown: _Shutdown):
        super().__init__(uvicorn.Config(
            self._answering(app), log_config=None, access_log=False, lifespan="off", ws="none",
            timeout_graceful_shutdown=_DRAIN_SECONDS))
        self._deadline = shutdown

    def handle_exit(self, sig, frame) -> None:
        if self.should_exit:
            os._exit(_EXIT_FORCED)
        self.should_exit = True
        self._deadline.begin()

    def _answering(self, app):
        """app, whose requests get an answer when uvicorn cancels them at the end of the
        drain. It would log each as a failure of the app, with a traceback."""
        async def answering(scope, receive, send):
            begun = False

            async def sending(message):
                nonlocal begun
                begun = True
                await send(message)

            try:
                await app(scope, receive, sending)
            except asyncio.CancelledError:
                if not self.should_exit:
                    raise
                if not begun:
                    await JSONResponse({"detail": "L2 is stopping"}, 503)(scope, receive, send)

        return answering


@contextlib.contextmanager
def _signals_to(server: _Server, stopping: asyncio.Event):
    """For the time in which uvicorn has not taken the signals over, or not any more."""
    loop = asyncio.get_running_loop()

    def handle(sig, frame) -> None:
        server.handle_exit(sig, frame)
        loop.call_soon_threadsafe(stopping.set)

    previous = {sig: signal.signal(sig, handle) for sig in _SIGNALS}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _listen(host: str, port: int) -> socket.socket:
    """Taken before anything else is done: another L2 on this port may be at work on the runs
    that this one would recover."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    # proto must be named for asyncio to set TCP_NODELAY on accepted connections.
    sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    try:
        if os.name == "posix":  # elsewhere it would let two listen at once
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(2048)  # who connects now is served once L2 has started
    except OSError:
        sock.close()
        raise
    return sock


def _state_store(config: L2Config) -> StateStore:
    if config.state_store.type == "memory":
        log.warning("state_store.type is memory: everything is lost when L2 stops")
        return InMemoryStateStore()
    return L3StateStore(config.state_store.url)


async def _start(services: Services) -> None:
    """Neither has to work out: a server is listed again when it is needed, and the runs are
    recovered once the state store is there."""
    await services.tools.connect()
    await services.runs.recover()


async def _wait_for(tasks: list[asyncio.Task], timeout: float) -> None:
    """Until one of them is done, or the time is up."""
    await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)


async def _end(what: str, part: Callable[[], Awaitable[None]], seconds: float) -> None:
    """Do part, for so long at most. That it hangs or fails keeps nothing else up."""
    task = asyncio.ensure_future(part())
    await asyncio.wait([task], timeout=seconds)
    if not task.done():
        log.warning("while stopping: %s did not end in %.1f s", what, seconds)
        task.cancel()
    elif not task.cancelled() and (error := task.exception()):
        log.warning("while stopping: %s: %r", what, error)


async def _close(services: Services, shutdown: _Shutdown) -> None:
    """Stop the runs where they are, for the next start to recover, and close what is open."""
    await _end("the runs", services.shutdown, min(_RUNS_SECONDS, shutdown.left()))
    left = shutdown.left()
    await asyncio.gather(
        _end("the MCP connections", services.tools.aclose, left),
        _end("the state store's connection", services.store.aclose, left),
        _end("the model's client", services.llm.aclose, left))


async def _serve(config: L2Config, sock: socket.socket, shutdown: _Shutdown) -> int:
    services = Services.assemble(
        config, store=_state_store(config), tools=ToolGateway(config.mcp_servers),
        llm=AnthropicLLM(config.llm))
    server = _Server(create_app(services), shutdown)
    stopping = asyncio.Event()
    with _signals_to(server, stopping):
        store = config.state_store
        log.info("starting: connecting to %s; state store %s",
                 ", ".join(config.mcp_servers) or "no MCP server",
                 "in memory" if store.type == "memory" else f"at {origin_of(store.url)}")
        starting = asyncio.create_task(_start(services))
        stop = asyncio.create_task(stopping.wait())
        try:
            await _wait_for([starting, stop], _START_SECONDS)
            if not server.should_exit:
                log.info("serving on port %d of %s", config.listen.port, config.listen.host)
                await server.serve(sockets=[sock])
            return 0
        finally:
            for task in (starting, stop):
                task.cancel()
            await asyncio.wait([starting, stop], timeout=min(_RUNS_SECONDS, shutdown.left()))
            if starting.done() and not starting.cancelled() and (error := starting.exception()):
                log.error("the start did not work out: %r", error)
            await _close(services, shutdown)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "httpx2", "mcp"):  # or a line for every call to L3 and to Claude
        logging.getLogger(name).setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="python -m agentloop",
                                     description="L2 Web Server and Agent Loop")
    parser.add_argument("--config", type=Path, default=Path("l2.yaml"))
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as error:
        print(f"agentloop: invalid config: {error}", file=sys.stderr)
        return _EXIT_BAD_CONFIG
    try:
        sock = _listen(config.listen.host, config.listen.port)
    except OSError as error:
        print(f"agentloop: cannot listen on {config.listen.host}:{config.listen.port}: {error}",
              file=sys.stderr)
        return _EXIT_CANNOT_LISTEN
    shutdown = _Shutdown()
    try:
        with sock:
            return asyncio.run(_serve(config, sock, shutdown))
    finally:
        shutdown.done()


if __name__ == "__main__":
    raise SystemExit(main())
