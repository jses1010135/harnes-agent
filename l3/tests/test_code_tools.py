import pytest

from agentknow.app.errors import ToolError

from test_code_index import SRC, UTIL

INVOICE = "code://billing/src/invoice.py"


@pytest.fixture
def indexed(ctx, repo_factory, run_jobs, call):
    """indexed(files) adds them as the repo "billing" and indexes it; returns its folder."""

    async def add(files):
        repo = repo_factory(files)
        await call("code_add_repo", name="billing", path=str(repo), editable=True)
        await run_jobs(ctx)
        return repo

    return add


@pytest.fixture
async def indexed_billing(indexed):
    return await indexed({"src/invoice.py": SRC, "src/util.py": UTIL})


def uris(entries):
    return [e["uri"] for e in entries]


async def error(call, name, **args) -> str:
    with pytest.raises(ToolError) as e:
        await call(name, **args)
    return e.value.code


# --- code_symbol ---

async def test_code_symbol_callers_callees(indexed_billing, call):
    r = await call("code_symbol", uri=INVOICE + "#Invoice.sum")
    assert [c["uri"] for c in r["relations"]["callers"]] == [INVOICE + "#Invoice.total"]
    assert "return 1" in r["symbol"]["source"]


async def test_code_symbol_describes_the_symbol(indexed_billing, call):
    r = await call("code_symbol", uri=INVOICE + "#Invoice")
    assert r["symbol"] == {
        "uri": INVOICE + "#Invoice", "signature": "class Invoice:", "doc": "Bill.",
        "span": {"start_line": 3, "end_line": 8},
        "source": SRC.decode().split("\n", 2)[2].rstrip("\n")}
    assert set(r["relations"]) == {"callers", "callees"} and r["truncated"] is False
    total = await call("code_symbol", uri=INVOICE + "#Invoice.total")
    assert total["symbol"]["doc"] is None
    assert total["relations"]["callees"] == [
        {"uri": INVOICE + "#Invoice.sum", "l0": "def sum(self):"},
        {"uri": "code://billing/src/util.py#fmt", "l0": "def fmt(x):"}]


async def test_code_symbol_relations_without_edges_are_empty(indexed_billing, call):
    r = await call("code_symbol", uri=INVOICE + "#Invoice.total",
                   relations=["references", "inherits"])
    assert r["relations"] == {"references": [], "inherits": []}


async def test_code_symbol_follows_depth(indexed, call):
    await indexed({"a.py": b"def a():\n    b()\ndef b():\n    c()\ndef c():\n    d()\n"
                           b"def d():\n    pass\n"})
    a = "code://billing/a.py#"
    for depth, names in ((1, "b"), (2, "bc"), (3, "bcd")):
        r = await call("code_symbol", uri=a + "a", relations=["callees"], depth=depth)
        assert uris(r["relations"]["callees"]) == [a + n for n in names]
    r = await call("code_symbol", uri=a + "d", relations=["callers"], depth=2)
    assert uris(r["relations"]["callers"]) == [a + "c", a + "b"]


async def test_code_symbol_leaves_out_targets_that_are_gone(ctx, indexed, run_jobs, call):
    repo = await indexed({
        "a.py": b"from util import gone, Foo, missing\n"
                b"def f():\n    gone()\n    Foo()\n    missing()\n",
        "util.py": b"def gone():\n    pass\ndef Foo():\n    pass\ndef FooBar():\n    pass\n"})
    f = "code://billing/a.py#f"
    r = await call("code_symbol", uri=f)
    assert uris(r["relations"]["callees"]) == [
        "code://billing/util.py#Foo", "code://billing/util.py#gone"]
    (repo / "util.py").write_bytes(b"def FooBar():\n    pass\n")  # Foo leaves a tombstone
    await call("index_refresh", uri_prefix="code://billing")
    await run_jobs(ctx)
    assert (await call("code_symbol", uri=f))["relations"]["callees"] == []
    assert await error(call, "code_symbol", uri="code://billing/util.py#Foo") == "NOT_FOUND"


async def test_code_symbol_imports_are_its_files(indexed_billing, call):
    r = await call("code_symbol", uri=INVOICE + "#Invoice.total", relations=["imports"])
    assert r["relations"]["imports"] == [
        {"uri": "code://billing/src/util.py", "l0": "Formatting."}]


async def test_code_symbol_does_not_list_itself(indexed, call):
    await indexed({"a.py": b"def a():\n    b()\ndef b():\n    a()\n"})
    a = "code://billing/a.py#"
    r = await call("code_symbol", uri=a + "a", relations=["callees", "callers"], depth=2)
    assert uris(r["relations"]["callees"]) == [a + "b"]
    assert uris(r["relations"]["callers"]) == [a + "b"]


async def test_code_symbol_clips_a_long_signature(cfg, indexed, call):
    params = ", ".join(f"p{n}" for n in range(400))
    await indexed({"a.py": f"def f({params}):\n    pass\n".encode()})
    cfg.budget.max_tokens = 500
    r = await call("code_symbol", uri="code://billing/a.py#f")
    assert r["truncated"] is True
    assert r["symbol"]["signature"].startswith("def f(p0, p1")
    assert len(r["symbol"]["signature"]) <= 500 // 4 * 2
    assert len(str(r)) < 500 * 2 * 1.3


@pytest.mark.parametrize("args", [
    {"uri": INVOICE + "#Invoice.sum", "depth": 4},
    {"uri": INVOICE + "#Invoice.sum", "depth": 0},
    {"uri": INVOICE + "#Invoice.sum", "relations": ["friends"]},
    {"uri": INVOICE},
    {"uri": INVOICE + "#"},
    {"uri": "code://billing"},
    {"uri": "doc://c/a.md#s1"},
    {"uri": "nonsense"},
])
async def test_code_symbol_bad_arguments(indexed_billing, call, args):
    assert await error(call, "code_symbol", **args) == "INVALID_ARGUMENT"


async def test_code_symbol_unknown_symbol(indexed_billing, call):
    assert await error(call, "code_symbol", uri=INVOICE + "#nope") == "NOT_FOUND"


async def test_code_symbol_fits_the_budget(cfg, indexed, call):
    callers = "".join(f"def caller{n:03}():\n    big()\n" for n in range(60))
    body = "".join(f"    x{n} = {n}\n" for n in range(400))
    await indexed({"a.py": f"def big():\n{body}{callers}".encode()})
    cfg.budget.max_tokens = 500
    r = await call("code_symbol", uri="code://billing/a.py#big")
    assert r["truncated"] is True
    assert 0 < len(r["relations"]["callers"]) < 60
    assert r["symbol"]["source"].startswith("def big():\n    x0 = 0")
    assert len(str(r)) < 500 * 2 * 1.3


# --- code_overview ---

async def test_code_overview_repo(indexed_billing, call):
    r = await call("code_overview", uri="code://billing")
    tree = r["tree"]
    assert [n["uri"] for n in tree] == ["code://billing/src"]
    assert {c["uri"] for c in tree[0]["children"]} == {INVOICE, "code://billing/src/util.py"}
    assert (r["uri"], r["truncated"], tree[0]["kind"], tree[0]["l0"]) == (
        "code://billing", False, "directory", "src")
    assert [c["children"] for c in tree[0]["children"]] == [[], []]  # two levels only


async def test_code_overview_file_lists_every_signature_in_source_order(indexed, call):
    await indexed({"a.py": b"def z():\n    pass\nclass C:\n    class D:\n"
                           b"        def n(self):\n            pass\n"
                           b"    def b(self):\n        pass\ndef a():\n    pass\n"})
    tree = (await call("code_overview", uri="code://billing/a.py"))["tree"]
    assert [(n["kind"], n["l0"]) for n in tree] == [
        ("function", "def z():"), ("class", "class C:"), ("function", "def a():")]
    inner = tree[1]["children"]
    assert [n["l0"] for n in inner] == ["class D:", "def b(self):"]
    assert [n["l0"] for n in inner[0]["children"]] == ["def n(self):"]


async def test_code_overview_hides_what_was_removed(ctx, indexed, run_jobs, call):
    repo = await indexed({
        "a.py": b"def Foo():\n    pass\ndef FooBar():\n    pass\n",
        "lib/x.py": b"", "lib_old/y.py": b""})
    (repo / "a.py").write_bytes(b"def FooBar():\n    pass\n")
    (repo / "lib/x.py").unlink()
    await call("index_refresh", uri_prefix="code://billing")
    await run_jobs(ctx)
    tree = (await call("code_overview", uri="code://billing"))["tree"]
    assert uris(tree) == ["code://billing/a.py", "code://billing/lib_old"]
    assert uris(tree[0]["children"]) == ["code://billing/a.py#FooBar"]
    assert await error(call, "code_overview", uri="code://billing/lib") == "NOT_FOUND"


async def test_code_overview_bad_uris(indexed_billing, call):
    assert await error(call, "code_overview", uri="code://nope") == "NOT_FOUND"
    for uri in (INVOICE + "#Invoice", "doc://c", "code://"):
        assert await error(call, "code_overview", uri=uri) == "INVALID_ARGUMENT"


async def test_code_overview_cuts_the_deeper_level_first(cfg, indexed, call):
    files = {f"d{d}/f{n:02}.py": b"" for d in range(3) for n in range(30)}
    await indexed(files)
    cfg.budget.max_tokens = 500
    r = await call("code_overview", uri="code://billing")
    assert r["truncated"] is True
    assert uris(r["tree"]) == [f"code://billing/d{d}" for d in range(3)]
    assert 0 < sum(len(n["children"]) for n in r["tree"]) < 90
    assert len(str(r)) < 500 * 2 * 1.3


# --- both ---

async def test_code_tools_are_the_code_modules(cfg, indexed_billing, call):
    cfg.modules.code = False
    assert await error(call, "code_overview", uri="code://billing") == "MODULE_DISABLED"
    assert await error(call, "code_symbol", uri=INVOICE + "#Invoice") == "MODULE_DISABLED"
