"""A real Gateway for tests: one uvicorn server per session, on a free loopback port.

Each test mounts its own app (and so its own storage root) on the running server, which
keeps the tests independent without starting a server for each.
"""

import asyncio
import socket
import threading

import uvicorn

from ctxstore.config import StorageConfig
from ctxstore.executor import Executor
from ctxstore.http import create_app
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry

WAIT = 10


class LiveServer:
    def __init__(self):
        self.app = None
        # proto must be named for asyncio to set TCP_NODELAY on accepted connections; without
        # it, Nagle and delayed ACKs add 40 ms to every request.
        sock = socket.socket(proto=socket.IPPROTO_TCP)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/v1"
        config = uvicorn.Config(self._dispatch, log_config=None, lifespan="off", ws="none",
                                interface="asgi3")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True)
        sock.listen()  # so that a client may connect before the server is up
        self._thread.start()

    async def _dispatch(self, scope, receive, send):
        await self.app(scope, receive, send)

    def close(self):
        self._server.should_exit = True
        self._thread.join(WAIT)
        assert not self._thread.is_alive()


class Gateway:
    """A manager, executor and app on `server` until close()."""

    def __init__(self, server: LiveServer, root):
        self.url, self.port, self.root = server.url, server.port, root
        config = StorageConfig(root=root, embedding_dim=4, port=server.port)
        self.manager = StorageManager(root, embedding_dim=4)
        self.executor = Executor(self.manager, MethodRegistry.from_manager())
        self.executor.start()
        server.app = create_app(self.executor, config)

    def close(self):
        self.executor.stop()
        self.manager.close()


class SyncFacade:
    """An async client behind the synchronous interface, on an event loop thread of its own."""

    def __init__(self, make_client):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._client = make_client()

    def _run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(3 * WAIT)

    def __getattr__(self, name):
        method = getattr(self._client, name)
        return lambda *args, **kwargs: self._run(method(*args, **kwargs))

    def close(self):
        if self._loop.is_closed():
            return
        self._run(self._client.close())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(WAIT)
        self._loop.close()
