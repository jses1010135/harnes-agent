import asyncio
import hashlib
import json
import os
import uuid

import pytest

from agentknow.app.errors import ToolError
from agentknow.tools import build_registry
from ctxstore_client import (
    AsyncBatchBuilder,
    StorageBusyError,
    StorageTimeoutError,
    StorageUnavailableError,
)
from samples import SRC, UTIL

U = "code://billing/src/invoice.py#Invoice.sum"
INVOICE = "src/invoice.py"


async def _raise_storage_busy(self, exc_type, exc, traceback):
    raise StorageBusyError("busy")


async def error(call, name, **args) -> str:
    with pytest.raises(ToolError) as e:
        await call(name, **args)
    return e.value.code


@pytest.fixture
async def indexed_readonly_repo(indexed):
    repo = await indexed({"a.py": b"def f():\n    pass\n"}, name="ro", editable=False)
    repo.symbol = "code://ro/a.py#f"
    return repo


# --- the plan's tests ---

async def test_dry_run_does_not_touch_file(indexed_billing, call):
    before = indexed_billing.read("src/invoice.py")
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2", dry_run=True)
    assert "+        return 2" in r["diff"] and r["edit_id"] is None and indexed_billing.read("src/invoice.py") == before


async def test_replace_body_writes_records_and_queues(indexed_billing, ctx, call):
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2")
    assert "return 2" in indexed_billing.read("src/invoice.py").decode()
    rec = await ctx.storage.get_code_edit(r["edit_id"])
    assert rec["files"][0]["before_content"] == SRC and r["reindex"] == "queued"
    assert (await ctx.storage.job_stats("code"))["queued"] >= 1


async def test_syntax_error_leaves_file(indexed_billing, call):
    before = indexed_billing.read("src/invoice.py")
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="replace_body", new_code="return (")
    assert e.value.code == "SYNTAX_ERROR" and indexed_billing.read("src/invoice.py") == before


async def test_expected_hash_conflict(indexed_billing, call):
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="delete", expected_hash="0" * 64)
    assert e.value.code == "CONFLICT"


async def test_result_has_the_base_hashes(indexed_billing, call):
    r = await call("code_edit", uri=U, op="delete", dry_run=True)
    assert r["base_hashes"] == {INVOICE: hashlib.sha256(SRC).hexdigest()}
    r = await call("code_edit", uri=U, op="delete")
    assert r["base_hashes"] == {INVOICE: hashlib.sha256(SRC).hexdigest()}
    u = await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"], dry_run=True)
    assert u["base_hashes"] == r["new_hashes"]


async def test_dry_run_then_apply_with_its_base_hash(indexed_billing, call):
    """Spec 2.2: dry_run, the user approves, then apply with expected_hash."""
    plan = await call("code_edit", uri=U, op="replace_body", new_code="return 2", dry_run=True)
    applied = await call("code_edit", uri=U, op="replace_body", new_code="return 2",
                         expected_hash=plan["base_hashes"][INVOICE])
    assert applied["diff"] == plan["diff"] and applied["new_hashes"] == plan["new_hashes"]
    assert indexed_billing.read(INVOICE) != SRC


async def test_a_file_changed_after_the_dry_run_is_a_conflict(indexed_billing, call):
    plan = await call("code_edit", uri=U, op="replace_body", new_code="return 2", dry_run=True)
    indexed_billing.write(INVOICE, SRC + b"# changed\n")
    with pytest.raises(ToolError) as e:
        await call("code_edit", uri=U, op="replace_body", new_code="return 2",
                   expected_hash=plan["base_hashes"][INVOICE])
    assert e.value.code == "CONFLICT" and indexed_billing.read(INVOICE) == SRC + b"# changed\n"


async def test_code_symbol_hash_is_the_expected_hash(indexed_billing, call):
    symbol = (await call("code_symbol", uri=U))["symbol"]
    assert symbol["file_hash"] == hashlib.sha256(SRC).hexdigest()
    await call("code_edit", uri=U, op="delete", expected_hash=symbol["file_hash"])


async def test_not_editable(indexed_readonly_repo, call):
    with pytest.raises(ToolError) as e: await call("code_edit", uri=indexed_readonly_repo.symbol, op="delete")
    assert e.value.code == "READONLY_VIOLATION"


async def test_rename_across_files(indexed_billing, call):
    await call("code_edit", uri="code://billing/src/util.py#fmt", op="rename", new_name="format_money")
    assert "def format_money" in indexed_billing.read("src/util.py").decode()
    assert "from util import format_money" in indexed_billing.read("src/invoice.py").decode()


async def test_undo_restores_and_conflicts_if_changed(indexed_billing, call):
    r = await call("code_edit", uri=U, op="delete")
    await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"])
    assert indexed_billing.read("src/invoice.py") == SRC
    r2 = await call("code_edit", uri=U, op="delete"); indexed_billing.write("src/invoice.py", b"x = 1\n")
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="undo", edit_id=r2["edit_id"])
    assert e.value.code == "CONFLICT"


async def test_batch_failure_restores_file(indexed_billing, call, monkeypatch):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__", _raise_storage_busy)          # 模擬 L4 batch 失敗
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="delete")
    assert e.value.code == "SOURCE_UNAVAILABLE" and indexed_billing.read("src/invoice.py") == SRC


async def test_edit_uses_current_file_not_stale_index(indexed_billing, call):      # Review Focus 2
    indexed_billing.write("src/invoice.py", b"# new header\n\n" + SRC)            # 行號改變，沒有重新索引
    await call("code_edit", uri=U, op="replace_body", new_code="return 3")
    text = indexed_billing.read("src/invoice.py").decode()
    assert text.startswith("# new header") and "return 3" in text and "return fmt(self.sum())" in text


async def test_edit_preserves_crlf(indexed_billing, call):                         # Review Focus 3
    indexed_billing.write("src/invoice.py", SRC.replace(b"\n", b"\r\n"))
    await call("code_edit", uri=U, op="insert_after", new_code="def extra(self):\n    return 0")
    data = indexed_billing.read("src/invoice.py")
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n")


# --- each op, exactly ---

CLASS = (b"import os\n\n\nclass A:\n    def f(self):\n        return 1\n\n"
         b"    def g(self):\n        return 2\n")
A = "code://billing/a.py#A."


@pytest.mark.parametrize("op, new_code, expected", [
    ("replace", "def f(self, x):\n    return x",
     b"    def f(self, x):\n        return x\n\n    def g"),
    ("replace_body", "y = 1\nreturn y",
     b"    def f(self):\n        y = 1\n        return y\n\n    def g"),
    ("insert_before", "@property\ndef e(self):\n    return 0",
     b"class A:\n    @property\n    def e(self):\n        return 0\n\n    def f(self):"),
    ("insert_after", "def h(self):\n    return 3",
     b"        return 1\n\n    def h(self):\n        return 3\n\n    def g"),
    ("delete", None, b"class A:\n    def g(self):"),
])
async def test_each_op(indexed, call, op, new_code, expected):
    repo = await indexed({"a.py": CLASS})
    args = {} if new_code is None else {"new_code": new_code}
    r = await call("code_edit", uri=A + "f", op=op, **args)
    data = repo.read("a.py")
    assert expected in data, data
    assert r["op"] == op and r["dry_run"] is False and r["files"] == ["a.py"]
    assert r["new_hashes"] == {"a.py": hashlib.sha256(data).hexdigest()}
    assert uuid.UUID(r["edit_id"]).version == 4


async def test_new_code_is_dedented_and_reindented(indexed, call):
    repo = await indexed({"a.py": CLASS})
    await call("code_edit", uri=A + "g", op="replace_body",
               new_code="\n        if True:\n            return 5\n\n")
    assert repo.read("a.py").endswith(b"    def g(self):\n        if True:\n            return 5\n")


async def test_insert_after_the_last_symbol_without_a_final_newline(indexed, call):
    repo = await indexed({"a.py": b"def f():\n    pass"})
    await call("code_edit", uri="code://billing/a.py#f", op="insert_after",
               new_code="def g():\n    pass")
    assert repo.read("a.py") == b"def f():\n    pass\n\ndef g():\n    pass"


async def test_replace_body_of_a_one_line_function(indexed, call):
    repo = await indexed({"a.py": b"def f(): return 1\n"})
    await call("code_edit", uri="code://billing/a.py#f", op="replace_body",
               new_code="x = 2\nreturn x")
    assert repo.read("a.py") == b"def f():\n    x = 2\n    return x\n"


@pytest.mark.parametrize("source, expected", [
    (b"@dec\ndef f(): return 1\n", b"@dec\ndef f():\n    return 2\n"),
    (b"def f(a,\n      b): return 1\n", b"def f(a,\n      b):\n    return 2\n"),
    (b"class C:\n\tdef f(self): return 1\n", b"class C:\n\tdef f(self):\n\t\treturn 2\n"),
])
async def test_replace_body_on_the_signatures_line(indexed, call, source, expected):
    repo = await indexed({"a.py": source})
    qualname = "C.f" if b"class" in source else "f"
    await call("code_edit", uri=f"code://billing/a.py#{qualname}", op="replace_body",
               new_code="return 2")
    assert repo.read("a.py") == expected


async def test_replace_body_on_one_line_keeps_its_comment(indexed, call):
    repo = await indexed({"a.py": b"def f(): return 1  # why\n"})
    await call("code_edit", uri="code://billing/a.py#f", op="replace_body", new_code="return 2")
    assert repo.read("a.py") == b"def f():  # why\n    return 2\n"


@pytest.mark.parametrize("source, qualname, op, new_code", [
    (b"class A:\n    def f(self):\n        pass\n", "A.f", "delete", None),
    (b"def f():\n    return 1\n", "f", "replace_body", "# nothing\n# here"),
    (b"def f():\n    return 1\n", "f", "replace", "def f():\n    return 1\nreturn 2"),
])
async def test_what_python_would_not_compile_is_refused(indexed, call, source, qualname, op,
                                                        new_code):
    repo = await indexed({"a.py": source})
    args = {} if new_code is None else {"new_code": new_code}
    code = await error(call, "code_edit", uri=f"code://billing/a.py#{qualname}", op=op, **args)
    assert code == "SYNTAX_ERROR" and repo.read("a.py") == source


async def test_delete_the_last_symbol_without_a_final_newline(indexed, call):
    repo = await indexed({"a.py": b"x = 1\n\ndef f():\n    pass"})
    await call("code_edit", uri="code://billing/a.py#f", op="delete")
    assert repo.read("a.py") == b"x = 1\n\n"


@pytest.mark.parametrize("bom, nl", [(b"", b"\r\n"), (b"\xef\xbb\xbf", b"\n")])
async def test_rename_keeps_line_ends_and_bom(indexed, call, bom, nl):
    util = bom + b"def fmt(x):" + nl + b"    return x" + nl
    use = bom + b"from util import fmt" + nl + nl + b"def g():" + nl + b"    return fmt(1)" + nl
    repo = await indexed({"util.py": util, "use.py": use})
    await call("code_edit", uri="code://billing/util.py#fmt", op="rename", new_name="money")
    assert repo.read("util.py") == util.replace(b"fmt", b"money")
    assert repo.read("use.py") == use.replace(b"fmt", b"money")


async def test_a_link_out_of_the_repo_is_refused(indexed, call, tmp_path):
    (tmp_path / "outside").mkdir()
    secret = tmp_path / "outside" / "secret.py"
    secret.write_bytes(b"def f():\n    pass\n")
    repo = await indexed({"a.py": b"x = 1\n"})
    (repo / "link.py").symlink_to(secret)
    assert await error(call, "code_edit", uri="code://billing/link.py#f", op="delete") == "INVALID_ARGUMENT"
    assert secret.read_bytes() == b"def f():\n    pass\n"


@pytest.mark.parametrize("op, qualname, source, expected", [
    ("replace_body", "f", b"def f(): return 1  # why\r\ny = 1\r\n",
     b"def f():  # why\r\n    return 2\r\ny = 1\r\n"),
    ("replace_body", "f", b"def f():\r\n    return 1\r\n    # end\r\ny = 1\r\n",
     b"def f():\r\n    return 2\r\ny = 1\r\n"),
    ("replace", "A.f", b"class A:\r\n    def f(self):\r\n        return 1\r\n        # end\r\n",
     b"class A:\r\n    def f(self):\r\n        return 2\r\n"),
])
async def test_a_trailing_comment_on_crlf_keeps_the_line_ends(indexed, call, op, qualname,
                                                              source, expected):
    repo = await indexed({"a.py": source})
    new_code = "return 2" if op == "replace_body" else "def f(self):\n    return 2"
    await call("code_edit", uri=f"code://billing/a.py#{qualname}", op=op, new_code=new_code)
    data = repo.read("a.py")
    assert data == expected
    assert data.count(b"\n") == data.count(b"\r\n") == data.count(b"\r")


async def test_a_file_that_does_not_compile_already_is_named_as_the_cause(indexed, call):
    source = b"await x\n\ndef f():\n    return 1\n"  # tree-sitter takes it, compile() does not
    repo = await indexed({"a.py": source})
    with pytest.raises(ToolError) as e:
        await call("code_edit", uri="code://billing/a.py#f", op="replace_body", new_code="return 2")
    assert e.value.code == "SYNTAX_ERROR" and "目前的檔案本身就無法以 Python 3." in e.value.hint
    assert repo.read("a.py") == source


async def test_a_too_deep_result_is_a_syntax_error(indexed, call):
    repo = await indexed({"a.py": b"def f():\n    return 1\n"})
    deep = "return " + "(" * 5000 + "1" + ")" * 5000
    code = await error(call, "code_edit", uri="code://billing/a.py#f", op="replace_body", new_code=deep)
    assert code == "SYNTAX_ERROR" and repo.read("a.py") == b"def f():\n    return 1\n"


async def test_a_decorated_symbol_goes_with_its_decorator(indexed, call):
    repo = await indexed({"a.py": b"x = 1\n\n@dec\ndef f():\n    pass\n\ny = 2\n"})
    await call("code_edit", uri="code://billing/a.py#f", op="delete")
    assert repo.read("a.py") == b"x = 1\n\ny = 2\n"


async def test_rename_changes_every_identifier_in_the_files_that_use_it(indexed, call):
    repo = await indexed({
        "util.py": b"def fmt(x):\n    return fmt\n",
        "use.py": b"import util\n\ndef g():\n    return util.fmt(1) + 'fmt'  # fmt\n",
        "other.py": b"def fmt():\n    pass\n"})
    r = await call("code_edit", uri="code://billing/util.py#fmt", op="rename", new_name="money")
    assert repo.read("util.py") == b"def money(x):\n    return money\n"
    assert repo.read("use.py") == b"import util\n\ndef g():\n    return util.money(1) + 'fmt'  # fmt\n"
    assert repo.read("other.py") == b"def fmt():\n    pass\n"  # neither imports nor calls it
    assert sorted(r["files"]) == ["use.py", "util.py"] and set(r["new_hashes"]) == set(r["files"])


async def test_rename_records_and_undoes_every_file(indexed_billing, ctx, call):
    r = await call("code_edit", uri="code://billing/src/util.py#fmt", op="rename", new_name="money")
    rec = await ctx.storage.get_code_edit(r["edit_id"])
    assert (rec["repo"], rec["op"], rec["uri"]) == ("billing", "rename", "code://billing/src/util.py#fmt")
    assert {f["path"]: f["before_content"] for f in rec["files"]} == {INVOICE: SRC, "src/util.py": UTIL}
    u = await call("code_edit", uri="code://billing/src/util.py#fmt", op="undo", edit_id=r["edit_id"])
    assert u["op"] == "undo" and u["edit_id"] == r["edit_id"] and u["reindex"] == "queued"
    assert sorted(u["files"]) == [INVOICE, "src/util.py"]
    assert (indexed_billing.read(INVOICE), indexed_billing.read("src/util.py")) == (SRC, UTIL)
    assert (await ctx.storage.get_code_edit(r["edit_id"]))["status"] == "undone"


async def test_a_failed_batch_restores_every_file_of_a_rename(indexed_billing, ctx, call, monkeypatch):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__", _raise_storage_busy)
    code = await error(call, "code_edit", uri="code://billing/src/util.py#fmt", op="rename",
                       new_name="money")
    assert code == "SOURCE_UNAVAILABLE"
    assert (indexed_billing.read(INVOICE), indexed_billing.read("src/util.py")) == (SRC, UTIL)
    monkeypatch.undo()
    assert await ctx.storage.list_code_edits(repo="billing") == []


async def test_the_batch_records_the_edit_ast_and_job(indexed_billing, ctx, call, run_jobs):
    file_id = (await ctx.storage.get_item("code://billing/src/invoice.py"))["file_id"]
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2")
    after = r["new_hashes"][INVOICE]
    [entry] = (await ctx.storage.get_code_edit(r["edit_id"]))["files"]
    assert entry["path"] == INVOICE and entry["after_hash"] == after
    assert entry["before_hash"] == hashlib.sha256(SRC).hexdigest() and "return 2" in entry["diff"]
    ast = await ctx.storage.get_ast(file_id)
    assert ast["content_hash"] == after and ast["has_errors"] is False
    job = await ctx.storage.claim_job("t")
    assert (job["kind"], job["payload"], job["priority"]) == ("index_file", {"file_id": file_id}, 0)
    await ctx.storage.complete_job(job["id"])
    await run_jobs(ctx)
    assert (await call("code_symbol", uri=U))["symbol"]["source"] == "    def sum(self):\n        return 2"


async def test_a_dry_run_writes_nothing_to_l4(indexed_billing, ctx, call):
    file_id = (await ctx.storage.get_item("code://billing/src/invoice.py"))["file_id"]
    before = (await ctx.storage.job_stats("code"))["queued"]
    r = await call("code_edit", uri=U, op="delete", dry_run=True)
    assert (r["dry_run"], r["reindex"], r["files"]) == (True, None, [INVOICE])
    assert r["new_hashes"][INVOICE] != hashlib.sha256(SRC).hexdigest()
    assert (await ctx.storage.job_stats("code"))["queued"] == before
    assert await ctx.storage.list_code_edits(repo="billing") == []
    assert (await ctx.storage.get_ast(file_id))["content_hash"] == hashlib.sha256(SRC).hexdigest()


async def test_expected_hash_that_matches(indexed_billing, call):
    r = await call("code_edit", uri=U, op="delete", expected_hash=hashlib.sha256(SRC).hexdigest())
    assert r["edit_id"] is not None


async def test_undo_twice_or_unknown(indexed_billing, call):
    r = await call("code_edit", uri=U, op="delete")
    await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"])
    assert await error(call, "code_edit", uri=U, op="undo", edit_id=r["edit_id"]) == "CONFLICT"
    assert await error(call, "code_edit", uri=U, op="undo", edit_id="nope") == "NOT_FOUND"


async def test_undo_of_an_edit_that_fixed_a_syntax_error(indexed, ctx, call):
    broken = b"def f():\n    return 1\n\ndef g(:\n    pass\n"
    repo = await indexed({"a.py": broken})
    r = await call("code_edit", uri="code://billing/a.py#g", op="delete")
    await call("code_edit", uri="code://billing/a.py#g", op="undo", edit_id=r["edit_id"])
    assert repo.read("a.py") == broken
    file_id = (await ctx.storage.get_item("code://billing/a.py"))["file_id"]
    assert (await ctx.storage.get_ast(file_id))["has_errors"] is True


async def test_undo_dry_run(indexed_billing, ctx, call):
    r = await call("code_edit", uri=U, op="delete")
    after = indexed_billing.read(INVOICE)
    u = await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"], dry_run=True)
    assert "+    def sum(self):" in u["diff"] and u["edit_id"] is None
    assert indexed_billing.read(INVOICE) == after
    assert (await ctx.storage.get_code_edit(r["edit_id"]))["status"] == "applied"


async def test_a_failed_undo_batch_restores_and_leaves_the_edit_applied(  # Ruling L24
        indexed_billing, ctx, call, monkeypatch):
    r = await call("code_edit", uri=U, op="delete")
    after = indexed_billing.read(INVOICE)
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__", _raise_storage_busy)
    assert await error(call, "code_edit", uri=U, op="undo", edit_id=r["edit_id"]) == "SOURCE_UNAVAILABLE"
    assert indexed_billing.read(INVOICE) == after
    monkeypatch.undo()
    assert (await ctx.storage.get_code_edit(r["edit_id"]))["status"] == "applied"


# --- Ruling L22: a running job does not swallow the reindex ---

async def test_a_running_index_job_does_not_swallow_the_reindex(indexed_billing, ctx, call):
    file_id = (await ctx.storage.get_item("code://billing/src/invoice.py"))["file_id"]
    await ctx.storage.enqueue_job("code", "index_file", {"file_id": file_id},
                                  dedupe_key=f"index_file:{file_id}")
    running = await ctx.storage.claim_job("t")  # reading the old bytes, say
    assert running["payload"] == {"file_id": file_id}
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2")
    assert r["reindex"] == "queued"
    job = await ctx.storage.claim_job("t")
    assert (job["kind"], job["payload"], job["priority"]) == ("index_file", {"file_id": file_id}, 0)
    u = await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"])  # while that one runs
    assert u["reindex"] == "queued" and (await ctx.storage.claim_job("t"))["payload"] == {"file_id": file_id}


# --- Ruling L23: a batch whose outcome is unknown ---

def _sent_then(error):
    """__aexit__ that sends the batch, then fails as if the answer were lost."""
    real = AsyncBatchBuilder.__aexit__

    async def aexit(self, exc_type, exc, traceback):
        await real(self, exc_type, exc, traceback)
        raise error

    return aexit


def _lost_before_sending(error):
    async def aexit(self, exc_type, exc, traceback):
        raise error

    return aexit


@pytest.mark.parametrize("failure", [
    StorageTimeoutError("no response in time"),
    StorageUnavailableError("cannot reach L4; the write may have completed"),
])
async def test_an_edit_l4_took_although_the_answer_was_lost_stands(
        indexed_billing, ctx, call, monkeypatch, failure):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__", _sent_then(failure))
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2")
    monkeypatch.undo()
    assert r["reindex"] == "queued" and b"return 2" in indexed_billing.read(INVOICE)
    assert (await ctx.storage.get_code_edit(r["edit_id"]))["status"] == "applied"
    assert (await ctx.storage.job_stats("code"))["queued"] == 1


@pytest.mark.parametrize("failure", [
    StorageTimeoutError("no response in time"),
    StorageUnavailableError("cannot reach L4; the write may have completed"),
    StorageUnavailableError("cannot reach L4"),
])
async def test_an_edit_l4_did_not_take_is_restored(indexed_billing, ctx, call, monkeypatch,
                                                   failure):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__", _lost_before_sending(failure))
    assert await error(call, "code_edit", uri=U, op="delete") == "SOURCE_UNAVAILABLE"
    monkeypatch.undo()
    assert indexed_billing.read(INVOICE) == SRC
    assert await ctx.storage.list_code_edits(repo="billing") == []


async def test_an_edit_whose_outcome_cannot_be_checked_is_restored(indexed_billing, ctx, call,
                                                                   monkeypatch):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__",
                        _lost_before_sending(StorageTimeoutError("no response in time")))

    async def down(edit_id):
        raise StorageUnavailableError("cannot reach L4")

    monkeypatch.setattr(ctx.storage, "get_code_edit", down)
    assert await error(call, "code_edit", uri=U, op="delete") == "SOURCE_UNAVAILABLE"
    assert indexed_billing.read(INVOICE) == SRC


async def test_an_undo_l4_took_although_the_answer_was_lost_stands(indexed_billing, ctx, call,
                                                                  monkeypatch):
    r = await call("code_edit", uri=U, op="delete")
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__",
                        _sent_then(StorageTimeoutError("no response in time")))
    u = await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"])
    monkeypatch.undo()
    assert u["reindex"] == "queued" and indexed_billing.read(INVOICE) == SRC
    assert (await ctx.storage.get_code_edit(r["edit_id"]))["status"] == "undone"


async def test_an_undo_l4_did_not_take_is_restored(indexed_billing, ctx, call, monkeypatch):
    r = await call("code_edit", uri=U, op="delete")
    after = indexed_billing.read(INVOICE)
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__",
                        _lost_before_sending(StorageTimeoutError("no response in time")))
    assert await error(call, "code_edit", uri=U, op="undo", edit_id=r["edit_id"]) == "SOURCE_UNAVAILABLE"
    monkeypatch.undo()
    assert indexed_billing.read(INVOICE) == after
    assert (await ctx.storage.get_code_edit(r["edit_id"]))["status"] == "applied"


async def test_a_cancel_while_checking_the_outcome_restores(indexed_billing, ctx, call,
                                                           monkeypatch):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__",
                        _lost_before_sending(StorageTimeoutError("no response in time")))

    async def cancelled(edit_id):
        raise asyncio.CancelledError()

    monkeypatch.setattr(ctx.storage, "get_code_edit", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await call("code_edit", uri=U, op="delete")
    assert indexed_billing.read(INVOICE) == SRC


async def test_the_description_warns_about_rename(cfg):
    description = build_registry(cfg).get("code_edit").description
    assert "dry_run" in description and "same name" in description


async def test_a_bom_is_kept(indexed, call):
    bom = b"\xef\xbb\xbf"
    repo = await indexed({"a.py": bom + b"def f():\n    return 1\n"})
    await call("code_edit", uri="code://billing/a.py#f", op="replace_body", new_code="return 2")
    assert repo.read("a.py") == bom + b"def f():\n    return 2\n"
    await call("code_edit", uri="code://billing/a.py#f", op="insert_before", new_code="x = 0")
    assert repo.read("a.py") == bom + b"x = 0\n\ndef f():\n    return 2\n"


async def test_a_non_utf8_file_is_refused(indexed, call):
    repo = await indexed({"a.py": b"def f():\n    return '\xe9'\n"})
    before = repo.read("a.py")
    assert await error(call, "code_edit", uri="code://billing/a.py#f", op="delete") == "INVALID_ARGUMENT"
    assert repo.read("a.py") == before


async def test_the_file_mode_is_kept(indexed, call):
    repo = await indexed({"a.py": b"def f():\n    pass\n"})
    os.chmod(repo / "a.py", 0o750)
    await call("code_edit", uri="code://billing/a.py#f", op="replace_body", new_code="return 1")
    assert os.stat(repo / "a.py").st_mode & 0o777 == 0o750
    assert [p.name for p in repo.root.iterdir()] == ["a.py"]  # no temporary file left


async def test_a_file_changed_after_the_check_is_not_overwritten(indexed_billing, call, monkeypatch):
    from agentknow.modules.code import edit

    real = edit.parse_python

    def parse_and_change(data):
        indexed_billing.write(INVOICE, b"x = 1\n")  # someone saves while we work
        return real(data)

    monkeypatch.setattr(edit, "parse_python", parse_and_change)
    assert await error(call, "code_edit", uri=U, op="delete") == "CONFLICT"
    assert indexed_billing.read(INVOICE) == b"x = 1\n"


@pytest.mark.parametrize("args", [
    {"op": "replace"},
    {"op": "replace_body"},
    {"op": "insert_before"},
    {"op": "insert_after", "new_code": "  \n "},
    {"op": "rename"},
    {"op": "rename", "new_name": "not-a-name"},
    {"op": "rename", "new_name": "class"},
    {"op": "rename", "new_name": "sum"},
    {"op": "undo"},
    {"op": "delete", "edit_id": "x"},
    {"op": "delete", "new_code": "x"},
    {"op": "delete", "new_name": "x"},
    {"op": "undo", "edit_id": "x", "expected_hash": "0" * 64},
    {"op": "delete", "expected_hash": "abc"},
    {"op": "move"},
])
async def test_bad_arguments(indexed_billing, call, args):
    assert await error(call, "code_edit", uri=U, **args) == "INVALID_ARGUMENT"


@pytest.mark.parametrize("uri", [
    "code://billing/src/invoice.py", "code://billing", "code://billing/src/invoice.py#",
    "doc://c/a.md#s1", "nonsense", "code://billing/../x.py#f", "code://billing/README.md#f",
])
async def test_not_a_symbol(indexed_billing, call, uri):
    assert await error(call, "code_edit", uri=uri, op="delete") == "INVALID_ARGUMENT"


@pytest.mark.parametrize("uri", [
    U.replace("sum", "nope"), "code://nope/a.py#f", "code://billing/src/gone.py#f",
])
async def test_unknown_symbol(indexed_billing, call, uri):
    assert await error(call, "code_edit", uri=uri, op="delete") == "NOT_FOUND"


async def test_a_file_not_indexed_yet(indexed_billing, call):
    indexed_billing.write("src/new.py", b"def f():\n    pass\n")
    code = await error(call, "code_edit", uri="code://billing/src/new.py#f", op="delete")
    assert code == "NOT_FOUND" and indexed_billing.read("src/new.py") == b"def f():\n    pass\n"


async def test_code_edit_is_an_agent_tool_of_the_code_module(cfg, indexed_billing, call):
    spec = build_registry(cfg).get("code_edit")
    assert (spec.profiles, spec.module) == (frozenset({"agent"}), "code")
    cfg.modules.code = False
    assert await error(call, "code_edit", uri=U, op="delete") == "MODULE_DISABLED"


# --- the diff and the token budget (final review, item 6) ---

async def test_a_large_diff_is_cut_to_the_budget(cfg, indexed, call):
    body = "".join(f"    x{n} = {n}\n" for n in range(400))
    repo = await indexed({"a.py": f"def big():\n{body}".encode()})
    cfg.budget.max_tokens = 500
    r = await call("code_edit", uri="code://billing/a.py#big", op="delete", dry_run=True)
    assert r["truncated"] is True and r["diff"].startswith("--- a/a.py")
    assert len(json.dumps(r, ensure_ascii=False)) <= 500 * 2
    applied = await call("code_edit", uri="code://billing/a.py#big", op="delete")
    assert applied["truncated"] is True and repo.read("a.py") == b""


async def test_a_small_diff_is_whole(indexed_billing, call):
    r = await call("code_edit", uri=U, op="delete", dry_run=True)
    assert r["truncated"] is False and r["diff"].endswith("\n")
