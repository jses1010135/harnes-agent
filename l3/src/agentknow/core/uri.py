"""The URIs that name everything that can be searched or read (D5)."""

from typing import Literal, NamedTuple

from agentknow.app.errors import ToolError

_MODULES = {"code": "code", "doc": "docs", "db": "db", "mem": "memory"}  # scheme -> module
ROOTS = [f"{scheme}://" for scheme in _MODULES]


class Uri(NamedTuple):
    scheme: Literal["code", "doc", "db", "mem"]
    path: str
    fragment: str | None


def parse_uri(s: str) -> Uri:
    scheme, separator, rest = s.partition("://")
    path, hash_, fragment = rest.partition("#")
    if not separator or scheme not in _MODULES or not path:
        raise ToolError(
            "INVALID_ARGUMENT", f"not a URI: {s[:200]!r}",
            f"URI 要以 {'、'.join(ROOTS)} 開頭，後面接路徑")
    return Uri(scheme, path, fragment if hash_ else None)


def module_of(uri: str) -> str:
    return _MODULES[parse_uri(uri).scheme]
