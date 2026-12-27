"""Gateway settings, read from storage.yaml."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

# YAML section -> {key inside the section: StorageConfig field}
_SECTIONS = {
    "listen": {"host": "host", "port": "port"},
    "writer": {"queue_max": "queue_max"},
    "readers": {"pool_size": "pool_size"},
    "jobs": {
        "requeue_stale_seconds": "requeue_stale_seconds",
        "requeue_interval_seconds": "requeue_interval_seconds",
    },
    "tokenizer": {"dictionary": "dictionary"},
}

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 8650
    root: Path
    embedding_dim: int = 1024
    queue_max: int = 1000
    pool_size: int = 4
    call_timeout_seconds: float = 10
    backup_timeout_seconds: float = 300
    batch_max_ops: int = 500
    max_body_mb: int = 32
    requeue_stale_seconds: int = 600
    requeue_interval_seconds: int = 60
    dictionary: Path | None = None  # jieba dictionary; None means jieba's own

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, host: str) -> str:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"listen.host must be a loopback address {_LOOPBACK_HOSTS}, not {host!r}")
        return host


def load_config(path: Path) -> StorageConfig:
    """Load a storage.yaml. Relative paths in it are relative to the file's directory."""
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for section, keys in _SECTIONS.items():
        values = data.pop(section, None)
        if values is None:
            continue
        if not isinstance(values, dict):
            raise ValueError(f"section {section!r} must be a mapping, not {values!r}")
        for key, value in values.items():
            # Unknown keys keep their dotted name so that validation rejects them.
            data[keys.get(key, f"{section}.{key}")] = value
    config = StorageConfig(**data)
    config.root = path.parent / config.root
    if config.dictionary is not None:
        config.dictionary = path.parent / config.dictionary
    return config
