import asyncio

import pytest

from agentknow.app.errors import ToolError
from agentknow.app.pipeline import run_tool
from agentknow.modules import generic
from agentknow.tools import build_registry


async def seed_item(ctx, uri, module="docs", *, kind="section", parent=None, title=None,
                    l0=None, l1=None, text=None, content=None, span=None, file_id=None,
                    metadata=None):
    await ctx.storage.upsert_item({
        "uri": uri, "module": module, "kind": kind, "parent_uri": parent, "title": title,
        "l0": l0, "l1": l1, "span": span, "file_id": file_id, "metadata": metadata})
    if content is not None:
        await ctx.storage.save_content(uri, content)
    if text is not None:
        [vector] = await ctx.embedder.embed([text])
        await ctx.storage.replace_chunks(uri, [{"text": text, "span": None, "embedding": vector}])


async def seed_doc(ctx, uri, text, title):
    await seed_item(ctx, uri, title=title, l0=title, text=text, content=text)


async def seed_code(ctx, tmp_path):
    """A two-function source file as an index would leave it."""
    path = tmp_path / "a.py"
    path.write_bytes("\ufeff# 頭\r\ndef f():\r\n    return 1\r\n\r\ndef g():\r\n    pass\r\n"
                     .encode("utf-8"))
    file_id = await ctx.storage.register_external_file("code", "r", str(path))
    await seed_item(ctx, "code://r", "code", kind="repo", title="r", l0="repo r")
    await seed_item(ctx, "code://r/a.py", "code", kind="file", parent="code://r",
                    title="a.py", l0="a.py", file_id=file_id, metadata={"language": "python"})
    await seed_item(ctx, "code://r/a.py#f", "code", kind="function", parent="code://r/a.py",
                    title="f", l0="def f():", l1="def f():\nReturns one.", file_id=file_id,
                    span={"start_line": 2, "end_line": 3}, text="def f(): return 1",
                    metadata={"language": "python"})
    return path


async def error_code(awaitable):
    with pytest.raises(ToolError) as e:
        await awaitable
    return e.value.code


# --- read ---

async def test_read_bad_uris(call):                                   # Review Focus 1
    for bad in ["code://", "http://x", ""]:
        assert await error_code(call("read", uri=bad)) == "INVALID_ARGUMENT"
    assert await error_code(call("read", uri="code://r/nope.py")) == "NOT_FOUND"


async def test_read_l1_falls_back_to_l0(ctx, call):
    await seed_item(ctx, "doc://c/a", title="A", l0="short")
    await seed_item(ctx, "doc://c/b", l0="short", l1="longer")
    assert await call("read", uri="doc://c/a") == {
        "uri": "doc://c/a", "level": "l1", "title": "A", "content": "short",
        "next_cursor": None, "truncated": False}
    assert (await call("read", uri="doc://c/b"))["content"] == "longer"


async def test_read_l2_paged(ctx, call):
    body = "".join(str(i % 10) for i in range(20000))
    await seed_item(ctx, "doc://hr/big.md#s1", content=body)
    parts, cursor = [], None
    while True:
        r = await call("read", uri="doc://hr/big.md#s1", level="l2", cursor=cursor)
        assert r["truncated"] == (r["next_cursor"] is not None)
        parts.append(r["content"])
        cursor = r["next_cursor"]
        if cursor is None:
            break
    assert len(parts) == 3 and "".join(parts) == body


async def test_read_l1_paged(ctx, call):
    await seed_item(ctx, "doc://c/a", l1="字" * 9000)
    r = await call("read", uri="doc://c/a")
    rest = await call("read", uri="doc://c/a", cursor=r["next_cursor"])
    assert r["truncated"] and r["content"] + rest["content"] == "字" * 9000


async def test_read_l2_doc_without_content_gives_l1(ctx, call):
    await seed_item(ctx, "doc://c/a.md", kind="document", l0="A", l1="s1\ns2")
    assert (await call("read", uri="doc://c/a.md", level="l2"))["content"] == "s1\ns2"


async def test_read_l2_code_slices_the_span(ctx, call, tmp_path):
    await seed_code(ctx, tmp_path)
    r = await call("read", uri="code://r/a.py#f", level="l2")
    assert r["content"] == "def f():\r\n    return 1"
    whole = (await call("read", uri="code://r/a.py", level="l2"))["content"]
    assert whole.startswith("# 頭\r\n") and "def g()" in whole
    # A repo has no file behind it.
    assert (await call("read", uri="code://r", level="l2"))["content"] == "repo r"


async def test_read_l2_code_file_gone(ctx, call, tmp_path):
    (await seed_code(ctx, tmp_path)).unlink()
    assert await error_code(call("read", uri="code://r/a.py#f", level="l2")) == "NOT_FOUND"


async def test_read_memory_fact(call):
    uri = (await call("memory_write", scope="user:u1", content="偏好繁中", kind="fact"))["uri"]
    for level in ("l1", "l2"):
        assert (await call("read", uri=uri, level=level))["content"] == "偏好繁中"


async def test_read_l2_db_uses_the_registered_reader(ctx, call, monkeypatch):
    await seed_item(ctx, "db://erp/main/orders", "db", kind="table", l0="orders", l1="id, name")
    monkeypatch.delitem(generic.L2_READERS, "db")
    assert await error_code(call("read", uri="db://erp/main/orders", level="l2")) == "NOT_FOUND"
    assert (await call("read", uri="db://erp/main/orders"))["content"] == "id, name"

    async def reader(ctx, item):
        return f"SELECT * FROM {item['l0']}"

    monkeypatch.setitem(generic.L2_READERS, "db", reader)
    r = await call("read", uri="db://erp/main/orders", level="l2")
    assert r["content"] == "SELECT * FROM orders"


@pytest.mark.parametrize("args", [
    {"uri": "doc://c/a", "level": "l0"},
    {"uri": "doc://c/a", "cursor": "-1"},
    {"uri": "doc://c/a", "cursor": "x"},
    {"uri": "doc://c/a", "cursor": "9" * 30},
])
async def test_read_bad_arguments(call, args):
    assert await error_code(call("read", **args)) == "INVALID_ARGUMENT"


async def test_read_clips_the_title_and_counts_it_in_the_budget(ctx, call, cfg):
    await seed_item(ctx, "doc://c/a", title="t" * 500, l1="x" * 1000)
    cfg.budget.max_tokens = 200
    r = await call("read", uri="doc://c/a")
    assert r["title"] == "t" * 300 and r["content"] == "x" * 100 and r["next_cursor"] == "100"


async def test_parse_uri_clips_the_echoed_input(call):
    with pytest.raises(ToolError) as e:
        await call("read", uri="http://" + "a" * 5000)
    assert "a" * 100 in e.value.message and len(e.value.message) < 250


# --- search ---

async def test_search_hybrid_and_scope(ctx, call):
    await seed_doc(ctx, "doc://hr/leave.md#s1", "員工請假需提前三天申請", "請假")
    await seed_doc(ctx, "doc://fin/pay.md#s1", "薪資每月五日發放", "薪資")
    r = await call("search", query="請假規定")
    hit = r["hits"][0]
    assert hit["uri"] == "doc://hr/leave.md#s1" and hit["module"] == "docs"
    assert (hit["title"], hit["l0"], hit["snippet"]) == ("請假", "請假", "員工請假需提前三天申請")
    assert r["truncated"] is False
    scoped = (await call("search", query="請假", scope="doc://fin/"))["hits"]
    assert scoped and all(h["uri"].startswith("doc://fin/") for h in scoped)


async def test_search_exact_is_fts_only(ctx, call):
    await seed_doc(ctx, "doc://a/x", "alpha", "x")
    await seed_doc(ctx, "doc://a/y", "beta", "y")
    exact = (await call("search", query="alpha", mode="exact"))["hits"]
    assert [h["uri"] for h in exact] == ["doc://a/x"]
    assert exact[0]["score"] == pytest.approx(1 / 61)
    hybrid = (await call("search", query="alpha"))["hits"]
    assert [h["uri"] for h in hybrid] == ["doc://a/x", "doc://a/y"]
    assert hybrid[0]["score"] == pytest.approx(2 / 61)


async def test_search_counts_an_item_once_at_its_best_rank(ctx, call):
    await seed_item(ctx, "doc://a/x")
    await ctx.storage.replace_chunks("doc://a/x", [
        {"text": "alpha " * 3, "span": None, "embedding": None},
        {"text": "alpha " + "z" * 400, "span": None, "embedding": None}])
    [hit] = (await call("search", query="alpha"))["hits"]
    assert hit["score"] == pytest.approx(1 / 61) and hit["snippet"] == "alpha " * 3


async def test_search_clips_the_snippet_and_applies_limit_and_budget(ctx, call, cfg):
    for n in range(4):
        await seed_doc(ctx, f"doc://a/{n}", "alpha " + "長" * 500, "t" * 500)
    r = await call("search", query="alpha", limit=2)
    assert len(r["hits"]) == 2
    assert len(r["hits"][0]["snippet"]) == len(r["hits"][0]["title"]) == 300
    cfg.budget.max_tokens = 100
    r = await call("search", query="alpha")
    assert len(r["hits"]) == 1 and r["truncated"]


async def test_search_fetches_items_concurrently(ctx, call, monkeypatch):
    for n in range(3):
        await seed_doc(ctx, f"doc://a/{n}", "alpha", "x")
    real, running, peak = ctx.storage.get_item, 0, 0

    async def slow(uri):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return await real(uri)

    monkeypatch.setattr(ctx.storage, "get_item", slow)
    assert len((await call("search", query="alpha"))["hits"]) == 3 and peak == 3


async def test_search_modules_and_filters(ctx, call, tmp_path):
    await seed_code(ctx, tmp_path)
    await seed_doc(ctx, "doc://a/x", "return one", "x")
    await call("memory_write", scope="user:u", content="return value", kind="fact")

    async def modules(**args):
        return {h["module"] for h in (await call("search", query="return", **args))["hits"]}

    assert await modules() == {"code", "docs", "memory"}
    assert await modules(modules=["docs"]) == {"docs"}
    assert await modules(modules=["docs", "code"]) == {"docs", "code"}
    assert await modules(filters={"kind": "function"}) == {"code"}
    assert await modules(filters={"language": "python"}) == {"code"}
    assert await modules(filters={"language": "go"}) == set()


async def test_disabled_modules(ctx, call, cfg):
    await seed_doc(ctx, "doc://a/x", "alpha", "x")
    cfg.modules.docs = False
    assert (await call("search", query="alpha"))["hits"] == []
    assert await error_code(call("search", query="a", modules=["docs"])) == "MODULE_DISABLED"
    assert await error_code(call("read", uri="doc://a/x")) == "MODULE_DISABLED"
    assert await error_code(call("browse", uri="doc://")) == "MODULE_DISABLED"
    roots = (await call("browse"))["children"]
    assert [c["uri"] for c in roots] == ["code://", "db://", "mem://"]
    cfg.modules.memory = False
    assert await error_code(call("memory_context", session_id="s")) == "MODULE_DISABLED"
    cfg.modules.code = cfg.modules.db = False
    assert await call("search", query="alpha") == {
        "hits": [], "truncated": False, "degraded": None}


@pytest.mark.parametrize("args", [
    {"query": ""},
    {"query": "a", "mode": "fuzzy"},
    {"query": "a", "limit": 0},
    {"query": "a", "limit": 101},
    {"query": "a", "modules": []},
    {"query": "a", "modules": ["state"]},
    {"query": "a", "filters": {"lang": "python"}},
])
async def test_search_bad_arguments(call, args):
    assert await error_code(call("search", **args)) == "INVALID_ARGUMENT"


# --- browse ---

async def test_browse_roots(call):
    r = await call("browse")
    assert [c["uri"] for c in r["children"]] == ["code://", "doc://", "db://", "mem://"]
    assert r["next_cursor"] is None


async def test_browse_a_root_and_a_node(ctx, call, tmp_path):
    await seed_code(ctx, tmp_path)
    await seed_item(ctx, "doc://c", kind="collection", title="c", l0="c")
    await call("memory_write", scope="user:u", content="fact", kind="fact")

    async def uris(uri):
        return [c["uri"] for c in (await call("browse", uri=uri))["children"]]

    assert await uris("code://") == ["code://r"]
    assert await uris("doc://") == ["doc://c"]
    assert await uris("db://") == []
    assert [u[:13] for u in await uris("mem://")] == ["mem://user:u/"]
    assert (await call("browse", uri="code://r"))["children"] == [
        {"uri": "code://r/a.py", "kind": "file", "title": "a.py", "l0": "a.py"}]
    assert await uris("code://r/a.py#f") == []
    assert await error_code(call("browse", uri="code://nope")) == "NOT_FOUND"
    assert await error_code(call("browse", uri="http://x")) == "INVALID_ARGUMENT"


@pytest.mark.parametrize("uri, parent", [("doc://", None), ("doc://c", "doc://c")])
async def test_browse_pages_by_cursor(ctx, call, cfg, uri, parent):
    await seed_item(ctx, "code://zz", "code")
    await seed_item(ctx, "mem://s/1", "memory")
    if parent:
        await seed_item(ctx, parent)
    wanted = [f"doc://c{n:03d}" for n in range(150)]
    for child in wanted:
        await seed_item(ctx, child, parent=parent)
    cfg.budget.max_tokens = 1000
    seen, cursor = [], None
    while True:
        r = await call("browse", uri=uri, cursor=cursor)
        seen += [c["uri"] for c in r["children"]]
        cursor = r["next_cursor"]
        if cursor is None:
            break
    assert seen == wanted


# --- index_status ---

async def test_index_status(ctx, call, cfg, tmp_path):
    (tmp_path / "README.md").write_bytes(b"x")
    (tmp_path / "broken.py").write_bytes(b"def (")
    readme = await ctx.storage.register_external_file("code", "r", str(tmp_path / "README.md"))
    broken = await ctx.storage.register_external_file("code", "r", str(tmp_path / "broken.py"))
    await ctx.storage.update_file_status(readme, "unsupported")
    await ctx.storage.save_ast(broken, "python", "h", {"t": "module"}, has_errors=True)
    await ctx.storage.save_json("sources", {"repos": [{"name": "r"}], "docs": []})
    await ctx.storage.enqueue_job("code", "index_repo", {"repo": "r"})
    r = await call("index_status")
    assert r["jobs"]["queued"] == 1 and r["unsupported"] == 1
    assert [e["file_id"] for e in r["ast_errors"]] == [broken]
    assert r["l4"] == {"reachable": True, "writer_queue_depth": 0}
    assert r["databases"] == {} and r["truncated"] is False
    docs = await call("index_status", module="docs")
    assert (docs["jobs"]["queued"], docs["unsupported"], docs["ast_errors"]) == (0, 0, [])


async def test_index_status_databases(call, cfg, ctx):
    class Adapter:
        async def ping(self):
            return True

    cfg.databases = [type("Db", (), {"name": n})() for n in ("up", "down")]
    ctx.db["up"] = Adapter()
    assert (await call("index_status"))["databases"] == {"up": True, "down": False}


async def test_index_status_ping_that_raises_is_false(call, cfg, ctx):
    class Adapter:
        async def ping(self):
            raise RuntimeError("boom")

    cfg.databases = [type("Db", (), {"name": "x"})()]
    ctx.db["x"] = Adapter()
    assert (await call("index_status"))["databases"] == {"x": False}


async def test_index_status_when_l4_down(l4, call):
    l4.stop()
    r = await call("index_status")
    assert r["l4"] == {"reachable": False, "writer_queue_depth": None}
    assert r["jobs"] is r["ast_errors"] is r["unsupported"] is None
    assert r["databases"] == {}


async def test_index_status_pings_databases_when_l4_down(l4, call, cfg, ctx):
    class Adapter:
        async def ping(self):
            return True

    cfg.databases = [type("Db", (), {"name": n})() for n in ("up", "down")]
    ctx.db["up"] = Adapter()
    l4.stop()
    r = await call("index_status")
    assert r["l4"]["reachable"] is False and r["databases"] == {"up": True, "down": False}


# --- memory_context ---

async def test_memory_context(call):
    await call("memory_write", scope="user:u1", content="偏好繁體中文", kind="fact")
    await call("memory_write", scope="session:s1", content="只改 billing",
               metadata={"source": "user"})
    await call("memory_write", scope="session:s1", content="step", metadata={"source": "step"})
    r = await call("memory_context", session_id="s1", user_id="u1")
    assert [f["statement"] for f in r["facts"]] == ["偏好繁體中文"]
    assert r["instructions"] == ["只改 billing"] and r["truncated"] is False
    assert set(r["facts"][0]) == {"uri", "scope", "statement"}


async def test_memory_context_scopes_and_latest_instructions(ctx, call):
    for scope in ("session:s", "project:p", "user:other"):
        await call("memory_write", scope=scope, content=scope, kind="fact")
    old = await call("memory_write", scope="project:p", content="old", kind="fact")
    await ctx.storage.invalidate_fact(old["uri"])
    for n in range(505):
        await ctx.storage.save_message(
            "s", "user", str(n), scope="session:s", metadata={"source": "user"})
    r = await call("memory_context", session_id="s", project="p")
    assert [f["scope"] for f in r["facts"]] == ["session:s", "project:p"]
    assert r["instructions"] == [str(n) for n in range(485, 505)]


async def test_memory_context_budget_keeps_the_latest_instructions(call, cfg):
    await call("memory_write", scope="session:s", content="f" * 100, kind="fact")
    for word in ("first", "second"):
        await call("memory_write", scope="session:s", content=word * 20,
                   metadata={"source": "user"})
    cfg.budget.max_tokens = 100
    r = await call("memory_context", session_id="s")
    assert r == {"facts": [], "instructions": ["second" * 20], "truncated": True}


async def test_memory_context_keeps_more_than_a_hundred_facts(ctx, call, cfg, monkeypatch):
    for n in range(101):
        await ctx.storage.save_fact({"scope": "session:s", "statement": str(n)})
    cfg.budget.max_tokens = 100_000
    r = await call("memory_context", session_id="s")
    assert len(r["facts"]) == 101 and r["truncated"] is False
    monkeypatch.setattr(generic, "_FACTS_PER_SCOPE", 100)
    r = await call("memory_context", session_id="s")
    assert len(r["facts"]) == 100 and r["truncated"] is True


# --- registration ---

def test_generic_tools_are_core_agent_tools(cfg):
    specs = {s.name: s for s in build_registry(cfg).for_endpoint("mcp")}
    for name in ("search", "read", "browse", "index_status", "memory_context"):
        assert specs[name].module == "core" and specs[name].profiles == {"agent"}


# --- search without the embedder (final review, item 9) ---

class _DownEmbedder:
    dim = 4

    async def embed(self, texts):
        raise ToolError("SOURCE_UNAVAILABLE", "embedding failed: connection refused",
                        "請確認 Ollama 已啟動且 model 為 bge-m3")


@pytest.fixture
def embedder_down(ctx, monkeypatch):
    monkeypatch.setattr(ctx, "embedder", _DownEmbedder())


async def test_search_falls_back_to_full_text_when_the_embedder_is_down(
        ctx, call, embedder_down):
    await ctx.storage.upsert_item({"uri": "doc://hr/a.md", "module": "docs", "kind": "document",
                                   "title": "a", "l0": "a"})
    await ctx.storage.replace_chunks("doc://hr/a.md", [
        {"text": "vacation policy", "span": None, "embedding": [1.0, 0.0, 0.0, 0.0]}])
    r = await call("search", query="vacation")
    assert [h["uri"] for h in r["hits"]] == ["doc://hr/a.md"]
    assert r["degraded"] == "embedder unavailable: full-text results only"
    exact = await call("search", query="vacation", mode="exact")
    assert exact["degraded"] is None and exact["hits"] == r["hits"]


async def test_search_with_the_embedder_up_is_not_degraded(ctx, call):
    assert (await call("search", query="vacation"))["degraded"] is None
