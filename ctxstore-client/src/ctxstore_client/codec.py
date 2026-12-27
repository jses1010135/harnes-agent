"""How values travel between clients and the Gateway as JSON (spec 3.3).

bytes are {"$b64": ...}; a vector is {"$f32": ...} (little-endian float32), but only at the
positions VECTOR_ARGS and VECTOR_RESULTS name: anywhere else a key called "embedding" is
ordinary data and keeps its numbers exactly. Datetimes are ISO 8601 UTC text.
"""

import base64
import struct
from collections.abc import Iterable
from datetime import date, datetime, timezone
from pathlib import PurePath

_BYTES, _FLOATS = "$b64", "$f32"

# A path is a series of object keys; "*" stands for every element of a list.
VectorPath = tuple[str, ...]

# Where each method's arguments hold vectors.
VECTOR_ARGS: dict[str, tuple[VectorPath, ...]] = {
    "search_vector": (("embedding",),),
    "replace_chunks": (("chunks", "*", "embedding"),),
    "save_fact": (("fact", "embedding"),),
}
# Where results hold vectors: no method returns one today.
VECTOR_RESULTS: dict[str, tuple[VectorPath, ...]] = {}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _pack_floats(value) -> dict | None:
    """The {"$f32": ...} form, or None if value is not an array of float32-sized numbers."""
    if hasattr(value, "tolist"):
        value = value.tolist()
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(x, (int, float)) and not isinstance(x, bool) for x in value
    ):
        return None
    try:
        return {_FLOATS: _b64(struct.pack(f"<{len(value)}f", *value))}
    except (OverflowError, struct.error):
        return None  # left as numbers, for the receiver to reject


def encode_args(method: str, args):
    """A call's arguments in wire form."""
    return encode(args, VECTOR_ARGS.get(method, ()))


def encode_result(method: str, result):
    """A call's result in wire form."""
    return encode(result, VECTOR_RESULTS.get(method, ()))


def encode(obj, vectors: Iterable[VectorPath] = ()):
    """obj with everything JSON lacks replaced; vectors are packed at the given paths.

    Naive datetimes are taken to be UTC.
    """
    vectors = tuple(vectors)
    if hasattr(obj, "tolist") and not isinstance(obj, (bytes, bytearray, memoryview)):
        obj = obj.tolist()  # numpy arrays and scalars
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            # JSON would silently turn other keys into strings.
            if not isinstance(key, str):
                raise ValueError(f"object keys must be strings, not {key!r}")
            inner = tuple(path[1:] for path in vectors if path[0] == key)
            packed = _pack_floats(value) if () in inner else None
            out[key] = encode(value, (p for p in inner if p)) if packed is None else packed
        return out
    if isinstance(obj, (list, tuple)):
        inner = tuple(path[1:] for path in vectors if path[0] == "*" and len(path) > 1)
        return [encode(value, inner) for value in obj]
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return {_BYTES: _b64(bytes(obj))}
    if isinstance(obj, datetime):
        if obj.tzinfo is not None:
            obj = obj.astimezone(timezone.utc)
        return obj.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, PurePath):
        return str(obj)
    return obj


def decode(obj):
    """The reverse of encode for bytes and vectors; a vector comes back as a list.

    Unlike encode, it does not look at positions: any object that is exactly {"$f32": str}
    or {"$b64": str} decodes as data, wherever it appears.
    """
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
