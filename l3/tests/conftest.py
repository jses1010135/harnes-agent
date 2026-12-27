"""Fixtures: a real L4 Gateway on a thread, and what a tool call needs around it."""

import asyncio
import dataclasses
import os
import socket
import subprocess
import sys
import threading
import time

import pytest
import uvicorn

from agentknow.adapters.mcp import build_app
from agentknow.app.pipeline import Ctx, run_tool
from agentknow.config import DocsConfig, ServerConfig
from agentknow.core.embed import make_embedder
from agentknow.modules.db.adapters import make_adapters
from agentknow.tools import build_registry
from agentknow.worker import HANDLERS, run_worker
from ctxstore.config import StorageConfig
from ctxstore.executor import Executor
from ctxstore.http import create_app
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry
from ctxstore_client import AsyncStorageClient
from samples import SRC, UTIL

WAIT = 10


def _listen(port: int) -> socket.socket:
    """A listening loopback socket; port 0 picks a free one."""
    for attempt in range(20):
        # proto must be named for asyncio to set TCP_NODELAY on accepted connections.
        sock = socket.socket(proto=socket.IPPROTO_TCP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            sock.close()
            if attempt == 19:
                raise
            time.sleep(0.1)
            continue
        sock.listen()  # so that a client may connect before the server is up
        return sock


class L4Server:
    """A ctxstore Gateway on `root`; stop() and start() keep the root and the port."""

    def __init__(self, root):
        self.root = root
        self.embedding_dim = 4
        self.port = 0
        self._running = None
        self.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        assert self._running is None, "already started"
        sock = _listen(self.port)
        self.port = sock.getsockname()[1]
        manager = StorageManager(self.root, embedding_dim=self.embedding_dim)
        executor = Executor(manager, MethodRegistry.from_manager())
        executor.start()
        config = StorageConfig(root=self.root, embedding_dim=self.embedding_dim, port=self.port)
        server = uvicorn.Server(uvicorn.Config(
            create_app(executor, config), log_config=None, access_log=False,
            lifespan="off", ws="none", timeout_graceful_shutdown=WAIT))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        self._running = (server, thread, sock, executor, manager)

    def stop(self) -> None:
        if self._running is None:
            return
        server, thread, sock, executor, manager = self._running
        self._running = None
        server.should_exit = True
        thread.join(WAIT + 5)  # longer than uvicorn's graceful shutdown may take
        assert not thread.is_alive()
        sock.close()
        executor.stop()
        manager.close()


@pytest.fixture
def l4(tmp_path):
    server = L4Server(tmp_path / "storage")
    yield server
    server.stop()


@pytest.fixture
def cfg(l4, tmp_path):
    return ServerConfig(
        storage_url=l4.url,
        embedding={"provider": "hash", "dim": 4},
        allowed_roots=[tmp_path],
    )


@pytest.fixture
async def ctx(cfg):
    async with AsyncStorageClient(cfg.storage_url, embedding_dim=cfg.embedding.dim) as storage:
        yield Ctx(request_id="", storage=storage, config=cfg, embedder=make_embedder(cfg),
                  db=make_adapters(cfg))


@pytest.fixture
def make_ctx(ctx):
    return lambda: ctx


@pytest.fixture
def call(cfg, make_ctx):
    registry = build_registry(cfg)

    async def call(name, /, **args):
        return await run_tool(registry, make_ctx, name, args)

    return call


class L3Server:
    """The MCP app for `registry`, served on a thread with a storage client of its own."""

    def __init__(self, registry, config):
        storage = AsyncStorageClient(config.storage_url, embedding_dim=config.embedding.dim)
        ctx = Ctx(request_id="", storage=storage, config=config, embedder=make_embedder(config),
                  db=make_adapters(config))
        self._sock = _listen(0)
        self.port = self._sock.getsockname()[1]
        self._server = uvicorn.Server(uvicorn.Config(
            build_app(registry, lambda: ctx), log_config=None, access_log=False,
            lifespan="on", ws="none", timeout_graceful_shutdown=WAIT))

        async def serve():
            async with storage:
                await self._server.serve(sockets=[self._sock])

        self._thread = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
        self._thread.start()
        deadline = time.monotonic() + WAIT
        while not self._server.started:
            assert self._thread.is_alive() and time.monotonic() < deadline, "L3 did not start"
            time.sleep(0.01)

    def url(self, endpoint: str) -> str:
        return f"http://127.0.0.1:{self.port}/{endpoint}"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(WAIT)
        assert not self._thread.is_alive()
        self._sock.close()


@pytest.fixture
def l3_server(cfg):
    """l3_server(registry) starts a server; all are stopped after the test."""
    servers = []

    def start(registry) -> L3Server:
        servers.append(L3Server(registry, cfg))
        return servers[-1]

    yield start
    for server in servers:
        server.stop()


@pytest.fixture
def l3_full_server(l3_server, cfg):
    """A server with every tool, as `python -m agentknow.server` has."""
    return l3_server(build_registry(cfg))


@pytest.fixture
def process():
    """process(*args, **env) starts python with args; whatever still runs is killed."""
    started = []

    def process(*args, **env):
        child = subprocess.Popen(
            [sys.executable, *map(str, args)], stderr=subprocess.PIPE, text=True,
            env={**os.environ, **env})
        started.append(child)
        return child

    yield process
    for child in started:
        if child.poll() is None:
            child.kill()
        child.communicate()


class _JobsInTests:
    """A storage client that sets stop once there is no job to claim, and leaves a failed
    job running, for the test to judge."""

    def __init__(self, storage, stop: asyncio.Event):
        self._storage = storage
        self._stop = stop

    def __getattr__(self, name):
        return getattr(self._storage, name)

    async def claim_job(self, *args, **kwargs):
        job = await self._storage.claim_job(*args, **kwargs)
        if job is None:
            self._stop.set()
        return job

    async def fail_job(self, *args, **kwargs):
        pass


@pytest.fixture
def run_jobs(monkeypatch):
    """run_jobs(ctx) runs a worker until no job can be claimed. What a handler raises is
    raised here, after the worker has stopped."""

    async def run(ctx) -> None:
        stop = asyncio.Event()
        raised = []

        def watched(handler):
            async def watch(job_ctx, payload):
                try:
                    await handler(job_ctx, payload)
                except Exception as error:
                    raised.append(error)
                    stop.set()
                    raise

            return watch

        drained = dataclasses.replace(ctx, storage=_JobsInTests(ctx.storage, stop))
        with monkeypatch.context() as patch:
            for kind, handler in list(HANDLERS.items()):
                patch.setitem(HANDLERS, kind, watched(handler))
            async with asyncio.timeout(60):
                await run_worker(lambda: drained, worker_id="test", stop=stop)
        if raised:
            raise raised[0]

    return run


@pytest.fixture
def cfg_with_config_docs(cfg, tmp_path):
    """cfg with a docs collection "configured" of its own, as from server.yaml."""
    (tmp_path / "configured").mkdir()
    cfg.docs = [DocsConfig(collection="configured", path=tmp_path / "configured")]
    return cfg


@pytest.fixture
def repo_factory(tmp_path):
    """repo_factory(files) writes {relative path: bytes} into a new folder under tmp_path
    (so under allowed_roots) and returns the folder."""
    count = 0

    def make(files: dict[str, bytes]):
        nonlocal count
        count += 1
        root = tmp_path / f"repo{count}"
        root.mkdir()
        for relative, data in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return root

    return make


class Repo:
    """A repo's folder: read(path) and write(path, data) of its files; repo / path too."""

    def __init__(self, root):
        self.root = root

    def __truediv__(self, relative):
        return self.root / relative

    def read(self, relative: str) -> bytes:
        return (self.root / relative).read_bytes()

    def write(self, relative: str, data: bytes) -> None:
        (self.root / relative).write_bytes(data)


@pytest.fixture
def indexed(ctx, repo_factory, run_jobs, call):
    """indexed(files, name="billing", editable=True) adds them as a repo and indexes it."""

    async def add(files, name="billing", editable=True) -> Repo:
        root = repo_factory(files)
        await call("code_add_repo", name=name, path=str(root), editable=editable)
        await run_jobs(ctx)
        return Repo(root)

    return add


@pytest.fixture
async def indexed_billing(indexed):
    return await indexed({"src/invoice.py": SRC, "src/util.py": UTIL})
