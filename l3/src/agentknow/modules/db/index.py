"""The introspect_db job: a database's tables as items."""

import logging

from agentknow.app.pipeline import Ctx
from agentknow.modules import indexing
from agentknow.modules.db.adapters import TableInfo

log = logging.getLogger(__name__)


def source_uri(source: str) -> str:
    return f"db://{source}"


def _in_uri(name: str) -> bool:
    return bool(name) and "/" not in name and "#" not in name


def _column_line(column: dict) -> str:
    line = f"{column['name']} {column['type']}".rstrip()
    return line if column["nullable"] else f"{line} NOT NULL"


def _table_item(source: str, dialect: str, table: TableInfo) -> dict:
    schema, name, columns = table["schema"], table["name"], table["columns"]
    return {
        "uri": f"{source_uri(source)}/{schema}/{name}", "module": "db", "kind": "table",
        "parent_uri": source_uri(source), "title": f"{schema}.{name}",
        "l0": f"{schema}.{name}（{len(columns)} 欄）",
        "l1": "\n".join(map(_column_line, columns)),
        "metadata": {"dialect": dialect, "schema": schema, "table": name,
                     "columns": [column["name"] for column in columns]}}


async def handle_introspect_db(ctx: Ctx, payload: dict) -> None:
    """Replace a database's items with its tables as they are now. The database is read
    first, so that one that cannot be reached keeps its index."""
    source = payload["source"]
    if all(db.name != source for db in ctx.config.databases):  # removed from server.yaml
        return
    adapter = ctx.db[source]
    tables = []
    for table in await adapter.introspect():
        if _in_uri(table["schema"]) and _in_uri(table["name"]):
            tables.append(table)
        else:
            log.warning("not indexed, the name cannot be in a URI: %r.%r of database %s",
                        table["schema"], table["name"], source)
    items = [_table_item(source, adapter.dialect, table) for table in tables]
    texts = [f"{item['title']}\n{' '.join(item['metadata']['columns'])}" for item in items]
    vectors = await indexing.embed_texts(ctx, texts)
    root = {
        "uri": source_uri(source), "module": "db", "kind": "database", "title": source,
        "l0": source, "l1": "\n".join(item["title"] for item in items),
        "metadata": {"dialect": adapter.dialect}}
    # The "/" keeps the prefix to this database. One batch, unless there are very many
    # tables: then a failed later batch leaves some out until the job is tried again.
    groups = [(0, [("delete_items", (source_uri(source) + "/",)), ("upsert_item", (root,))])]
    for item, text, vector in zip(items, texts, vectors):
        size = 8 * (len(item["l1"]) + len(text)) + 6 * ctx.embedder.dim
        groups.append((size, [
            ("upsert_item", (item,)),
            ("replace_chunks", (item["uri"], [
                {"text": text, "span": None, "embedding": vector}]))]))
    await indexing.write_batches(ctx, groups)
