"""Gateway settings, read from storage.yaml."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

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
    port: int = Field(8650, ge=1, le=65535)  # not 0: the Host check needs the real port
    root: Path
    embedding_dim: int = Field(1024, ge=1)
    queue_max: int = Field(1000, ge=1)
    pool_size: int = Field(4, ge=1)
    call_timeout_seconds: float = Field(10, gt=0, allow_inf_nan=False)
    backup_timeout_seconds: float = Field(300, gt=0, allow_inf_nan=False)
    batch_max_ops: int = Field(500, ge=1)
    max_body_mb: int = Field(32, gt=0)
    requeue_stale_seconds: int = Field(600, gt=0)
    requeue_interval_seconds: int = Field(60, gt=0)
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
