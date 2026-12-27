import pytest

from agentknow.app.errors import ToolError


async def test_user_instruction_roundtrip(call):
    await call("memory_write", scope="session:s1", content="請用繁中回答",
               metadata={"source": "user", "run_id": "r1"})
    await call("memory_write", scope="session:s1", content="step 摘要",
               metadata={"source": "step"})
    got = await call("memory_list", scope="session:s1", metadata_filter={"source": "user"})
    assert [m["content"] for m in got["messages"]] == ["請用繁中回答"]


async def test_message_session_role_and_kind(call):
    first = await call("memory_write", scope="session:s1", content="a")
    await call("memory_write", scope="session:s1", content="", kind="tool_result",
               metadata={"role": "tool"})
    await call("memory_write", scope="project:p", content="b", kind="decision")
    a, b = (await call("memory_list", scope="session:s1"))["messages"]
    assert (a["id"], a["session_id"], a["role"], a["kind"]) == (first["id"], "s1", "system", "event")
    assert (b["role"], b["kind"], b["content"]) == ("tool", "tool_result", "")
    [p] = (await call("memory_list", scope="project:p"))["messages"]
    assert p["session_id"] is None
    after = await call("memory_list", scope="session:s1", after_id=a["id"])
    assert [m["id"] for m in after["messages"]] == [b["id"]]
    only = await call("memory_list", scope="session:s1", kind="event", limit=1)
    assert [m["id"] for m in only["messages"]] == [a["id"]]


async def test_memory_write_fact_searchable(ctx, call):
    text = "發票時間一律用 UTC"
    r = await call("memory_write", scope="project:billing", content=text, kind="fact")
    assert r["uri"].startswith("mem://project:billing/")
    [fact] = await ctx.storage.get_facts("project:billing")
    assert (fact["uri"], fact["statement"]) == (r["uri"], text)
    [vector] = await ctx.embedder.embed([text])
    hits = await ctx.storage.search_vector(vector, limit=1)
    assert hits and r["uri"] in str(hits[0])


@pytest.mark.parametrize("name, args", [
    ("memory_write", {"scope": "", "content": "a", "kind": "fact"}),
    ("memory_write", {"scope": "s", "content": "", "kind": "fact"}),
    ("memory_write", {"scope": "s", "content": "a", "kind": "note"}),
    ("memory_write", {"scope": "s", "content": "a", "metadata": {"role": 1}}),
    ("memory_write", {"scope": "s", "content": "a", "metadata": {"x": float("inf")}}),
    ("memory_list", {"scope": "s", "limit": 0}),
    ("memory_list", {"scope": "s", "after_id": 2**63}),
    ("memory_list", {"scope": "s", "metadata_filter": {"a.b": "x"}}),
    ("memory_list", {"scope": "s", "metadata_filter": {"a": None}}),
    ("memory_list", {"scope": "s", "metadata_filter": {"a": 2**64}}),
])
async def test_bad_arguments_are_invalid_argument(call, name, args):
    with pytest.raises(ToolError) as e:
        await call(name, **args)
    assert e.value.code == "INVALID_ARGUMENT"


async def test_memory_write_empty_scope_is_a_scope(call):
    await call("memory_write", scope="", content="a")
    [m] = (await call("memory_list", scope=""))["messages"]
    assert m["content"] == "a"


@pytest.mark.parametrize("name, args", [
    ("memory_write", {"scope": "s", "content": "a\ud800"}),
    ("memory_write", {"scope": "s", "content": "a", "metadata": {"\udfff": 1}}),
    ("state_session_create", {"meta": {"x": ["\ud800"]}}),
    ("memory_write", {"scope": "s", "content": "a", "\ud800": 1}),
])
async def test_lone_surrogate_is_invalid_argument(call, name, args):
    with pytest.raises(ToolError) as e:
        await call(name, **args)
    assert e.value.code == "INVALID_ARGUMENT"
    e.value.message.encode("utf-8")  # the error itself must be sendable
