"""Small named JSON documents under <root>/json."""

import json
import os
import re
import tempfile
from pathlib import Path

from ctxstore.registry import method

_NAME = re.compile(r"[A-Za-z0-9_-]+")


class JsonStoreMixin:
    def _json_path(self, name: str) -> Path:
        if not _NAME.fullmatch(name):
            raise ValueError(f"invalid JSON name: {name!r}")
        return self.root / "json" / f"{name}.json"

    @method("idempotent", batchable=False)
    def save_json(self, name: str, data: dict | list) -> str:
        path = self._json_path(name)
        # A unique temp file in the same directory, then an atomic swap.
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False, allow_nan=False)
            os.replace(tmp, path)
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
