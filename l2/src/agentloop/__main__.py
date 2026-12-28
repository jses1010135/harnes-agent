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
from pathlib import Path

import uvicorn

from agentloop.config import L2Config, load_config
from agentloop.llm.client import AnthropicLLM
from agentloop.mcp.state_store import InMemoryStateStore, L3StateStore, StateStore
from agentloop.mcp.tool_gateway import ToolGateway
from agentloop.web.app import Services, create_app

log = logging.getLogger("agentloop")

_EXIT_CANNOT_LISTEN = 1
_EXIT_BAD_CONFIG = 2
_EXIT_FORCED = 130  # a second signal
_SIGNALS = (signal.SIGINT, signal.SIGTERM)

# How long serving waits for the MCP servers and the recovery of runs, which go on after it.
_START_SECONDS = 5.0
# How long, once stopping, for requests to end, and then for each part to close.
_DRAIN_SECONDS = 2
_CLOSE_SECONDS = 3.0


class _Server(uvicorn.Server):
    """The first signal stops serving, the second ends the process at once.

    uvicorn's own handler raises the signal again once it has stopped, which would end the
    process before the services are shut down, and with another exit code. sse-starlette ends
    the open event streams when it sees should_exit.
    """

    def handle_exit(self, sig, frame) -> None:
        if self.should_exit:
            os._exit(_EXIT_FORCED)
        self.should_exit = True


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


async def _close(services: Services) -> None:
    """Stop the runs where they are, for the next start to recover, and close what is open.
    One part that hangs or fails does not keep the others, or the process, up."""
    for part in (services.shutdown, services.tools.aclose, services.store.aclose,
                 services.llm.aclose):
        try:
            async with asyncio.timeout(_CLOSE_SECONDS):
                await part()
        except Exception as error:
            log.warning("while stopping: %r", error)


async def _serve(config: L2Config, sock: socket.socket) -> int:
    services = Services.assemble(
        config, store=_state_store(config), tools=ToolGateway(config.mcp_servers),
        llm=AnthropicLLM(config.llm))
    server = _Server(uvicorn.Config(
        create_app(services), log_config=None, access_log=False, lifespan="off", ws="none",
        timeout_graceful_shutdown=_DRAIN_SECONDS))
    stopping = asyncio.Event()
    with _signals_to(server, stopping):
        log.info("starting: connecting to %s", ", ".join(config.mcp_servers) or "no MCP server")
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
            [started, _] = await asyncio.gather(starting, stop, return_exceptions=True)
            if isinstance(started, Exception):
                log.error("the start did not work out: %r", started)
            await _close(services)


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
    with sock:
        return asyncio.run(_serve(config, sock))


if __name__ == "__main__":
    raise SystemExit(main())
