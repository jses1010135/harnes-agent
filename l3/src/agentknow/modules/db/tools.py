"""db_query, the check that a statement only reads (D11), and l2 of a table."""

import re

from pydantic import BaseModel, Field

from agentknow.app.budget import fit_list
from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.modules import generic

# Comments and quoted text, whose content says nothing about what a statement does; then
# words and, one at a time, everything else. An unterminated quote or comment runs to the end.
_TOKEN = re.compile(r"""
      (?P<skip> \s+ | --[^\n]* | /\*.*?(?:\*/|\Z) )
    | (?P<quoted>
          [eE]'(?:\\.|''|[^'\\])*(?:'|\Z)
        | '[^']*(?:'|\Z) | "[^"]*(?:"|\Z) | `[^`]*(?:`|\Z)
        | \$(?P<tag>(?:[^\W\d]\w*)?)\$.*?(?:\$(?P=tag)\$|\Z) )
    | (?P<word> [^\W\d][\w$]* )
    | (?P<other> . )
""", re.VERBOSE | re.DOTALL)
_READS = frozenset({"select", "with", "explain", "show"})
# Refused wherever they stand unquoted: a WITH, an EXPLAIN ANALYZE or a SELECT INTO writes too.
_WRITES = frozenset({
    "insert", "update", "delete", "merge", "into", "create", "drop", "alter", "truncate",
    "grant", "revoke", "attach", "detach", "pragma", "vacuum", "reindex"})


def _refuse(why: str) -> ToolError:
    return ToolError("READONLY_VIOLATION", why,
                     "只能執行一個 SELECT、WITH、EXPLAIN 或 SHOW 語句")


def check_readonly_sql(q: str) -> None:
    """One statement, starting with a reading keyword and naming no writing one."""
    first = None
    ended = False
    for token in _TOKEN.finditer(q):
        kind, text = token.lastgroup, token.group()
        if kind == "skip":
            continue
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
    check_readonly_sql(params.query)
    result = await adapter.query(params.query, params.max_rows, ctx.config.tool_timeout_seconds)
    return _within_budget(result, ctx.config.budget.max_tokens)


def _within_budget(result: dict, max_tokens: int) -> dict:
    """Cut long texts to the budget, then leave out the rows that do not fit it."""
    limit = max_tokens * 2  # characters, as estimate_tokens counts them
    cut = False
    rows = []
    for row in result["rows"]:
        cells = []
        for value in row:
            if isinstance(value, str) and len(value) > limit:
                value, cut = value[:limit], True
            cells.append(value)
        rows.append(cells)
    rows, dropped = fit_list(rows, max_tokens)
    return {"columns": result["columns"], "rows": rows,
            "truncated": result["truncated"] or cut or dropped}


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
        "tables with search or browse(\"db://\"). max_rows is at most 1000.",
        DbQueryParams, db_query, frozenset({"agent"}), "db"))
