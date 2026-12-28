"""The StateStore contract of test_state_store.py, against L3's real tools on a real L4.

Its tests use fixed ids, so each has a storage of its own: L4 and L3 are the real apps, but
served in this process, which takes a fraction of the time of starting programs.
"""

import asyncio
import contextlib
import socket
import threading
import time

import pytest
import uvicorn

pytest.importorskip("agentknow")
pytest.importorskip("ctxstore")

import test_state_store as contract
from agentknow.adapters.mcp import build_app
from agentknow.app.pipeline import Ctx
from agentknow.config import ServerConfig
from agentknow.core.embed import make_embedder
from agentknow.modules.db.adapters import make_adapters
from agentknow.tools import build_registry
from agentloop.mcp.state_store import _MAX_REQUEST, L3StateStore, StateError
from ctxstore.config import StorageConfig
from ctxstore.executor import Executor
from ctxstore.http import create_app
from ctxstore.manager import StorageManager
from ctxstore.registry import MethodRegistry
from ctxstore_client import AsyncStorageClient

pytestmark = pytest.mark.integration

WAIT = 15


@contextlib.contextmanager
def _served(make_app, lifespan):
    """make_app(port) on a thread: yields the port. make_app may be an async context."""
    sock = socket.socket(proto=socket.IPPROTO_TCP)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    port, servers = sock.getsockname()[1], []

    async def serve():
        async with make_app(port) as app:
            servers.append(uvicorn.Server(uvicorn.Config(
                app, log_config=None, access_log=False, lifespan=lifespan, ws="none",
                timeout_graceful_shutdown=WAIT)))
            await servers[0].serve(sockets=[sock])

    thread = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    thread.start()
    deadline = time.monotonic() + WAIT
    while not (servers and servers[0].started):
        assert thread.is_alive() and time.monotonic() < deadline, "it did not start"
        time.sleep(0.005)
    yield port
    servers[0].should_exit = True
    thread.join(WAIT)
    assert not thread.is_alive()
    sock.close()


@pytest.fixture
def state_url(tmp_path):
    manager = StorageManager(tmp_path / "storage", embedding_dim=4)
    executor = Executor(manager, MethodRegistry.from_manager())
    executor.start()

    @contextlib.asynccontextmanager
    async def l4(port):
        yield create_app(executor, StorageConfig(
            root=tmp_path / "storage", embedding_dim=4, port=port))

    with _served(l4, "off") as l4_port:
        config = ServerConfig(storage_url=f"http://127.0.0.1:{l4_port}/v1",
                              embedding={"provider": "hash", "dim": 4})

        @contextlib.asynccontextmanager
        async def l3(port):
            async with AsyncStorageClient(config.storage_url, embedding_dim=4) as storage:
                ctx = Ctx(request_id="", storage=storage, config=config,
                          embedder=make_embedder(config), db=make_adapters(config))
                yield build_app(build_registry(config), lambda: ctx)

        with _served(l3, "on") as l3_port:
            yield f"http://127.0.0.1:{l3_port}/state-mcp"
    executor.stop()
    manager.close()


@pytest.fixture
async def store(state_url):
    store = L3StateStore(state_url)
    yield store
    await store.aclose()


# Every test there that takes only a store runs here, on this module's.
_ON_A_STORE = {
    name: test for name, test in vars(contract).items()
    if name.startswith("test_") and "store" in test.__code__.co_varnames[
        :test.__code__.co_argcount]}
globals().update(_ON_A_STORE)


def test_the_contract_is_here():
    """The selection above finds the tests: an empty one would pass unseen."""
    assert len(_ON_A_STORE) >= 23
    assert {"test_commit_idempotent_and_seq", "test_checkpoint_bytes_roundtrip",
            "test_memory_write_and_list"} <= _ON_A_STORE.keys()


# -- sizes (L3 takes 24 MiB a request, L4 32 MB)

@pytest.mark.parametrize("size", [11 * 2**20, _MAX_REQUEST * 3 // 4 - 2048])
async def test_a_large_checkpoint_comes_back_whole(store, size):
    """The second is the largest that fits L3's limit in base64: L4 has to take it too."""
    _, rid = await contract._run(store)
    block = bytes(range(256)) * 4099
    payload = (block * (size // len(block) + 1))[:size]
    seqs = await store.commit("big", rid, run_fields={"status": "paused"}, events=contract.EV,
                              checkpoint=contract._checkpoint("1", payload=payload))
    assert seqs == [1]
    found = await store.checkpoint_get("t")
    assert len(found["checkpoint"]) == size and found["checkpoint"] == payload
    assert (await store.run_get(rid))["status"] == "paused"


async def test_a_large_write_comes_back_whole(store):
    _, rid = await contract._run(store)
    value = b"\x00\xffw" * (4 * 2**20)
    await store.commit("a", rid, checkpoint=contract._checkpoint("1"),
                       writes=[contract._write(0, value)])
    [write] = (await store.checkpoint_get("t"))["pending_writes"]
    assert write["value"] == value


async def test_what_is_over_the_limit_is_refused_as_that(store):
    _, rid = await contract._run(store)
    with pytest.raises(StateError) as caught:
        await store.commit("big", rid, events=contract.EV,
                           checkpoint=contract._checkpoint("1", payload=contract.TOO_BIG))
    assert caught.value.code == "TOO_LARGE"
    assert await store.events_read(rid, 0) == []
    assert await store.commit("next", rid, events=contract.EV) == [1]  # and it goes on
