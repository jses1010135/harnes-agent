"""L2's settings, read from l2.yaml. Every default here is the documented one."""

import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, ValidationError, field_validator)

_LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
# As a browser sends it: scheme://host[:port], in lower case, and nothing after it.
_ORIGIN = re.compile(r"([a-z][a-z0-9+.-]*)://(?:[a-z0-9._-]+|\[[0-9a-f:.]+\])(?::([1-9][0-9]{0,4}))?")
_DEFAULT_PORTS = {"http": "80", "https": "443"}  # which a browser leaves out


# The messages of the validators below do not hold the value: it may be a secret put there by
# mistake, or a URL with one in it.

def _web_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("must be a URL, http(s)://host[:port]/path; in a user name or "
                         "password, characters such as '#', '/' and '@' must be %-encoded")
    return value


Url = Annotated[str, AfterValidator(_web_url)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListenConfig(_Section):
    host: str = "127.0.0.1"
    port: int = Field(8700, ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, value: str) -> str:
        if value not in _LOOPBACK_HOSTS:
            raise ValueError(f"must be a loopback address: {', '.join(_LOOPBACK_HOSTS)}")
        return value


class LLMConfig(_Section):
    provider: Literal["anthropic"] = "anthropic"
    model: str = "claude-opus-5-6"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_tokens: int = Field(64000, ge=1)
    fallbacks: Literal["default"] | None = "default"
    compaction: bool = True


class LimitsConfig(_Section):
    steps: int = Field(50, ge=1)
    tokens: int = Field(500000, ge=1)
    time_seconds: int = Field(1800, ge=1)


class SubagentsConfig(_Section):
    max_steps: int = Field(20, ge=1)


class McpServerConfig(_Section):
    transport: Literal["streamable_http"] = "streamable_http"
    url: Url
    trusted: bool = False
    hidden_tools: list[str] = []  # a trailing "*" matches by prefix
    approval_required_tools: list[str] = []


class StateStoreConfig(_Section):
    type: Literal["l3_mcp", "memory"] = "l3_mcp"  # memory is for development
    url: Url = "http://127.0.0.1:8600/state-mcp"


def _default_mcp_servers() -> dict[str, McpServerConfig]:
    return {
        "l3": McpServerConfig(
            url="http://127.0.0.1:8600/mcp",
            trusted=True,
            hidden_tools=["memory_write", "memory_list", "state_*"],
            approval_required_tools=["code_edit"],
        )
    }


class L2Config(_Section):
    listen: ListenConfig = Field(default_factory=ListenConfig)
    allowed_origins: list[str] = []  # web pages that may use L2, besides its own origin
    llm: LLMConfig = Field(default_factory=LLMConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    max_concurrent_runs: int = Field(4, ge=0)
    subagents: SubagentsConfig = Field(default_factory=SubagentsConfig)
    mcp_servers: dict[str, McpServerConfig] = Field(default_factory=_default_mcp_servers)
    state_store: StateStoreConfig = Field(default_factory=StateStoreConfig)

    @field_validator("allowed_origins")
    @classmethod
    def _exact_origins(cls, value: list[str]) -> list[str]:
        for origin in value:
            found = _ORIGIN.fullmatch(origin)
            port = found and found[2]
            if not found or port and (int(port) > 65535 or port == _DEFAULT_PORTS.get(found[1])):
                raise ValueError(
                    "each must be an origin as a browser sends it, scheme://host[:port]: lower "
                    "case, no path, no default port, and no '*' or 'null'")
        return value

    @field_validator("mcp_servers")
    @classmethod
    def _server_names(cls, value):
        """A tool is named {server}__{tool}, and l2 is the server of L2's own."""
        for name in value:
            if name == "l2":
                raise ValueError("the MCP server name 'l2' is reserved for L2's own tools")
            if "__" in name:
                raise ValueError("an MCP server's name cannot hold '__'")
        return value

    @field_validator("mcp_servers", mode="before")
    @classmethod
    def _l3_over_its_defaults(cls, value):
        """An l3 entry names only what it changes: losing hidden_tools or
        approval_required_tools by giving a url would be silent and unsafe."""
        if isinstance(value, dict) and isinstance(value.get("l3"), dict):
            defaults = _default_mcp_servers()["l3"].model_dump()
            return {**value, "l3": {**defaults, **value["l3"]}}
        return value


def _problem(detail: dict) -> str:
    """Where and what, with only names that L2 itself gives: a key may be anything too."""
    section, *inner = detail["loc"] or ("",)
    known = L2Config.model_fields
    if section and section not in known and detail["type"] != "extra_forbidden":
        return f"<key>: {detail['msg']}"
    if inner and section == "mcp_servers":
        inner[0] = "l3" if inner[0] == "l3" else "<name>"
    if inner:
        fields = McpServerConfig if section == "mcp_servers" else known[section].annotation
        known = getattr(fields, "model_fields", known)
    what = detail["msg"]
    where = [str(section), *map(str, inner)]
    if detail["type"] == "extra_forbidden":
        where.pop()
        what = f"unknown field; known are {', '.join(known)}"
    return ": ".join(filter(None, (".".join(where), what)))


def _why_invalid(error: Exception) -> str:
    """Without anything of the file, where a secret may be in the wrong place."""
    if isinstance(error, ValidationError):
        return "; ".join(map(_problem, error.errors(include_input=False, include_url=False)))
    mark = getattr(error, "problem_mark", None)
    where = "" if mark is None else f" at line {mark.line + 1}, column {mark.column + 1}"
    return f"not valid YAML{where}"


def load_config(path: str | Path) -> L2Config:
    """Read l2.yaml. Raises ValueError for a file that is not a valid configuration."""
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        return L2Config.model_validate({} if data is None else data)
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: PyYAML's too, for a bad number
        raise ValueError(f"{path}: {_why_invalid(exc)}") from None
