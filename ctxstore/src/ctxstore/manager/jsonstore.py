"""Small named JSON documents under <root>/json."""

import json
import os
import re
import tempfile
import time
from pathlib import Path

from ctxstore.manager.messages import to_json
from ctxstore.registry import method

_NAME = re.compile(r"[A-Za-z0-9_-]+")

# os.umask can only be read by setting it; do that once, at import, before any threads use it.
_UMASK = os.umask(0)
os.umask(_UMASK)

_REPLACE_RETRIES = 5


def _replace(source: str, target: Path) -> None:
    """os.replace, waiting out Windows readers that briefly hold the target open."""
    for _ in range(_REPLACE_RETRIES):
        try:
            return os.replace(source, target)
        except PermissionError:
            time.sleep(0.05)
    os.replace(source, target)


class JsonStoreMixin:
    def _json_path(self, name: str) -> Path:
        if not _NAME.fullmatch(name):
            raise ValueError(f"invalid JSON name: {name!r}")
        return self.root / "json" / f"{name}.json"

    @method("idempotent", batchable=False)
    def save_json(self, name: str, data: dict | list) -> str:
        path = self._json_path(name)
        text = to_json(data)
        # A unique temp file in the same directory, then an atomic swap.
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
            os.chmod(tmp, 0o666 & ~_UMASK)  # mkstemp creates it 0600
            _replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return name

    @method("read")
    def load_json(self, name: str) -> dict | list | None:
        try:
            text = self._json_path(name).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return json.loads(text)
