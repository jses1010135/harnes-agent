import pytest

from agentknow.app.errors import ToolError
from agentknow.modules.code import index

from samples import SRC, UTIL  # noqa: F401 (other tests import them from here)


async def add(ctx, call, run_jobs, repo, name="billing", **args):
    await call("code_add_repo", name=name, path=str(repo), **args)
    await run_jobs(ctx)


async def refresh(ctx, call, run_jobs, prefix="code://billing"):
    await call("index_refresh", uri_prefix=prefix)
    await run_jobs(ctx)


async def neighbors(ctx, uri, rel):
    return {e["dst_uri"] for e in await ctx.storage.get_neighbors(uri, rel=rel, limit=1000)}


async def children(ctx, uri):
    return [i["uri"] for i in (await ctx.storage.list_children(uri, limit=1000))["items"]]


async def test_index_repo_builds_items_edges_ast(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"src/invoice.py": SRC, "src/util.py": b"def fmt(x):\n    return str(x)\n", "README.md": b"x"})
    await call("code_add_repo", name="billing", path=str(repo))
    await run_jobs(ctx)
    assert (await ctx.storage.get_item("code://billing/src/invoice.py#Invoice.total"))["l0"] == "def total(self):"
    out = {e["dst_uri"] for e in await ctx.storage.get_neighbors("code://billing/src/invoice.py#Invoice.total", rel="calls")}
    assert {"code://billing/src/util.py#fmt", "code://billing/src/invoice.py#Invoice.sum"} <= out
    fid = (await ctx.storage.get_item("code://billing/src/invoice.py"))["file_id"]
    assert (await ctx.storage.get_ast(fid))["ast_data"]["t"] == "module"
    assert (await call("index_status", module="code"))["unsupported"] >= 1      # README.md


async def test_reindex_after_change_replaces_symbols(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"def old():\n    pass\n"}); await call("code_add_repo", name="r", path=str(repo)); await run_jobs(ctx)
    (repo / "a.py").write_bytes(b"def new():\n    pass\n"); await call("index_refresh", uri_prefix="code://r"); await run_jobs(ctx)
    assert await ctx.storage.get_item("code://r/a.py#old") is None and await ctx.storage.get_item("code://r/a.py#new")


async def test_items_tree_and_summaries(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"src/invoice.py": SRC, "src/util.py": UTIL, "README.md": b"x"})
    await add(ctx, call, run_jobs, repo)
    top = await ctx.storage.get_item("code://billing")
    assert (top["kind"], top["parent_uri"]) == ("repo", None)
    assert await children(ctx, "code://billing") == ["code://billing/src"]  # no README item
    assert (await ctx.storage.get_item("code://billing/src"))["kind"] == "directory"
    assert await children(ctx, "code://billing/src") == [
        "code://billing/src/invoice.py", "code://billing/src/util.py"]
    util = await ctx.storage.get_item("code://billing/src/util.py")
    assert (util["kind"], util["l0"], util["l1"]) == ("file", "Formatting.", "def fmt(x):")
    invoice = await ctx.storage.get_item("code://billing/src/invoice.py")
    assert invoice["l0"] == "invoice.py"
    assert invoice["l1"] == "class Invoice:\ndef total(self):\ndef sum(self):"
    assert invoice["metadata"]["language"] == "python"
    cls = await ctx.storage.get_item("code://billing/src/invoice.py#Invoice")
    assert (cls["kind"], cls["parent_uri"], cls["l1"]) == (
        "class", "code://billing/src/invoice.py", "class Invoice:\nBill.")
    assert cls["span"] == {"start_line": 3, "end_line": 8}
    assert cls["metadata"] == {"language": "python", "kind": "class", "doc": "Bill."}
    method = await ctx.storage.get_item("code://billing/src/invoice.py#Invoice.sum")
    assert (method["kind"], method["parent_uri"], method["file_id"]) == (
        "method", "code://billing/src/invoice.py#Invoice", invoice["file_id"])
    [info] = [f for f in await ctx.storage.list_files("billing") if f["file_name"] == "util.py"]
    assert info["index_status"] == "indexed"


async def test_contains_and_imports_edges(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({
        "src/invoice.py": SRC, "src/util.py": UTIL,
        "src/pkg/__init__.py": b"", "src/pkg/mod.py": b"def a():\n    pass\n",
        "src/pkg/use.py": b"from . import mod\nfrom .mod import a as b\nimport os\n"
                          b"def f():\n    mod.a()\n    b()\n    os.getcwd()\n"})
    await add(ctx, call, run_jobs, repo)
    f = "code://billing/src/invoice.py"
    assert await neighbors(ctx, f, "contains") == {f + "#Invoice"}
    assert await neighbors(ctx, f + "#Invoice", "contains") == {
        f + "#Invoice.total", f + "#Invoice.sum"}
    assert await neighbors(ctx, f, "imports") == {"code://billing/src/util.py"}
    use = "code://billing/src/pkg/use.py"
    assert await neighbors(ctx, use, "imports") == {"code://billing/src/pkg/mod.py"}
    assert await neighbors(ctx, use + "#f", "calls") == {"code://billing/src/pkg/mod.py#a"}


async def test_symbols_are_searchable_and_readable(ctx, repo_factory, run_jobs, call):
    body = "".join(f"    x{n} = {n}\n" for n in range(170))
    repo = repo_factory({"big.py": f"def big():\n{body}    return needle\n".encode()})
    await add(ctx, call, run_jobs, repo, name="r")
    hits = (await call("search", query="needle", modules=["code"], mode="exact"))["hits"]
    assert [h["uri"] for h in hits] == ["code://r/big.py#big"]
    read = await call("read", uri="code://r/big.py#big", level="l2")
    assert read["content"].startswith("def big():") and read["content"].endswith("return needle")
    chunks = [h for h in await ctx.storage.search_fts("x0 x100 needle", limit=10)]
    assert sorted(c["span"]["start_line"] for c in chunks) == [1, 81, 161]
    assert all(c["span"]["end_line"] - c["span"]["start_line"] < 80 for c in chunks)


async def test_index_repo_only_queues_files(ctx, repo_factory, call):
    repo = repo_factory({"a.py": b"x = 1\n", "b.py": b"y = 2\n"})
    await call("code_add_repo", name="r", path=str(repo))
    job = await ctx.storage.claim_job("t")
    await index.handle_index_repo(ctx, job["payload"])
    await ctx.storage.complete_job(job["id"])
    kinds = []
    while (job := await ctx.storage.claim_job("t")) is not None:
        kinds.append((job["kind"], job["priority"]))
        await ctx.storage.complete_job(job["id"])
    assert kinds == [("index_file", 10), ("index_file", 10)]
    assert await ctx.storage.get_item("code://r/a.py") is None


async def test_skipped_folders(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({
        "a.py": b"", ".git/x.py": b"", "__pycache__/y.py": b"", "node_modules/z.py": b"",
        ".venv/w.py": b"", "pkg/__pycache__/v.py": b""})
    await add(ctx, call, run_jobs, repo, name="r")
    assert [f["file_name"] for f in await ctx.storage.list_files("r")] == ["a.py"]
    assert await children(ctx, "code://r") == ["code://r/a.py"]


async def test_deleted_file_and_empty_folder_are_removed(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"src/invoice.py": SRC, "src/util.py": UTIL, "lib/x.py": b"def x():\n    pass\n"})
    await add(ctx, call, run_jobs, repo)
    (repo / "src/util.py").unlink()
    (repo / "lib/x.py").unlink()
    await refresh(ctx, call, run_jobs)
    assert await ctx.storage.get_item("code://billing/src/util.py") is None
    assert await ctx.storage.get_item("code://billing/src/util.py#fmt") is None
    assert await ctx.storage.get_item("code://billing/lib") is None
    assert await children(ctx, "code://billing") == ["code://billing/src"]
    assert [f["file_name"] for f in await ctx.storage.list_files("billing")] == ["invoice.py"]


async def test_deleting_a_file_leaves_its_prefix_sibling(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"def one():\n    pass\n", "a.py.py": b"def two():\n    pass\n"})
    await add(ctx, call, run_jobs, repo, name="r")
    (repo / "a.py").unlink()
    await refresh(ctx, call, run_jobs, "code://r")
    assert await ctx.storage.get_item("code://r/a.py#one") is None
    assert (await ctx.storage.get_item("code://r/a.py.py#two"))["kind"] == "function"
    assert await neighbors(ctx, "code://r/a.py.py", "contains") == {"code://r/a.py.py#two"}
    with pytest.raises(ToolError) as e:
        await call("read", uri="code://r/a.py")
    assert e.value.code == "NOT_FOUND"


async def test_reindexing_keeps_a_sibling_files_edges(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"def one():\n    pass\n", "a.py.py": b"def two():\n    pass\n"})
    await add(ctx, call, run_jobs, repo, name="r")
    (repo / "a.py").write_bytes(b"def three():\n    pass\n")
    await refresh(ctx, call, run_jobs, "code://r")
    assert await neighbors(ctx, "code://r/a.py.py", "contains") == {"code://r/a.py.py#two"}
    assert await neighbors(ctx, "code://r/a.py", "contains") == {"code://r/a.py#three"}


async def test_a_removed_symbol_leaves_its_prefix_sibling(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"class Foo:\n    def m(self):\n        pass\n"
                                 b"def FooBar():\n    pass\n"})
    await add(ctx, call, run_jobs, repo, name="r")
    (repo / "a.py").write_bytes(b"def FooBar():\n    needle()\n")
    await refresh(ctx, call, run_jobs, "code://r")
    assert (await ctx.storage.get_item("code://r/a.py#FooBar"))["kind"] == "function"
    assert await ctx.storage.get_item("code://r/a.py#Foo.m") is None
    with pytest.raises(ToolError) as e:
        await call("read", uri="code://r/a.py#Foo")
    assert e.value.code == "NOT_FOUND"
    assert await children(ctx, "code://r/a.py") == ["code://r/a.py#FooBar"]
    hits = (await call("search", query="needle", modules=["code"], mode="exact"))["hits"]
    assert [h["uri"] for h in hits] == ["code://r/a.py#FooBar"]


async def test_a_large_file_is_split_into_batches(ctx, repo_factory, run_jobs, call, monkeypatch):
    batches, real = [], ctx.storage.batch
    monkeypatch.setattr(ctx.storage, "batch", lambda: batches.append(1) or real())
    repo = repo_factory({"many.py": "".join(f"def f{n}():\n    pass\n" for n in range(300)).encode(),
                         "one.py": SRC})
    await add(ctx, call, run_jobs, repo, name="r")
    assert len(batches) == 4  # the repo item; 600-odd ops for many.py; one.py
    assert await ctx.storage.get_item("code://r/many.py#f299") is not None
    assert len(await neighbors(ctx, "code://r/many.py", "contains")) == 300
    statuses = {f["file_name"]: f["index_status"] for f in await ctx.storage.list_files("r")}
    assert statuses == {"many.py": "indexed", "one.py": "indexed"}


async def test_a_failed_batch_leaves_the_file_pending(ctx, repo_factory, run_jobs, call, monkeypatch):
    repo = repo_factory({"many.py": "".join(f"def f{n}():\n    pass\n" for n in range(300)).encode()})
    await call("code_add_repo", name="r", path=str(repo))
    real, sent = ctx.storage.batch, []

    def failing():
        sent.append(1)
        if len(sent) == 3:  # after the repo item and the first half of many.py
            raise RuntimeError("L4 went away")
        return real()

    monkeypatch.setattr(ctx.storage, "batch", failing)
    with pytest.raises(RuntimeError):
        await run_jobs(ctx)
    assert await ctx.storage.get_item("code://r/many.py#f0") is not None
    [info] = await ctx.storage.list_files("r")
    assert info["index_status"] == "pending"
    assert await ctx.storage.get_ast(info["file_id"]) is None


async def test_a_new_file_that_failed_half_way_and_was_deleted_leaves_nothing(
        ctx, repo_factory, run_jobs, call, monkeypatch):
    repo = repo_factory({"many.py": "".join(f"def f{n}():\n    pass\n" for n in range(300)).encode()})
    await call("code_add_repo", name="r", path=str(repo))
    real, sent = ctx.storage.batch, []

    def failing():
        sent.append(1)
        if len(sent) == 3:  # after the repo item and the first half of many.py
            raise RuntimeError("L4 went away")
        return real()

    monkeypatch.setattr(ctx.storage, "batch", failing)
    with pytest.raises(RuntimeError):
        await run_jobs(ctx)
    monkeypatch.setattr(ctx.storage, "batch", real)
    assert await ctx.storage.get_item("code://r/many.py#f0") is not None
    (repo / "many.py").unlink()
    await refresh(ctx, call, run_jobs, "code://r")
    assert await ctx.storage.get_item("code://r/many.py#f0") is None
    assert await ctx.storage.get_item("code://r/many.py") is None
    assert await children(ctx, "code://r") == []
    hits = await ctx.storage.search_fts("pass", module="code", limit=10)
    assert hits == []


async def test_syntax_errors_are_indexed_and_reported(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"bad.py": b"def f(:\n    pass\ndef g():\n    pass\n"})
    await add(ctx, call, run_jobs, repo, name="r")
    errors = (await call("index_status", module="code"))["ast_errors"]
    assert [e["file_path"] for e in errors] == [str(repo / "bad.py")]
    assert (await ctx.storage.list_files("r"))[0]["index_status"] == "indexed"


async def test_languages_without_python_are_unsupported(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"def f():\n    pass\n"})
    await add(ctx, call, run_jobs, repo, name="r", languages=["go"])
    assert (await ctx.storage.list_files("r"))[0]["index_status"] == "unsupported"
    assert await ctx.storage.get_item("code://r/a.py") is None


async def test_a_pending_file_is_queued_again(ctx, repo_factory, call):
    repo = repo_factory({"a.py": b"x = 1\n"})
    await call("code_add_repo", name="r", path=str(repo))
    job = await ctx.storage.claim_job("t")
    await index.handle_index_repo(ctx, job["payload"])
    await ctx.storage.complete_job(job["id"])
    job = await ctx.storage.claim_job("t")  # index_file: give up on it
    await ctx.storage.fail_job(job["id"], "boom", max_attempts=1)
    await call("index_refresh", uri_prefix="code://r")
    job = await ctx.storage.claim_job("t")
    await index.handle_index_repo(ctx, job["payload"])
    await ctx.storage.complete_job(job["id"])
    job = await ctx.storage.claim_job("t")
    [info] = await ctx.storage.list_files("r")
    assert (job["kind"], job["payload"]) == ("index_file", {"file_id": info["file_id"]})


async def test_source_remove_drops_the_repo(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"src/invoice.py": SRC, "src/util.py": UTIL})
    await add(ctx, call, run_jobs, repo)
    assert (await call("source_remove", uri_prefix="code://billing"))["removed"] == 8
    assert await ctx.storage.list_files("billing") == []
    assert await ctx.storage.get_neighbors("code://billing/src/invoice.py", rel="imports") == []


async def test_a_missing_folder_keeps_the_index(ctx, repo_factory, run_jobs, call, tmp_path):
    repo = repo_factory({"a.py": b"def f():\n    pass\n"})
    await add(ctx, call, run_jobs, repo, name="r")
    repo.rename(tmp_path / "moved")
    await call("index_refresh", uri_prefix="code://r")
    with pytest.raises(ToolError) as e:
        await run_jobs(ctx)
    assert e.value.code == "NOT_FOUND"
    assert await ctx.storage.get_item("code://r/a.py#f") is not None


async def test_the_file_items_hash_always_matches_the_stored_ast(ctx, repo_factory, run_jobs, call,
                                                               monkeypatch):
    many = "".join(f"def f{n}():\n    pass\n" for n in range(300))
    repo = repo_factory({"many.py": many.encode()})
    await add(ctx, call, run_jobs, repo, name="r")
    old = await ctx.storage.get_item("code://r/many.py")
    (repo / "many.py").write_bytes((many + "def extra():\n    pass\n").encode())
    await call("index_refresh", uri_prefix="code://r")
    real, sent = ctx.storage.batch, []

    def failing():
        sent.append(1)
        if len(sent) == 3:  # index_repo's, then the file's first; this is its last
            raise RuntimeError("L4 went away")
        return real()

    monkeypatch.setattr(ctx.storage, "batch", failing)
    with pytest.raises(RuntimeError):
        await run_jobs(ctx)
    item = await ctx.storage.get_item("code://r/many.py")
    assert item["content_hash"] == old["content_hash"]
    assert (await ctx.storage.get_ast(item["file_id"]))["content_hash"] == item["content_hash"]


async def test_a_changed_unsupported_file_is_not_queued_again(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"x = 1\n", "README.md": b"one"})
    await add(ctx, call, run_jobs, repo, name="r")
    (repo / "README.md").write_bytes(b"two, longer")
    for _ in range(2):
        await call("index_refresh", uri_prefix="code://r")
        job = await ctx.storage.claim_job("t")
        await index.handle_index_repo(ctx, job["payload"])
        await ctx.storage.complete_job(job["id"])
        assert await ctx.storage.claim_job("t") is None
    paths = [str(repo / "a.py"), str(repo / "README.md")]
    assert (await ctx.storage.detect_changes("r", paths))["modified"] == []
    statuses = {f["file_name"]: f["index_status"] for f in await ctx.storage.list_files("r")}
    assert statuses == {"a.py": "indexed", "README.md": "unsupported"}


async def test_import_of_a_submodule_binds_the_package_name(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({
        "a/__init__.py": b"def x():\n    pass\n", "a/b.py": b"def y():\n    pass\n",
        "use.py": b"import a.b\ndef f():\n    a.x()\n    a.b.y()\n"})
    await add(ctx, call, run_jobs, repo, name="r")
    assert await neighbors(ctx, "code://r/use.py#f", "calls") == {
        "code://r/a/__init__.py#x", "code://r/a/b.py#y"}


async def test_a_link_out_of_the_repo_is_not_indexed(ctx, repo_factory, run_jobs, call, tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret.py").write_bytes(b"def secret():\n    pass\n")
    repo = repo_factory({"a.py": b"x = 1\n"})
    (repo / "link.py").symlink_to(tmp_path / "outside" / "secret.py")
    (repo / "linked").symlink_to(tmp_path / "outside", target_is_directory=True)
    await add(ctx, call, run_jobs, repo, name="r")
    assert [f["file_name"] for f in await ctx.storage.list_files("r")] == ["a.py"]
    assert await children(ctx, "code://r") == ["code://r/a.py"]


async def test_inherits_edges(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({
        "base.py": b"class Base:\n    pass\nclass Mixin:\n    pass\n",
        "a.py": b"import base\nfrom base import Base as B0\n"
                b"class A(B0):\n    pass\nclass C(A, base.Mixin, Unknown):\n    pass\n"
                b"class Outer:\n    class Inner(A):\n        pass\n"})
    await add(ctx, call, run_jobs, repo)
    a = "code://billing/a.py#"
    assert await neighbors(ctx, a + "A", "inherits") == {"code://billing/base.py#Base"}
    assert await neighbors(ctx, a + "C", "inherits") == {
        a + "A", "code://billing/base.py#Mixin"}
    assert await neighbors(ctx, a + "Outer.Inner", "inherits") == {a + "A"}
    r = await call("code_symbol", uri=a + "C", relations=["inherits"], depth=2)
    assert [e["uri"] for e in r["relations"]["inherits"]] == [
        a + "A", "code://billing/base.py#Mixin", "code://billing/base.py#Base"]
