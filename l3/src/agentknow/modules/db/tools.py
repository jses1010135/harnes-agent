"""db_query, the check that a statement only reads (D11), and l2 of a table."""

import json
import math
import re

from pydantic import BaseModel, Field

from agentknow.app.budget import fit_list
from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.modules import generic

# Comments and quoted text, whose content says nothing about what a statement does; then
# words and, one at a time, everything else. The two dialects differ in what hides text, so
# each has its own tokenizer. An unterminated quote or comment runs to the end.
# As both databases read it, every character outside ASCII belongs to a name, and only
# ASCII ones are blank: the patterns are re.ASCII, so \s, \w and \b are ASCII too.
_NAME_START = r"(?:[A-Za-z_]|[^\x00-\x7f])"
_TAG = r"(?:" + _NAME_START + r"(?:\w|[^\x00-\x7f])*)?"  # of a dollar quote: no $ in it
_QUOTES = r""" '[^']*(?:'|\Z) | "[^"]*(?:"|\Z) """
_WORD_AND_OTHER = (r"| (?P<word> " + _NAME_START + r"(?:[\w$]|[^\x00-\x7f])* )"
                   r" | (?P<other> . )")
_E_BODY = r"(?:\\.|''|[^'\\])*(?:'|\Z)"
# Between the parts of a continued E'' string: blanks and -- comments, with a newline
# among them. Possessive, or a run of dashes could be split in exponentially many ways.
_E_NEXT = (r"(?:[\ \t\f\v]|--[^\n\r]*+)*+[\n\r]"
           r"(?:[\ \t\n\r\f\v]|--[^\n\r]*+[\n\r])*+'")
_FLAGS = re.ASCII | re.VERBOSE | re.DOTALL
_TOKENS = {
    # [name] and `name` are quoted. A parameter such as $a$ or $a(') is one token, so the
    # quote in it opens nothing. A byte order mark that starts a token is a blank.
    "sqlite": re.compile(
        r"(?P<skip> [\s\ufeff]+ | --[^\n]* | /\*.*?(?:\*/|\Z) )"
        r"| (?P<quoted> " + _QUOTES + r" | `[^`]*(?:`|\Z) | \[[^\]]*(?:\]|\Z) )"
        r"| (?P<parameter> [$@:\#] (?:[\w$]|[^\x00-\x7f]|::)+ (?:\([^\s)]*\))? )"
        + _WORD_AND_OTHER, _FLAGS),
    # A -- comment also ends at \r, block comments nest (see _tokens), and there are E''
    # strings, continued on a later line or not, and dollar quotes.
    "postgres": re.compile(
        r"(?P<skip> \s+ | --[^\n\r]* | (?P<comment> /\* ) )"
        r"| (?P<quoted> [eE]'" + _E_BODY + r"(?:" + _E_NEXT + _E_BODY + r")* | "
        + _QUOTES + r" | \$(?P<tag>" + _TAG + r")\$.*?(?:\$(?P=tag)\$|\Z) )"
        + _WORD_AND_OTHER, _FLAGS),
}
_COMMENT_MARK = re.compile(r"/\*|\*/")
_READS = frozenset({"select", "with", "explain", "show"})
# Refused wherever they stand unquoted: a WITH, an EXPLAIN ANALYZE or a SELECT INTO writes too.
_WRITES = frozenset({
    "insert", "update", "delete", "merge", "into", "create", "drop", "alter", "truncate",
    "grant", "revoke", "attach", "detach", "pragma", "vacuum", "reindex"})


def _refuse(why: str) -> ToolError:
    return ToolError("READONLY_VIOLATION", why,
                     "只能執行一個 SELECT、WITH、EXPLAIN 或 SHOW 語句")


def _comment_end(q: str, position: int) -> int:
    """Where a block comment opened just before position ends, counting the ones inside."""
    depth = 1
    for mark in _COMMENT_MARK.finditer(q, position):
        depth += 1 if mark.group() == "/*" else -1
        if not depth:
            return mark.end()
    return len(q)


def _tokens(q: str, dialect: str):
    """(kind, text) of everything but blanks and comments."""
    pattern = _TOKENS[dialect]
    position = 0
    while token := pattern.match(q, position):
        position = token.end()
        if token.lastgroup != "skip":
            yield token.lastgroup, token.group()
        elif token.groupdict().get("comment"):
            position = _comment_end(q, position)


def check_readonly_sql(q: str, dialect: str) -> None:
    """One statement, starting with a reading keyword and naming no writing one."""
    first = None
    ended = False
    for kind, text in _tokens(q, dialect):
        if text == ";":
            ended = first is not None
            continue
        if ended:
            raise _refuse("only one statement is allowed")
        word = text.lower() if kind == "word" else None
        if first is None:
            if text == "(":
                continue
            if word not in _READS:
                raise _refuse("the statement does not only read")
            first = word
        if word in _WRITES:
            raise _refuse(f"{word} is not allowed (quote it if it is a name)")
    if first is None:
        raise _refuse("there is no statement")


# --- db_query ---

class DbQueryParams(BaseModel):
    source: str
    query: str = Field(min_length=1)
    max_rows: int = Field(100, ge=1, le=1000)


async def db_query(ctx: Ctx, params: DbQueryParams) -> dict:
    adapter = ctx.db.get(params.source)
    if adapter is None:
        raise ToolError("NOT_FOUND", f"no database: {params.source[:200]!r}",
                        "用 browse(\"db://\") 查看有哪些資料庫")
    check_readonly_sql(params.query, adapter.dialect)
    max_tokens = ctx.config.budget.max_tokens
    result = await adapter.query(params.query, params.max_rows, ctx.config.tool_timeout_seconds,
                                 max_chars=max_tokens * 2)  # as estimate_tokens counts them
    return _within_budget(result, max_tokens)


def _encoded(text: str) -> int:
    """How long text is inside a JSON string, escapes counted."""
    return len(json.dumps(text, ensure_ascii=False)) - 2


def _cut_text(text: str, limit: int) -> str:
    """A leading part of text whose JSON form fits limit characters."""
    text = text[:limit]
    while (over := _encoded(text) - limit) > 0:
        text = text[:-math.ceil(over / 6)]  # a character takes 6 at most
    return text


def _cut_row(row: list, limit: int) -> tuple[list, bool]:
    """(the row with its long values cut so that its JSON fits limit characters, whether
    any was). Short values stay whole; the long ones share what room is left."""
    if len(json.dumps([row], ensure_ascii=False)) <= limit:
        return row, False
    cells = [json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
             for v in row]
    lengths = {i: _encoded(v) for i, v in enumerate(cells) if isinstance(v, str)}
    bare = ["" if isinstance(v, str) else v for v in cells]
    room = limit - len(json.dumps([bare], ensure_ascii=False))
    cut = False
    for done, i in enumerate(sorted(lengths, key=lengths.get)):
        share = max(room // (len(lengths) - done), 0)
        if lengths[i] > share:
            cells[i], cut = _cut_text(cells[i], share), True
        room -= _encoded(cells[i])
    return cells, cut


def _within_budget(result: dict, max_tokens: int) -> dict:
    """Cut long values to the budget, then leave out the rows that do not fit it."""
    cut_rows = [_cut_row(row, max_tokens * 2) for row in result["rows"]]
    rows, dropped = fit_list([row for row, _ in cut_rows], max_tokens)
    return {"columns": result["columns"], "rows": rows,
            "truncated": result["truncated"] or dropped
            or any(cut for _, cut in cut_rows[:len(rows)])}


# --- l2 of a table ---

_PLAIN_NAME = re.compile(r"[a-z_][a-z0-9_]*")
_RESERVED = frozenset("""
all and any array as asc between by case check column constraint create cross current_date
current_time default desc distinct do else end except exists false fetch for foreign from full
group having in index inner intersect into is join leading left like limit natural not null
offset on only or order outer primary references right select session_user set some table then
to trailing true union unique user using values when where window with
""".split())


def _quoted(name: str) -> str:
    if _PLAIN_NAME.fullmatch(name) and name not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


async def db_read_l2(ctx: Ctx, item: dict) -> str:
    """A table's columns and a query to start from; a database's tables."""
    text = item["l1"] or item["l0"] or ""
    metadata = item["metadata"]
    if not metadata.get("columns"):
        return text
    columns = ", ".join(map(_quoted, metadata["columns"][:5]))
    table = f"{_quoted(metadata['schema'])}.{_quoted(metadata['table'])}"
    return f"{text}\n\n範例查詢：\nSELECT {columns} FROM {table} LIMIT 10"


generic.L2_READERS["db"] = db_read_l2


def register(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        "db_query",
        "Run one read-only SELECT (or WITH, EXPLAIN, SHOW) on a configured database; find "
        "tables with search or browse(\"db://\"). max_rows is at most 1000; long results are cut. "
        "On SQLite a stored value longer than the length limit (1,000,000 bytes or more) cannot "
        "be read through db_query at all: substr(), length() and LIKE on it fail too. "
        "Select only what you need: the size of a single PostgreSQL value is bounded only by "
        "the server (its read-only account and limits).",
        DbQueryParams, db_query, frozenset({"agent"}), "db"))
