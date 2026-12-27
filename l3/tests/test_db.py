import asyncio
import base64
import json
import logging
import os
import sqlite3
import threading

import psycopg
import pytest

from agentknow.app.errors import ToolError
from agentknow.config import DatabaseConfig
from agentknow.modules.db.adapters import PostgresAdapter, SqliteAdapter, make_adapters
from agentknow.modules.db.index import handle_introspect_db
from agentknow.modules.db.tools import check_readonly_sql
from agentknow.tools import build_registry
from agentknow.worker import HANDLERS


async def error_of(awaitable) -> ToolError:
    with pytest.raises(ToolError) as e:
        await awaitable
    return e.value


def sql(path, script):
    conn = sqlite3.connect(path)
    conn.executescript(script)
    conn.close()


@pytest.fixture
def sqlite_source(cfg, ctx, tmp_path, monkeypatch):
    """A database "erp" with orders(id, name) and two rows; returns the file's path."""
    path = tmp_path / "erp.db"
    sql(path, "create table orders(id integer primary key, name text not null);"
              "insert into orders values (1,'甲'),(2,'乙');")
    monkeypatch.setenv("L3_TEST_ERP", str(path))
    cfg.databases = [DatabaseConfig(name="erp", type="sqlite", dsn_env="L3_TEST_ERP")]
    ctx.db.update(make_adapters(cfg))
    return path


@pytest.fixture
def query(call):
    async def query(q, **args):
        return await call("db_query", source="erp", query=q, **args)

    return query


@pytest.fixture
def introspect(ctx, call, run_jobs):
    async def introspect():
        await call("index_refresh", uri_prefix="db://erp")
        await run_jobs(ctx)

    return introspect


# --- db_query ---

async def test_db_query_select(sqlite_source, call):
    r = await call("db_query", source="erp", query="select id, name from orders order by id",
                   max_rows=1)
    assert r["columns"] == ["id", "name"] and r["rows"] == [[1, "甲"]] and r["truncated"]


async def test_db_query_all_rows_not_truncated(sqlite_source, query):
    r = await query("with t as (select * from orders) select id from t order by id;", max_rows=2)
    assert r == {"columns": ["id"], "rows": [[1], [2]], "truncated": False}


async def test_db_query_blocks_sneaky_writes(sqlite_source, call):  # Review Focus 4
    for q in ["with x as (delete from orders returning *) select * from x",
              "select 1; drop table orders", "/* hi */ update orders set name='x'",
              "insert into orders values (9,'z')"]:
        with pytest.raises(ToolError) as e:
            await call("db_query", source="erp", query=q)
        assert e.value.code == "READONLY_VIOLATION"
    r = await call("db_query", source="erp", query="select count(*) from orders")
    assert r["rows"] == [[2]]


@pytest.mark.parametrize("q", [
    "pragma query_only=off", "PRAGMA journal_mode=wal", "attach database 'x.db' as x",
    "detach x", "vacuum", "vacuum into 'copy.db'", "drop table orders", "create table t(a)",
    "begin", "-- select\ndelete from orders", "select 1 /* ; */; delete from orders",
    "with a as (select 1) insert into orders select 3, 'c' from a",
    "replace into orders values (1,'z')", "explain delete from orders",
    "select * into t from orders", "   ;  ", "select 1;select 2",
])
async def test_db_query_refuses(sqlite_source, query, q):
    before = sqlite_source.read_bytes()
    assert (await error_of(query(q))).code == "READONLY_VIOLATION"
    assert sqlite_source.read_bytes() == before


@pytest.mark.parametrize("q", [
    "select 'a;b', 'delete', 'it''s' from orders", 'select id as "update" from orders',
    "select replace(name, '甲', 'x') from orders",
    "  /* c */ -- d\n SELECT 1 ;; -- e; drop table orders", "(select 1)",
    "explain query plan select * from orders",
])
@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
def test_check_readonly_allows(q, dialect):
    check_readonly_sql(q, dialect)


@pytest.mark.parametrize("q", [
    "select 編號, 'a;b' from 訂單", 'select "訂;單" from 訂單 -- ; delete',
    "with 近期 as (select * from 訂單) select 金額€ from 近期; -- 完",
    "select delete訂單, 訂單delete from 訂單",
])
@pytest.mark.parametrize("dialect", ["sqlite", "postgres"])
def test_check_readonly_allows_non_ascii_names(q, dialect):
    check_readonly_sql(q, dialect)


@pytest.mark.parametrize("q", [
    "select E'a' -- one\n  -- two\r\n  '\\'; delete' from orders",
    "select $標籤$ ; delete $標籤$",
])
def test_check_readonly_reads_postgres_text(q):
    check_readonly_sql(q, "postgres")


def test_check_readonly_does_not_backtrack_over_dashes():
    check_readonly_sql("select E'a' " + "-" * 5000 + " x", "postgres")


@pytest.mark.parametrize("dialect, q", [
    ("sqlite", "select id as `drop` from orders"),
    ("sqlite", "select 1 as [x;delete], 2 from orders"),
    ("sqlite", "select $a$, 1 from orders"),
    ("postgres", "select $$a; delete$$, $t$ ' ; drop $t$"),
    ("postgres", "select 1 /* a /* b */ ; delete */"),
    ("postgres", "select E'a\\'; delete'"),
])
def test_check_readonly_reads_each_dialect(dialect, q):
    check_readonly_sql(q, dialect)


@pytest.mark.parametrize("dialect, q", [
    ("sqlite", "select $a$, 1; delete from orders; select $a$"),
    ("sqlite", "select 1 as [x'] ; delete from orders; select [']"),
    ("sqlite", "select $a('), 1; delete from orders --'"),
    ("sqlite", "select 1 /* /* */ ; delete from orders"),
    ("postgres", "select 1 as `; delete from orders; select `"),
    ("postgres", "select a['x]'] ; delete from orders"),
    ("postgres", "select 1 --x\r; delete from orders"),
    ("postgres", "select 1 /* /* */ ' */ ; delete from orders --'"),
    ("postgres", "select E'x'\n'\\' ' ; delete from orders --'"),
    ("sqlite", "select $a(\xa0'), 1; delete from orders --'"),
    ("sqlite", "select €$a(')'); delete from orders --'"),
    # SQLite takes a byte order mark that starts a token for a blank.
    ("sqlite", "with x as (select 1)\ufeffdelete from orders"),
    ("postgres", "select E'x' --c\n'\\' ' ; delete from orders --'"),
    ("postgres", "select 1 as €$$ ; delete from orders --$$"),
    ("postgres", "select $€$ ' $€$; delete from orders --'"),
])
def test_check_readonly_is_not_fooled(dialect, q):
    with pytest.raises(ToolError) as e:
        check_readonly_sql(q, dialect)
    assert e.value.code == "READONLY_VIOLATION"


@pytest.mark.parametrize("q", [
    "select $a$, 1; delete from orders; select $a$",
    "select 1 as [x'] ; delete from orders; select [']",
])
async def test_db_query_refuses_text_hidden_from_another_dialect(sqlite_source, query, q):
    assert (await error_of(query(q))).code == "READONLY_VIOLATION"


@pytest.mark.parametrize("q", [
    "select zeroblob(300000000)", "select length(zeroblob(2000000)), zeroblob(2000000)",
    "select hex(zeroblob(600000))",
])
async def test_huge_value_is_refused(sqlite_source, query, q):
    error = await error_of(query(q))
    assert error.code == "INVALID_ARGUMENT" and "substr" in error.hint


@pytest.mark.parametrize("q", [
    "select substr(name, 1, 10) from orders where id = 3",
    "select length(name) from orders where id = 3",
    "select id from orders where name like 'a%'",
])
async def test_stored_value_over_the_limit_cannot_be_read(sqlite_source, query, q):
    sql(sqlite_source, "insert into orders values (3, printf('%.*c', 2000000, 'a'))")
    error = await error_of(query(q))
    assert error.code == "INVALID_ARGUMENT"
    assert "無法透過 db_query 讀取" in error.hint and "substr" in error.hint


def test_db_query_describes_the_value_limit(cfg):
    description = build_registry(cfg).get("db_query").description
    assert "substr()" in description and "cannot be read through db_query" in description


@pytest.mark.parametrize("cell", [
    "replace(printf('%.*c', 5000, 'a'), 'a', char(10))",
    "replace(printf('%.*c', 5000, 'a'), 'a', char(1))",
])
async def test_cut_cells_are_measured_as_json(sqlite_source, query, cfg, cell):
    cfg.budget.max_tokens = 200
    r = await query(f"select {cell}, {cell}, 'id-7'")
    [row] = r["rows"]
    assert r["truncated"] and row[0] and row[1] and row[2] == "id-7"
    assert len(json.dumps(r["rows"], ensure_ascii=False)) <= 400


async def test_rows_are_read_only_up_to_the_budget(sqlite_source):
    adapter = SqliteAdapter("erp", str(sqlite_source))
    r = await adapter.query(
        "with recursive n(i) as (select 1 union all select i+1 from n where i<1000) "
        "select printf('%.*c', 100000, 'a') from n", 1000, 5, max_chars=250000)
    assert len(r["rows"]) == 3 and r["truncated"]


async def test_first_row_of_long_columns_fits_the_budget(sqlite_source, query, cfg):
    cfg.budget.max_tokens = 200
    r = await query("select " + ", ".join(["printf('%.*c', 5000, 'a')"] * 20) + ", 'id-7', 42")
    [row] = r["rows"]
    assert r["truncated"] and row[-2:] == ["id-7", 42] and all(row[:20])
    assert len(json.dumps(r["rows"])) <= 400


async def test_failing_cancel_keeps_the_cancellation(monkeypatch, caplog):
    started, release = threading.Event(), threading.Event()

    class Connection:
        def execute(self, *args):
            pass

        commit = close = execute

        def cancel(self):
            release.set()
            raise RuntimeError("S3CRET")

    def work(conn):
        started.set()
        release.wait(5)

    monkeypatch.setattr(psycopg, "connect", lambda *args, **kwargs: Connection())
    task = asyncio.create_task(PostgresAdapter("pg", "dsn")._run(work, 5))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "RuntimeError" in caplog.text and "S3CRET" not in caplog.text


async def test_connection_is_read_only_without_the_statement_check(sqlite_source, tmp_path):
    adapter = SqliteAdapter("erp", str(sqlite_source))
    other = tmp_path / "other.db"
    before = sqlite_source.read_bytes()
    for q in ["delete from orders", "drop table orders", "pragma query_only=off",
              f"attach database '{other}' as o", "create temp table t(a)", "begin"]:
        assert (await error_of(adapter.query(q, 10, 5))).code == "READONLY_VIOLATION", q
    assert sqlite_source.read_bytes() == before and not other.exists()


async def test_one_statement_without_the_statement_check(sqlite_source):
    adapter = SqliteAdapter("erp", str(sqlite_source))
    assert (await error_of(adapter.query("select 1; select 2", 10, 5))).code == "INVALID_ARGUMENT"


@pytest.mark.parametrize("max_rows", [0, 1001, -1])
async def test_max_rows_bounds(sqlite_source, query, max_rows):
    assert (await error_of(query("select 1", max_rows=max_rows))).code == "INVALID_ARGUMENT"


async def test_bad_sql_is_invalid_argument(sqlite_source, query):
    for q in ["select nope from orders", "select * from missing", "select ?"]:
        assert (await error_of(query(q))).code == "INVALID_ARGUMENT", q


async def test_values_become_json(sqlite_source, query):
    r = await query("select x'00ff', 1e999, null, 1.5, cast(x'ff' as text)")
    assert r["rows"] == [[base64.b64encode(b"\x00\xff").decode(), "inf", None, 1.5, "\ufffd"]]


async def test_result_kept_within_budget(sqlite_source, query, cfg):
    cfg.budget.max_tokens = 50
    r = await query("with recursive n(i) as (select 1 union all select i+1 from n "
                    "where i<500) select i from n", max_rows=1000)
    assert r["truncated"] and 0 < len(r["rows"]) < 100
    r = await query("select printf('%.*c', 10000, 'a')")
    assert r["truncated"] and len(r["rows"][0][0]) == 94


async def test_query_timeout(sqlite_source, query, cfg, ctx):
    endless = ("with recursive n(i) as (select 1 union all select i+1 from n) "
               "select count(*) from n")
    error = await error_of(ctx.db["erp"].query(endless, 1, 0.2))
    assert error.code == "TIMEOUT"
    cfg.tool_timeout_seconds = 0.2
    assert (await error_of(query(endless))).code == "TIMEOUT"
    # The abandoned thread stops too, or asyncio could not close its executor.
    await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(), 5)


async def test_unknown_source(call):
    with pytest.raises(ToolError) as e:
        await call("db_query", source="nope", query="select 1")
    assert e.value.code == "NOT_FOUND"


async def test_missing_file_and_missing_env(cfg, ctx, call, tmp_path, monkeypatch):
    monkeypatch.setenv("L3_TEST_GONE", str(tmp_path / "gone.db"))
    monkeypatch.delenv("L3_TEST_UNSET", raising=False)
    cfg.databases = [DatabaseConfig(name="gone", type="sqlite", dsn_env="L3_TEST_GONE"),
                     DatabaseConfig(name="unset", type="postgres", dsn_env="L3_TEST_UNSET")]
    ctx.db.update(make_adapters(cfg))
    for name in ("gone", "unset"):
        error = await error_of(call("db_query", source=name, query="select 1"))
        assert error.code == "SOURCE_UNAVAILABLE"
    assert not (tmp_path / "gone.db").exists()
    assert (await call("index_status"))["databases"] == {"gone": False, "unset": False}


@pytest.mark.parametrize("dsn", [
    "host=127.0.0.1 port=1 user=u password=S3CRET dbname=d",
    "postgresql://u:S3CRET@127.0.0.1:1/d",
    "S3CRET is not a dsn",
])
async def test_password_never_shown(cfg, ctx, call, monkeypatch, caplog, dsn):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("L3_TEST_BAD_PG", dsn)
    cfg.databases = [DatabaseConfig(name="pg", type="postgres", dsn_env="L3_TEST_BAD_PG")]
    ctx.db.update(make_adapters(cfg))
    error = await error_of(call("db_query", source="pg", query="select 1"))
    assert error.code == "SOURCE_UNAVAILABLE"
    assert await ctx.db["pg"].ping() is False
    with pytest.raises(ToolError) as introspection:
        await handle_introspect_db(ctx, {"source": "pg"})
    shown = f"{error.to_dict()} {introspection.value.to_dict()} {caplog.text}"
    assert "S3CRET" not in shown
    assert introspection.value.__suppress_context__


def test_database_name_must_fit_a_uri():
    for name in ("a/b", "a#b", "", " x", ".", "..", "..."):
        with pytest.raises(ValueError):
            DatabaseConfig(name=name, type="sqlite", dsn_env="X")


# --- introspect_db ---

async def test_introspect_and_read(sqlite_source, ctx, call, introspect):
    assert HANDLERS["introspect_db"] is handle_introspect_db
    await introspect()
    r = await call("read", uri="db://erp/main/orders", level="l2")
    assert "name" in r["content"] and "SELECT" in r["content"]
    assert "SELECT id, name FROM main.orders LIMIT 10" in r["content"]
    hits = (await call("search", query="orders", modules=["db"]))["hits"]
    assert hits[0]["uri"] == "db://erp/main/orders"
    item = await ctx.storage.get_item("db://erp/main/orders")
    assert item["l0"] == "main.orders（2 欄）" and item["kind"] == "table"
    assert item["l1"] == "id INTEGER\nname TEXT NOT NULL"
    assert item["metadata"]["dialect"] == "sqlite"
    assert [c["uri"] for c in (await call("browse", uri="db://"))["children"]] == ["db://erp"]
    assert [c["uri"] for c in (await call("browse", uri="db://erp"))["children"]] \
        == ["db://erp/main/orders"]
    assert (await call("index_status"))["databases"] == {"erp": True}


async def test_sample_query_quotes_and_limits_columns(sqlite_source, call, introspect, query):
    sql(sqlite_source, 'create table "order"("Big Col", b, c, d, e, f);'
                       'create view v as select id from orders;')
    await introspect()
    content = (await call("read", uri="db://erp/main/order", level="l2"))["content"]
    [sample] = [line for line in content.splitlines() if line.startswith("SELECT")]
    assert sample == 'SELECT "Big Col", b, c, d, e FROM main."order" LIMIT 10'
    assert (await query(sample))["columns"] == ["Big Col", "b", "c", "d", "e"]
    assert (await call("read", uri="db://erp/main/v"))["content"] == "id INTEGER"


async def test_reintrospect_drops_removed_tables_and_columns(
        sqlite_source, ctx, call, introspect):
    sql(sqlite_source, "create table orders_archive(id); create table gone(a);")
    await introspect()
    sql(sqlite_source, "drop table orders; drop table gone;"
                       "alter table orders_archive add column note text;")
    await introspect()
    for uri in ("db://erp/main/orders", "db://erp/main/gone"):
        assert (await error_of(call("read", uri=uri))).code == "NOT_FOUND"
    assert (await call("read", uri="db://erp/main/orders_archive"))["content"] == "id\nnote TEXT"
    for q in ("orders", "gone"):
        hits = (await call("search", query=q, modules=["db"]))["hits"]
        assert {h["uri"] for h in hits} <= {"db://erp", "db://erp/main/orders_archive"}
    assert [c["uri"] for c in (await call("browse", uri="db://erp"))["children"]] \
        == ["db://erp/main/orders_archive"]


async def test_introspect_many_tables_in_batches(sqlite_source, ctx, introspect):
    sql(sqlite_source, "".join(f"create table t{i:03}(a);" for i in range(250)))
    await introspect()
    page = await ctx.storage.list_children("db://erp", limit=500)
    assert len(page["items"]) == 251


async def test_names_that_cannot_be_in_a_uri_are_left_out(sqlite_source, ctx, introspect):
    sql(sqlite_source, 'create table "a#b"(x); create table "c/d"(x);')
    await introspect()
    page = await ctx.storage.list_children("db://erp")
    assert [i["uri"] for i in page["items"]] == ["db://erp/main/orders"]


async def test_failed_introspection_keeps_the_index(sqlite_source, ctx, introspect):
    await introspect()
    sqlite_source.unlink()
    error = await error_of(handle_introspect_db(ctx, {"source": "erp"}))
    assert error.code == "SOURCE_UNAVAILABLE"
    assert await ctx.storage.get_item("db://erp/main/orders") is not None


async def test_introspect_of_a_source_no_longer_configured(ctx):
    await handle_introspect_db(ctx, {"source": "old"})
    assert await ctx.storage.get_item("db://old") is None


# --- PostgreSQL ---

PG_DSN = os.environ.get("L3_TEST_PG_DSN")


@pytest.fixture
def pg_source(cfg, ctx, monkeypatch):
    """"erp" on the server of L3_TEST_PG_DSN, with a schema of its own that is dropped."""
    with psycopg.connect(PG_DSN, autocommit=True) as conn:
        conn.execute("drop schema if exists l3_test cascade; create schema l3_test;"
                     "create table l3_test.orders(id int primary key, name text not null);"
                     "insert into l3_test.orders values (1,'甲'),(2,'乙');"
                     'create table l3_test."Order"("Big Col" numeric, at timestamptz);'
                     "create sequence l3_test.seq;")
        monkeypatch.setenv("L3_TEST_ERP", PG_DSN)
        cfg.databases = [DatabaseConfig(
            name="erp", type="postgres", dsn_env="L3_TEST_ERP", schemas=["l3_test"])]
        ctx.db.update(make_adapters(cfg))
        yield conn
        conn.execute("drop schema l3_test cascade")


@pytest.mark.skipif(not PG_DSN, reason="L3_TEST_PG_DSN is not set")
class TestPostgres:
    async def test_select_and_types(self, pg_source, query, ctx):
        r = await query("select id, name from l3_test.orders order by id", max_rows=1)
        assert r == {"columns": ["id", "name"], "rows": [[1, "甲"]], "truncated": True}
        r = await query("select 1.50::numeric, date '2026-01-02', '{\"a\":[1]}'::jsonb, "
                        "'\\x00ff'::bytea, 'NaN'::float8, array[1,2], '100%'")
        assert r["rows"] == [["1.50", "2026-01-02", {"a": [1]}, "AP8=", "nan", [1, 2], "100%"]]
        assert (await query("show transaction_read_only"))["rows"] == [["on"]]
        assert (await query("explain select 1"))["rows"]
        assert await ctx.db["erp"].ping() is True

    async def test_writes_refused(self, pg_source, query, ctx):
        for q in ["with x as (delete from l3_test.orders returning *) select * from x",
                  "select 1; drop table l3_test.orders",
                  "select nextval('l3_test.seq')"]:
            assert (await error_of(query(q))).code == "READONLY_VIOLATION", q
        adapter = ctx.db["erp"]
        for q, code in [
            ("delete from l3_test.orders", "INVALID_ARGUMENT"),  # not a query: no cursor
            ("explain analyze delete from l3_test.orders", "READONLY_VIOLATION"),
            ("with x as (delete from l3_test.orders returning *) select * from x",
             "INVALID_ARGUMENT"),
            ("select 1; commit; delete from l3_test.orders", "INVALID_ARGUMENT"),
            ("show all; commit; delete from l3_test.orders", "INVALID_ARGUMENT"),
            ("set transaction read write", "INVALID_ARGUMENT"),
        ]:
            assert (await error_of(adapter.query(q, 10, 5))).code == code, q
        assert pg_source.execute("select count(*) from l3_test.orders").fetchone() == (2,)

    async def test_rows_are_read_only_up_to_the_budget(self, pg_source, ctx):
        r = await ctx.db["erp"].query(
            "select repeat('a', 100000) from generate_series(1, 1000)", 1000, 5,
            max_chars=250000)
        assert len(r["rows"]) == 3 and r["truncated"]

    async def test_errors(self, pg_source, query, ctx):
        assert (await error_of(query("select nope"))).code == "INVALID_ARGUMENT"
        assert (await error_of(ctx.db["erp"].query("select pg_sleep(5)", 1, 0.2))).code \
            == "TIMEOUT"
        error = await error_of(query("select pg_terminate_backend(pg_backend_pid())"))
        assert error.code == "SOURCE_UNAVAILABLE"

    async def test_introspect_and_read(self, pg_source, call, query, introspect):
        await introspect()
        content = (await call("read", uri="db://erp/l3_test/Order", level="l2"))["content"]
        sample = content.splitlines()[-1]
        assert sample == 'SELECT "Big Col", at FROM l3_test."Order" LIMIT 10'
        assert (await query(sample))["columns"] == ["Big Col", "at"]
        assert (await call("read", uri="db://erp/l3_test/orders"))["content"] \
            == "id integer NOT NULL\nname text NOT NULL"
