"""How values travel between clients and the Gateway as JSON (spec 3.3).

bytes are {"$b64": ...}; a list of numbers under the key "embedding" is {"$f32": ...}
(little-endian float32); datetimes are ISO 8601 UTC text.
"""

import base64
import struct
from datetime import datetime, timezone

_BYTES, _FLOATS = "$b64", "$f32"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _pack_floats(value) -> dict | None:
    """The {"$f32": ...} form, or None if value is not an array of float32-sized numbers."""
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(x, (int, float)) and not isinstance(x, bool) for x in value
    ):
        return None
    try:
        return {_FLOATS: _b64(struct.pack(f"<{len(value)}f", *value))}
    except (OverflowError, struct.error):
        return None  # left as numbers, for the receiver to reject


def encode(obj):
    """obj with everything JSON lacks replaced. Naive datetimes are taken to be UTC."""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            # JSON would silently turn other keys into strings.
            if not isinstance(key, str):
                raise ValueError(f"object keys must be strings, not {key!r}")
            packed = _pack_floats(value) if key == "embedding" else None
            out[key] = encode(value) if packed is None else packed
        return out
    if isinstance(obj, (list, tuple)):
        return [encode(value) for value in obj]
    if isinstance(obj, (bytes, bytearray)):
        return {_BYTES: _b64(obj)}
    if isinstance(obj, datetime):
        if obj.tzinfo is not None:
            obj = obj.astimezone(timezone.utc)
        return obj.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"
    return obj


def decode(obj):
    """The reverse of encode for bytes and vectors; a vector comes back as a list."""
    if isinstance(obj, list):
        return [decode(value) for value in obj]
    if not isinstance(obj, dict):
        return obj
    if len(obj) == 1:
        [(key, value)] = obj.items()
        if key in (_BYTES, _FLOATS) and isinstance(value, str):
            data = base64.b64decode(value, validate=True)
            if key == _BYTES:
                return data
            if len(data) % 4:
                raise ValueError("$f32 data must be a whole number of float32 values")
            return list(struct.unpack(f"<{len(data) // 4}f", data))
    return {key: decode(value) for key, value in obj.items()}
