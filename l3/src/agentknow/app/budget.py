"""Keeping a tool's result within its token budget (D4)."""

import json
import math

_CHARS_PER_TOKEN = 2


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / _CHARS_PER_TOKEN)


def truncate_text(text: str, max_tokens: int, offset: int = 0) -> tuple[str, int | None]:
    """(the part of text from offset that fits, the next offset or None at the end).

    A part is never empty while text remains, so that following the offsets always ends.
    """
    offset = max(offset, 0)
    end = offset + max(max_tokens, 1) * _CHARS_PER_TOKEN
    return text[offset:end], end if end < len(text) else None


def fit_list(items: list[dict], max_tokens: int) -> tuple[list[dict], bool]:
    """(the leading items whose JSON fits, whether any were left out).

    The first item is kept even when it alone is too big, so that a cursor always advances.
    """
    limit = max_tokens * _CHARS_PER_TOKEN
    size = len("[]")
    for count, item in enumerate(items):
        size += len(json.dumps(item, ensure_ascii=False)) + (len(", ") if count else 0)
        if size > limit and count:
            return items[:count], True
    return list(items), False
