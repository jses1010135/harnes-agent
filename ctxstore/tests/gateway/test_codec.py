import json
from datetime import datetime, timedelta, timezone

import pytest

from ctxstore_client.codec import decode, encode


def wire(value):
    return decode(json.loads(json.dumps(encode(value))))


def test_codec_roundtrip():
    v = {"b": "中\r\n".encode() + b"\x00", "embedding": [0.5] * 1024, "t": (1, 2)}
    out = wire(v)
    assert out == {"b": v["b"], "embedding": [0.5] * 1024, "t": [1, 2]}


def test_wire_forms():
    out = encode({"b": b"ab", "chunks": [{"embedding": (1, 0)}]})
    assert out["b"] == {"$b64": "YWI="}
    assert out["chunks"][0]["embedding"] == {"$f32": "AACAPwAAAAA="}
    assert decode(out)["chunks"][0]["embedding"] == [1.0, 0.0]
    assert type(decode({"$f32": "AACAPw=="})) is list


@pytest.mark.parametrize("value", [None, "x", ["a"], [True], [1e40], [10**400]])
def test_other_embedding_values_are_left_as_they_are(value):
    assert encode({"embedding": value}) == {"embedding": value}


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
