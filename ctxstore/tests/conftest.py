import pytest

from ctxstore.manager import StorageManager


@pytest.fixture
def store(tmp_path):
    sm = StorageManager(tmp_path / "storage", embedding_dim=4)
    yield sm
    sm.close()
