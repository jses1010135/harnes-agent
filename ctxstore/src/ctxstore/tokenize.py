"""The one tokenizer used for both indexing and querying (plan D3)."""

import logging
import re
import warnings
from pathlib import Path

with warnings.catch_warnings():
    # jieba 0.42.1 has invalid escape sequences, which Python 3.13 reports when compiling it.
    warnings.simplefilter("ignore", SyntaxWarning)
    import jieba

jieba.setLogLevel(logging.WARNING)

_IDENTIFIER = re.compile(r"[A-Za-z0-9_]+")
# "_" runs, aB / 1B boundaries, and the end of an acronym (HTTPServer -> HTTP, Server).
_BOUNDARY = re.compile(r"_+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_HAS_WORD = re.compile(r"[^\W_]")  # a letter or digit; punctuation alone is not a term


_CHINESE_WORD = re.compile(r"[\u3400-\u9fff]{2,}")


def make_tokenizer(dictionary: Path | None = None) -> jieba.Tokenizer:
    """jieba's shared default tokenizer, or one of its own for a custom dictionary."""
    return jieba.dt if dictionary is None else jieba.Tokenizer(dictionary=str(dictionary))


def _jieba_terms(text: str, tokenizer: jieba.Tokenizer) -> list[str]:
    """jieba's words. A word it only guessed (not in its dictionary, common in Traditional
    Chinese) depends on the surrounding text, so its characters are added as well."""
    terms = []
    for word in tokenizer.cut_for_search(text):
        terms.append(word)
        if _CHINESE_WORD.fullmatch(word) and not tokenizer.FREQ.get(word):
            terms += word
    return terms


def tokenize(text: str, tokenizer: jieba.Tokenizer = jieba.dt) -> str:
    """Lower-case, space-separated terms: jieba's words plus the parts of identifiers."""
    terms = _jieba_terms(text, tokenizer)
    for name in _IDENTIFIER.findall(text):
        parts = [part for part in _BOUNDARY.split(name) if part]
        if len(parts) > 1:
            terms += [*parts, name]
    return " ".join(term.lower() for term in terms if _HAS_WORD.search(term))


def fts_query(text: str, tokenizer: jieba.Tokenizer = jieba.dt) -> str | None:
    """An FTS5 MATCH expression that ORs the terms of `text`, or None if it has none."""
    terms = dict.fromkeys(tokenize(text, tokenizer).split())
    if not terms:
        return None
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
