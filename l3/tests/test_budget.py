import json

from agentknow.app.budget import estimate_tokens, fit_list, truncate_text


def test_estimate_tokens_rounds_up():
    assert [estimate_tokens(t) for t in ("", "a", "ab", "abc")] == [0, 1, 1, 2]


def test_truncate_text_cursor():
    text = "中" * 10000
    part, nxt = truncate_text(text, 100)
    assert estimate_tokens(part) <= 100 and nxt == len(part)
    assert truncate_text(text, 100, offset=nxt)[0] == text[nxt:nxt + len(part)]


def test_truncate_text_last_part_has_no_cursor():
    assert truncate_text("abcd", 2) == ("abcd", None)
    assert truncate_text("abcdef", 2, offset=4) == ("ef", None)
    assert truncate_text("abc", 2, offset=99) == ("", None)


def test_truncate_text_always_advances():
    assert truncate_text("abcd", 0) == ("ab", 2)
    assert truncate_text("abcd", 1, offset=-3) == ("ab", 2)


def test_fit_list_keeps_what_fits():
    items = [{"t": "中" * 20}, {"t": "文" * 20}, {"t": "字" * 20}]
    two = estimate_tokens(json.dumps(items[:2], ensure_ascii=False))
    assert fit_list(items, two) == (items[:2], True)
    assert fit_list(items, two - 1) == (items[:1], True)
    assert fit_list(items, 1000) == (items, False)
    assert fit_list([], 1) == ([], False)


def test_fit_list_always_keeps_the_first_item():
    items = [{"t": "中" * 20}, {"t": "文" * 20}]
    assert fit_list(items, 1) == (items[:1], True)
    assert fit_list(items[:1], 1) == (items[:1], False)
