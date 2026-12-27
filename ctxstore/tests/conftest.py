import pytest

from ctxstore.local import LocalStorageClient
from ctxstore.manager import StorageManager
from ctxstore_client import AsyncStorageClient, StorageClient
from live_gateway import Gateway, LiveServer, SyncFacade

_IN_PROCESS = {"manager": StorageManager, "local": LocalStorageClient}


@pytest.fixture(scope="session")
def live_server():
    server = LiveServer()
    yield server
    server.close()


@pytest.fixture
def gateway(live_server, tmp_path):
    gateway = Gateway(live_server, tmp_path / "storage")
    yield gateway
    gateway.close()


def _remote(kind, gateway):
    if kind == "http":
        client = StorageClient(gateway.url)
    else:
        client = SyncFacade(lambda: AsyncStorageClient(gateway.url))
    client.root = gateway.root  # R5
    client._manager = gateway.manager  # as LocalStorageClient has
    return client


@pytest.fixture(params=[*_IN_PROCESS, "http", "async"])
def store(request, tmp_path):
    if request.param in _IN_PROCESS:
        client = _IN_PROCESS[request.param](tmp_path / "storage", embedding_dim=4)
    else:
        client = _remote(request.param, request.getfixturevalue("gateway"))
    yield client
    client.close()


@pytest.fixture
def store_factory(request, store, tmp_path):
    """Builds further clients on the same storage as `store` (R4)."""
    made = []
    kind = request.node.callspec.params["store"]

    def make():
        # The root is locked, so there can be only one local client; its write lock serialises.
        if kind == "local":
            return store
        if kind == "manager":
            made.append(StorageManager(tmp_path / "storage", embedding_dim=4))
        else:
            made.append(_remote(kind, request.getfixturevalue("gateway")))
        return made[-1]

    yield make
    for client in made:
        client.close()
