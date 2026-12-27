import pytest

from ctxstore.manager import StorageManager


@pytest.fixture
def store(tmp_path):
    sm = StorageManager(tmp_path / "storage", embedding_dim=4)
    yield sm
    sm.close()


@pytest.fixture
def store_factory(tmp_path):
    """Builds further clients on the same root as `store`."""
    made = []

    def make():
        made.append(StorageManager(tmp_path / "storage", embedding_dim=4))
        return made[-1]

    yield make
    for sm in made:
        sm.close()
