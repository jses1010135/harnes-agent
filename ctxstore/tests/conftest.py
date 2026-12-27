import pytest

from ctxstore.local import LocalStorageClient
from ctxstore.manager import StorageManager

_CLIENTS = {"manager": StorageManager, "local": LocalStorageClient}


@pytest.fixture(params=list(_CLIENTS))
def store(request, tmp_path):
    client = _CLIENTS[request.param](tmp_path / "storage", embedding_dim=4)
    yield client
    client.close()


@pytest.fixture
def store_factory(store, tmp_path):
    """Builds further clients on the same root as `store`."""
    made = []

    def make():
        # The root is locked, so there can be only one local client; its write lock serialises.
        if isinstance(store, LocalStorageClient):
            return store
        made.append(StorageManager(tmp_path / "storage", embedding_dim=4))
        return made[-1]

    yield make
    for sm in made:
        sm.close()
