import base64
import io

import pytest
from pypdf import PdfWriter

from agentknow.modules.docs import index
from agentknow.modules.docs.parse import parse_document


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


async def uris(call, query, **args):
    return [h["uri"] for h in (await call("search", query=query, modules=["docs"], **args))["hits"]]


async def add_folder(ctx, call, run_jobs, folder, files, collection="hr"):
    folder.mkdir(exist_ok=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    await call("docs_add", collection=collection, path=str(folder))
    await run_jobs(ctx)


async def refresh(ctx, call, run_jobs, prefix="doc://hr"):
    await call("index_refresh", uri_prefix=prefix)
    await run_jobs(ctx)


# --- parse ---

def test_parse_markdown_sections():
    secs = parse_document("a.md", "# 請假\n內容一\n## 病假\n內容二\n".encode())
    assert [s["title"] for s in secs] == ["請假", "病假"]
    assert secs[1]["body"] == "## 病假\n內容二"
    assert secs[1]["span"] == {"start_line": 3, "end_line": 4}


def test_parse_markdown_preamble_fences_bom_and_crlf():
    data = "\ufeffintro\r\n\r\n# One #\r\n```\r\n# not a heading\r\n```\r\n".encode()
    secs = parse_document("a.MD", data)
    assert [s["title"] for s in secs] == ["a.MD", "One"]
    assert "# not a heading" in secs[1]["body"] and "\r" not in secs[1]["body"]
    assert parse_document("e.md", b"  \n") == []


def test_parse_text_in_1500_character_sections():
    secs = parse_document("a.txt", ("字" * 3100).encode())
    assert [len(s["body"]) for s in secs] == [1500, 1500, 100]
    assert secs[1]["span"] == {"start": 1500, "end": 3000}


def test_parse_pdf_one_section_per_page():
    writer, out = PdfWriter(), io.BytesIO()
    writer.add_blank_page(200, 200)
    writer.add_blank_page(200, 200)
    writer.write(out)
    assert [s["span"] for s in parse_document("a.pdf", out.getvalue())] == [
        {"page": 1}, {"page": 2}]


def test_parse_unsupported_suffix():
    with pytest.raises(ValueError):
        parse_document("a.docx", b"x")


# --- index ---

async def test_index_docs_then_search(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"
    await add_folder(ctx, call, run_jobs, d, {"leave.md": "# 請假\n員工請假需提前三天申請\n"})
    hits = (await call("search", query="請假", modules=["docs"]))["hits"]
    assert hits[0]["uri"] == "doc://hr/leave.md#s1"
    (d / "leave.md").unlink()
    await refresh(ctx, call, run_jobs)
    assert await uris(call, "請假") == []
    assert await ctx.storage.list_files("hr") == []


async def test_index_builds_the_tree(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"
    (d / "sub").mkdir(parents=True)
    await add_folder(ctx, call, run_jobs, d, {"sub/a.md": "# A\nx\n## B\ny\n"})

    async def children(uri):
        return [c["uri"] for c in (await call("browse", uri=uri))["children"]]

    assert await children("doc://") == ["doc://hr"]
    assert await children("doc://hr") == ["doc://hr/sub/a.md"]
    assert await children("doc://hr/sub/a.md") == ["doc://hr/sub/a.md#s1", "doc://hr/sub/a.md#s2"]
    item = await ctx.storage.get_item("doc://hr/sub/a.md")
    assert (item["kind"], item["l0"], item["l1"]) == ("document", "A", "A\nB")
    assert (await call("read", uri="doc://hr/sub/a.md#s2", level="l2"))["content"] == "## B\ny"
    [info] = await ctx.storage.list_files("hr")
    assert info["index_status"] == "indexed" and item["file_id"] == info["file_id"]


async def test_reindex_a_modified_file_drops_old_sections(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"
    await add_folder(ctx, call, run_jobs, d, {"a.md": "# one\nalpha\n# two\nbeta\n"})
    (d / "a.md").write_text("# one\ngamma delta\n", encoding="utf-8")
    await refresh(ctx, call, run_jobs)
    assert await ctx.storage.get_item("doc://hr/a.md#s2") is None
    assert await uris(call, "gamma", mode="exact") == ["doc://hr/a.md#s1"]
    assert await uris(call, "alpha", mode="exact") == []


async def test_a_large_document_is_written_in_several_batches(
        ctx, call, tmp_path, run_jobs, monkeypatch):
    monkeypatch.setattr(index, "_MAX_OPS", 10)
    text = "".join(f"# h{n}\nword{n}\n" for n in range(20))
    await add_folder(ctx, call, run_jobs, tmp_path / "hr", {"a.md": text})
    assert await uris(call, "word19", mode="exact") == ["doc://hr/a.md#s20"]
    assert (await ctx.storage.list_files("hr"))[0]["index_status"] == "indexed"


async def test_a_document_is_written_in_one_batch(ctx, call, tmp_path, run_jobs, monkeypatch):
    batches, real = [], ctx.storage.batch
    monkeypatch.setattr(ctx.storage, "batch", lambda: batches.append(1) or real())
    text = "".join(f"# h{n}\n" + "word " * 200 + "\n" for n in range(100))
    await add_folder(ctx, call, run_jobs, tmp_path / "hr", {"a.md": text})
    assert len(batches) == 1


async def test_long_sections_are_chunked_with_overlap(ctx, call, tmp_path, run_jobs):
    text = "# t\n" + "x " * 420 + "needle " + "y " * 400
    await add_folder(ctx, call, run_jobs, tmp_path / "hr", {"a.md": text})
    assert [len(c) for c in index.chunk_texts("a" * 1500)] == [800, 800]
    assert await uris(call, "needle", mode="exact") == ["doc://hr/a.md#s1"]


async def test_unsupported_and_hidden_files(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"
    await add_folder(ctx, call, run_jobs, d, {"a.docx": "x", ".hidden.md": "# h", "#x.md": "# x"})
    [info] = await ctx.storage.list_files("hr")
    assert (info["file_name"], info["index_status"]) == ("a.docx", "unsupported")
    assert (await call("index_status", module="docs"))["unsupported"] == 1


async def test_links_out_of_the_folder_are_not_indexed(ctx, call, tmp_path, run_jobs):
    (tmp_path / "secret.md").write_text("# secret", encoding="utf-8")
    d = tmp_path / "hr"
    d.mkdir()
    (d / "link.md").symlink_to(tmp_path / "secret.md")
    await add_folder(ctx, call, run_jobs, d, {})
    assert await ctx.storage.list_files("hr") == []


async def test_a_missing_folder_keeps_the_index(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"
    await add_folder(ctx, call, run_jobs, d, {"a.md": "# alpha"})
    d.rename(tmp_path / "moved")
    await call("index_refresh", uri_prefix="doc://hr")
    with pytest.raises(Exception, match="no such"):
        await run_jobs(ctx)
    assert await uris(call, "alpha") == ["doc://hr/a.md#s1"]


# Ruling L5: L4 deletes by prefix only.
async def test_deleting_a_file_leaves_its_prefix_sibling(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"
    await add_folder(ctx, call, run_jobs, d, {
        "a.md": "# one\nalpha\n", "a.md.txt": "beta", "a.md.bak": "bak"})
    (d / "a.md").unlink()
    await refresh(ctx, call, run_jobs)
    assert await uris(call, "alpha", mode="exact") == []
    assert await uris(call, "beta", mode="exact") == ["doc://hr/a.md.txt#s1"]
    assert await ctx.storage.get_item("doc://hr/a.md.txt") is not None
    listed = [c["uri"] for c in (await call("browse", uri="doc://hr"))["children"]]
    assert listed == ["doc://hr/a.md.txt"]
    with pytest.raises(Exception, match="no item"):
        await call("read", uri="doc://hr/a.md")


# --- uploads ---

async def test_upload_index_and_replace(ctx, call, run_jobs):
    r = await call("docs_add", collection="up", file_name="n.md", content_base64=b64("# alpha"))
    assert r["uri"] == "doc://up/n.md" and isinstance(r["job_id"], int)
    await run_jobs(ctx)
    assert await uris(call, "alpha", mode="exact") == ["doc://up/n.md#s1"]
    await call("docs_add", collection="up", file_name="m.txt", content_base64=b64("gamma"))
    await call("docs_add", collection="up", file_name="n.md", content_base64=b64("# beta"))
    await run_jobs(ctx)
    await refresh(ctx, call, run_jobs, "doc://up")
    assert await uris(call, "alpha", mode="exact") == []
    assert await uris(call, "beta", mode="exact") == ["doc://up/n.md#s1"]
    assert await uris(call, "gamma", mode="exact") == ["doc://up/m.txt#s1"]
    assert await call("source_remove", uri_prefix="doc://up") == {"removed": 5}
    assert await uris(call, "beta") == []
    assert await ctx.storage.load_json("sources") == {"repos": [], "docs": []}


async def test_config_folder_is_indexed(ctx, call, cfg_with_config_docs, run_jobs):
    (cfg_with_config_docs.docs[0].path / "a.md").write_text("# alpha", encoding="utf-8")
    await refresh(ctx, call, run_jobs, "doc://configured")
    assert await uris(call, "alpha") == ["doc://configured/a.md#s1"]
