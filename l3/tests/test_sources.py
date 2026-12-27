import asyncio

import pytest

from agentknow.app.errors import ToolError
from agentknow.config import DatabaseConfig
from agentknow.modules import sources
from agentknow.modules.db.adapters import make_adapters
from agentknow.tools import build_registry


async def code_of(awaitable):
    with pytest.raises(ToolError) as e:
        await awaitable
    return e.value.code


@pytest.fixture
def outside(tmp_path_factory):
    return tmp_path_factory.mktemp("outside")


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "d").mkdir()
    return str(tmp_path / "d")


async def test_docs_add_path_not_allowed(call, outside, tmp_path):
    assert await code_of(call("docs_add", collection="hr", path=str(outside))) \
        == "PATH_NOT_ALLOWED"
    (tmp_path / "out").symlink_to(outside)
    for path in (tmp_path / "out", tmp_path / ".." / outside.name, outside / "nope"):
        assert await code_of(call("docs_add", collection="hr", path=str(path))) \
            == "PATH_NOT_ALLOWED"
    assert await code_of(call("code_add_repo", name="r", path=str(outside))) == "PATH_NOT_ALLOWED"


async def test_add_bad_paths(call, tmp_path):
    (tmp_path / "f").write_bytes(b"x")
    assert await code_of(call("docs_add", collection="hr", path=str(tmp_path / "no"))) == "NOT_FOUND"
    for path in (str(tmp_path / "f"), "relative/dir", "a\x00b"):
        assert await code_of(call("docs_add", collection="hr", path=path)) == "INVALID_ARGUMENT"


@pytest.mark.parametrize("args", [
    {},
    {"path": "/x", "file_name": "a.md", "content_base64": "eA=="},
    {"file_name": "a.md"},
    {"content_base64": "eA=="},
    {"file_name": "a.md", "content_base64": "!!"},
    {"file_name": "../a.md", "content_base64": "eA=="},
    {"file_name": "a#1.md", "content_base64": "eA=="},
    {"file_name": "CON.md", "content_base64": "eA=="},
    {"file_name": "a.exe", "content_base64": "eA=="},
])
async def test_docs_add_requires_exactly_one_source(call, args):
    assert await code_of(call("docs_add", collection="hr", **args)) == "INVALID_ARGUMENT"


@pytest.mark.parametrize("name", ["", "a/b", "a#b", ".", "..", "...", " a"])
async def test_bad_source_names(call, folder, name):
    assert await code_of(call("docs_add", collection=name, path=folder)) == "INVALID_ARGUMENT"
    assert await code_of(call("code_add_repo", name=name, path=folder)) == "INVALID_ARGUMENT"


async def test_code_add_repo(ctx, call, folder):
    r = await call("code_add_repo", name="app", path=folder, editable=True)
    assert r["uri"] == "code://app"
    job = await ctx.storage.claim_job("t")
    assert (job["id"], job["module"], job["kind"], job["payload"], job["priority"]) == (
        r["job_id"], "code", "index_repo", {"repo": "app"}, 10)
    [repo] = (await sources.list_sources(ctx))["repos"]
    assert repo == {"name": "app", "path": folder, "languages": ["python"], "branch": None,
                    "editable": True, "origin": "tool"}
    assert await code_of(call("code_add_repo", name="app", path=folder)) == "CONFLICT"
    assert await code_of(call("docs_add", collection="app", path=folder)) == "CONFLICT"


async def test_add_conflicts_with_a_configured_name(call, cfg_with_config_docs, folder):
    assert await code_of(call("docs_add", collection="configured", path=folder)) == "CONFLICT"
    assert await code_of(call(
        "docs_add", collection="configured", file_name="a.md", content_base64="eA==")) == "CONFLICT"


async def test_concurrent_adds_are_all_kept(ctx, call, folder):
    await asyncio.gather(*(call("code_add_repo", name=f"r{n}", path=folder) for n in range(5)))
    assert len((await sources.list_sources(ctx))["repos"]) == 5


async def test_index_refresh(ctx, call, cfg, folder, monkeypatch):
    cfg.databases = [DatabaseConfig(name="erp", type="sqlite", dsn_env="X")]
    await call("code_add_repo", name="app", path=folder)
    await call("docs_add", collection="app2", path=folder)
    while job := await ctx.storage.claim_job("t"):
        await ctx.storage.complete_job(job["id"])

    async def kinds(prefix):
        jobs = (await call("index_refresh", uri_prefix=prefix))["jobs"]
        found = []
        while job := await ctx.storage.claim_job("t"):
            found.append((job["kind"], job["payload"]))
            await ctx.storage.complete_job(job["id"])
        assert len(found) == len(jobs)
        return found

    assert await kinds("code://app") == [("index_repo", {"repo": "app"})]
    assert await kinds("code://app/x.py#f") == [("index_repo", {"repo": "app"})]
    assert await kinds("doc://") == [("index_docs", {"collection": "app2"})]
    assert await kinds("db://erp/main") == [("introspect_db", {"source": "erp"})]
    for missing in ("code://ap", "doc://app", "mem://x", "nonsense"):
        assert await code_of(call("index_refresh", uri_prefix=missing)) == "NOT_FOUND"
    cfg.modules.docs = False
    assert await code_of(call("index_refresh", uri_prefix="doc://app2")) == "MODULE_DISABLED"


async def test_source_remove_only_tool_sources(call, cfg_with_config_docs):
    with pytest.raises(ToolError) as e:
        await call("source_remove", uri_prefix="doc://configured")
    assert e.value.code == "INVALID_ARGUMENT" and "server.yaml" in e.value.hint


async def test_source_remove_names_a_whole_source(call, folder):
    await call("docs_add", collection="hr", path=folder)
    assert await code_of(call("source_remove", uri_prefix="doc://hr/a.md")) == "INVALID_ARGUMENT"
    for prefix in ("doc://", "doc://h", "code://hr"):
        assert await code_of(call("source_remove", uri_prefix=prefix)) == "NOT_FOUND"
    await call("source_remove", uri_prefix="doc://hr/")
    assert await code_of(call("source_remove", uri_prefix="doc://hr")) == "NOT_FOUND"


async def test_source_remove_leaves_prefix_siblings(ctx, call, tmp_path, run_jobs):
    for name in ("hr", "hr2"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.md").write_text(f"# {name}word", encoding="utf-8")
        await call("docs_add", collection=name, path=str(tmp_path / name))
    await run_jobs(ctx)
    assert (await call("source_remove", uri_prefix="doc://hr"))["removed"] == 3
    assert [c["uri"] for c in (await call("browse", uri="doc://"))["children"]] == ["doc://hr2"]
    assert (await call("search", query="hr2word", mode="exact"))["hits"]
    assert await code_of(call("read", uri="doc://hr")) == "NOT_FOUND"
    assert await ctx.storage.list_files("hr") == []
    assert await call("source_remove", uri_prefix="doc://hr2") == {"removed": 3}


async def test_removed_source_jobs_do_nothing(ctx, call, folder, run_jobs):
    await call("docs_add", collection="hr", path=folder)
    await call("source_remove", uri_prefix="doc://hr")
    await run_jobs(ctx)
    assert await ctx.storage.get_item("doc://hr") is None


def test_admin_tools_and_modules(cfg):
    specs = {s.name: s for s in build_registry(cfg).for_endpoint("admin-mcp")}
    wanted = {"code_add_repo": "code", "docs_add": "docs",
              "index_refresh": "core", "source_remove": "core"}
    for name, module in wanted.items():
        assert specs[name].module == module and specs[name].profiles == {"admin_only"}


# --- the index of a source dropped from server.yaml (final review, item 3) ---

@pytest.fixture
async def dropped(ctx, cfg, tmp_path, monkeypatch, run_jobs, call):
    """A repo "r", a docs folder "manual" and a database "erp" of server.yaml, indexed,
    then taken out of the config; a tool-added repo "kept" stays."""
    import sqlite3
    from agentknow.config import DocsConfig, RepoConfig
    for folder, name, data in (("repo", "a.py", b"def f():\n    pass\n"),
                               ("manual", "a.md", b"# Alpha\n\nbody\n"),
                               ("kept", "k.py", b"def k():\n    pass\n")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).write_bytes(data)
    conn = sqlite3.connect(tmp_path / "erp.db")
    conn.execute("create table orders(id integer)")
    conn.close()
    monkeypatch.setenv("L3_S_ERP", str(tmp_path / "erp.db"))
    cfg.repos = [RepoConfig(name="r", path=tmp_path / "repo")]
    cfg.docs = [DocsConfig(collection="manual", path=tmp_path / "manual")]
    cfg.databases = [DatabaseConfig(name="erp", type="sqlite", dsn_env="L3_S_ERP")]
    ctx.db.update(make_adapters(cfg))
    await call("code_add_repo", name="kept", path=str(tmp_path / "kept"))
    await sources.queue_configured(ctx)
    await run_jobs(ctx)
    for uri in ("code://r/a.py#f", "doc://manual/a.md#s1", "db://erp/main/orders",
                "code://kept/k.py#k"):
        assert await ctx.storage.get_item(uri) is not None, uri
    cfg.repos, cfg.docs, cfg.databases = [], [], []
    return ctx


@pytest.mark.parametrize("root, inside, category", [
    ("code://r", "code://r/a.py#f", "code"),
    ("doc://manual", "doc://manual/a.md#s1", "doc"),
    ("db://erp", "db://erp/main/orders", None),
])
async def test_source_remove_takes_the_index_of_a_dropped_source(
        dropped, call, root, inside, category):
    name = root.partition("://")[2]
    assert (await call("source_remove", uri_prefix=root))["removed"] >= 2
    assert await dropped.storage.get_item(root) is None
    assert await dropped.storage.get_item(inside) is None
    assert [f for f in await dropped.storage.list_files(name) if f["category"] == category] == []
    assert await code_of(call("source_remove", uri_prefix=root)) == "NOT_FOUND"
    assert await dropped.storage.get_item("code://kept/k.py#k") is not None


async def test_only_the_root_of_a_dropped_source_can_be_removed(dropped, call):
    for prefix in ("code://r/a.py", "doc://manual/a.md", "db://erp/main"):
        assert await code_of(call("source_remove", uri_prefix=prefix)) == "INVALID_ARGUMENT"
    for prefix in ("code://", "code://x", "doc://r", "mem://r", "code://kept/k.py#k"):
        assert await code_of(call("source_remove", uri_prefix=prefix)) in (
            "NOT_FOUND", "INVALID_ARGUMENT")
    assert await dropped.storage.get_item("code://r/a.py#f") is not None
