"""Argument types for tools that hand their arguments to L4 as they are.

L4 refusing an argument comes out as INTERNAL (D3), so what it would refuse is refused here,
as INVALID_ARGUMENT, before it is called.
"""

import json
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


class Params(BaseModel):
    """The base of the models nested in a tool's arguments: a mistyped key is an error."""

    model_config = ConfigDict(extra="forbid")


def _check_tags(value) -> None:
    if isinstance(value, dict):
        # The wire form of bytes and vectors: L4 would not read it back as an object.
        if len(value) == 1 and any(
                key in ("$b64", "$f32") and isinstance(part, str) for key, part in value.items()):
            raise ValueError("an object whose only key is $b64 or $f32 cannot be stored")
        value = list(value.values())
    if isinstance(value, list):
        for part in value:
            _check_tags(part)


def _storable(value):
    try:
        json.dumps(value, allow_nan=False)
        _check_tags(value)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    return value


Json = Annotated[Any, AfterValidator(_storable)]
JsonObject = Annotated[dict[str, Any], AfterValidator(_storable)]

# The integers SQLite holds.
Int64 = Annotated[int, Field(ge=-(2**63), lt=2**63)]
Limit = Annotated[int, Field(ge=1, lt=2**63)]
