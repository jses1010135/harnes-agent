import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from ctxstore.registry import MethodRegistry
from ctxstore_client.codec import (
    VECTOR_ARGS,
    VECTOR_RESULTS,
    decode,
    encode,
    encode_args,
    encode_result,
)
from ctxstore_client.methods import METHODS


def wire(value):
    return decode(json.loads(json.dumps(encode(value))))


def test_codec_roundtrip():
    v = {"b": "中\r\n".encode() + b"\x00", "embedding": [0.5] * 1024, "t": (1, 2)}
    out = decode(json.loads(json.dumps(encode_args("search_vector", v))))
    assert out == {"b": v["b"], "embedding": [0.5] * 1024, "t": [1, 2]}


def test_wire_forms():
    out = encode_args("replace_chunks", {"b": b"ab", "chunks": [{"embedding": (1, 0)}]})
    assert out["b"] == {"$b64": "YWI="}
    assert out["chunks"][0]["embedding"] == {"$f32": "AACAPwAAAAA="}
    assert decode(out)["chunks"][0]["embedding"] == [1.0, 0.0]
    assert type(decode({"$f32": "AACAPw=="})) is list


@pytest.mark.parametrize("method, args, packed", [
    ("search_vector", {"embedding": [1, 0]}, lambda out: out["embedding"]),
    ("replace_chunks", {"chunks": [{"text": "a"}, {"embedding": [1, 0]}]},
     lambda out: out["chunks"][1]["embedding"]),
    ("save_fact", {"fact": {"embedding": [1, 0]}}, lambda out: out["fact"]["embedding"]),
])
def test_vectors_are_packed_at_known_positions(method, args, packed):
    assert packed(encode_args(method, args)) == {"$f32": "AACAPwAAAAA="}


@pytest.mark.parametrize("method, args", [
    ("save_json", {"name": "n", "data": {"embedding": [123456789]}}),
    ("save_message", {"session_id": "s", "role": "user", "content": "x",
                      "metadata": {"embedding": [0.1, 0.2]}}),
    ("search_vector", {"filters": {"embedding": [1, 0]}}),
    ("save_fact", {"fact": {"entities": [{"embedding": [1, 0]}]}}),
    ("no_such_method", {"embedding": [1, 0]}),
])
def test_embedding_keys_elsewhere_round_trip_unchanged(method, args):
    # As float32, 123456789 would come back as 123456792, and 0.1 as 0.10000000149.
    assert encode_args(method, args) == args
    assert wire(args) == args
    assert encode_result(method, args) == args


def test_vector_positions_name_real_methods_and_arguments():
    schemas = {d["name"]: d["schema"] for d in MethodRegistry.from_manager().describe()}
    for table in (VECTOR_ARGS, VECTOR_RESULTS):
        assert set(table) <= set(METHODS)
    for name, paths in VECTOR_ARGS.items():
        for path in paths:
            assert path[0] in schemas[name]["properties"]


@pytest.mark.parametrize("value", [None, "x", ["a"], [True], [1e40], [10**400]])
def test_other_embedding_values_are_left_as_they_are(value):
    assert encode_args("search_vector", {"embedding": value}) == {"embedding": value}


class FakeArray:
    """Like a numpy array or scalar: only tolist()."""

    def __init__(self, value):
        self.value = value

    def tolist(self):
        return self.value


def test_more_python_values():
    out = wire({
        "p": Path("a") / "b.txt", "w": PureWindowsPath("C:/x/y"), "q": PurePosixPath("/x"),
        "d": date(2026, 1, 2), "m": memoryview(b"ab"), "ba": bytearray(b"cd"),
        "arr": FakeArray([1, [2, 3]]), "scalar": FakeArray(1.5),
    })
    assert out == {
        "p": str(Path("a") / "b.txt"), "w": "C:\\x\\y", "q": "/x", "d": "2026-01-02",
        "m": b"ab", "ba": b"cd", "arr": [1, [2, 3]], "scalar": 1.5,
    }
    assert type(out["m"]) is bytes


def test_array_like_vector_is_packed():
    out = encode_args("search_vector", {"embedding": FakeArray([1.0, 0.0])})
    assert out["embedding"] == {"$f32": "AACAPwAAAAA="}


def test_datetime_becomes_utc_text():
    taipei = timezone(timedelta(hours=8))
    assert encode([datetime(2026, 1, 2, 8, 0, 0, 5000, tzinfo=taipei)]) == [
        "2026-01-02T00:00:00.005Z"]
    assert encode(datetime(2026, 1, 2)) == "2026-01-02T00:00:00.000Z"


def test_only_exact_markers_are_decoded():
    for value in ({"$b64": "YQ==", "other": 1}, {"$f32": 1}):
        assert decode(value) == value


@pytest.mark.parametrize("value", [{"$b64": "!!"}, {"$f32": "YQ=="}])
def test_bad_payload_is_value_error(value):
    with pytest.raises(ValueError):
        decode(value)


def test_non_string_keys_are_refused():
    with pytest.raises(ValueError):
        encode({"m": {1: 2}})
