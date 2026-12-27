"""Settings shared by the server, the worker and the CLI, read from server.yaml."""

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
_DATABASE_TYPES = ("sqlite", "postgres")


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmbeddingConfig(_Section):
    provider: Literal["ollama", "hash"] = "ollama"
    model: str = "bge-m3"
    dim: int = Field(1024, ge=1)
    url: str = "http://127.0.0.1:11434"


class ModulesConfig(_Section):
    code: bool = True
    docs: bool = True
    db: bool = True
    memory: bool = True
    state: bool = True

    def enabled(self, module: str) -> bool:
        """A module without a switch here is always on."""
        return getattr(self, module, True)


class RepoConfig(_Section):
    name: str
    path: Path
    languages: list[str] = ["python"]
    branch: str | None = None
    editable: bool = False


class DocsConfig(_Section):
    collection: str
    path: Path


class DatabaseConfig(_Section):
    name: str
    type: str
    dsn_env: str  # the environment variable that holds the connection string
    schemas: list[str] | None = None

    @field_validator("name")
    @classmethod
    def _fits_a_uri(cls, value: str) -> str:
        if not re.fullmatch(r"[\w.\-]+", value) or not value.strip("."):
            raise ValueError("database name: letters, digits, '_', '-' and '.' only, and not all dots")
        return value

    @field_validator("type")
    @classmethod
    def _supported(cls, value: str) -> str:
        if value not in _DATABASE_TYPES:
            raise ValueError(
                f"不支援的資料庫類型 {value!r}，本版只支援 {'、'.join(_DATABASE_TYPES)}；"
                "其他類型（MySQL／Mongo／ES／Neo4j）要等後續計畫")
        return value


class BudgetConfig(_Section):
    max_tokens: int = Field(4000, ge=1)


class ServerConfig(_Section):
    host: str = "127.0.0.1"
    port: int = Field(8600, ge=1, le=65535)
    storage_url: str = "http://127.0.0.1:8650/v1"
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    modules: ModulesConfig = Field(default_factory=ModulesConfig)
    repos: list[RepoConfig] = []
    docs: list[DocsConfig] = []
    databases: list[DatabaseConfig] = []
    allowed_roots: list[Path] = []
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    tool_timeout_seconds: float = Field(30, gt=0, allow_inf_nan=False)

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, host: str) -> str:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"host must be a loopback address {_LOOPBACK_HOSTS}, not {host!r}")
        return host


def load_config(path: Path) -> ServerConfig:
    """Load a server.yaml. Relative paths in it are relative to the file's directory, and
    come out absolute."""
    path = Path(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    config = ServerConfig.model_validate({} if data is None else data)
    base = path.resolve().parent
    for source in (*config.repos, *config.docs):
        source.path = base / source.path
    config.allowed_roots = [base / root for root in config.allowed_roots]
    return config


def why_invalid(error: Exception) -> str:
    """Why load_config failed, without the values in the file, which may be secrets put
    there by mistake."""
    if not isinstance(error, ValidationError):
        return f"{type(error).__name__}: {error}"
    return "; ".join(f"{'.'.join(map(str, detail['loc']))}: {detail['msg']}"
                     for detail in error.errors())
