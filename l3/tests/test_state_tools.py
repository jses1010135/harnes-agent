import base64

import pytest
from fastmcp import Client

from agentknow.app.errors import ToolError
from agentknow.app.pipeline import run_tool
from agentknow.tools import build_registry

BLOB = base64.b64encode(b"\x00\x01\r\n").decode()

STATE_TOOLS = {
    "state_session_create", "state_session_get", "state_session_list", "state_session_update",
    "state_run_create", "state_run_get", "state_run_list", "state_commit", "state_events_read",
    "state_checkpoint_get", "state_checkpoint_list", "state_thread_delete",
    "memory_write", "memory_list",
}


async def new_run(call, **fields):
    sid = (await call("state_session_create", meta={"title": "t"}))["session_id"]
    run = {"session_id": sid, "status": "running", **fields}
    return sid, (await call("state_run_create", run=run))["run_id"]


async def test_commit_roundtrip_with_checkpoint(call):
    _, rid = await new_run(call)
    args = dict(
        commit_id="c1", run_id=rid,
        run_fields={"status": "paused", "pause_reason": "user_stop"},
        events=[{"type": "run.status", "ts": "2026-12-26T00:00:00Z",
                 "data": {"status": "paused"}}],
        checkpoint={"thread_id": "t1", "checkpoint_id": "cp1", "checkpoint": BLOB},
        writes=[{"thread_id": "t1", "checkpoint_id": "cp1", "task_id": "n", "idx": 0,
                 "channel": "c", "value": BLOB}])
    assert (await call("state_commit", **args))["seqs"] == [1]
    assert (await call("state_commit", **args))["seqs"] == [1]  # idempotent
    cp = await call("state_checkpoint_get", thread_id="t1")
    assert cp["checkpoint"] == BLOB and cp["pending_writes"][0]["value"] == BLOB
    assert (await call("state_run_get", run_id=rid))["status"] == "paused"
    events = (await call("state_events_read", run_id=rid, after_seq=0))["events"]
    assert [e["seq"] for e in events] == [1]
    assert events[0]["data"] == {"status": "paused"}


async def test_sessions(call):
    meta = {"title": "一", "model": "m"}
    sid = (await call("state_session_create", meta=meta))["session_id"]
    assert (await call("state_session_get", session_id=sid))["meta"] == meta
    assert await call("state_session_update", session_id=sid, meta={"title": "二"}) == {"ok": True}
    [listed] = (await call("state_session_list"))["sessions"]
    assert listed["session_id"] == sid and listed["meta"] == {"title": "二"}


async def test_run_list_filters(call):
    sid, first = await new_run(call, note="kept")
    _, second = await new_run(call, status="queued")

    async def ids(**args):
        return [r["run_id"] for r in (await call("state_run_list", **args))["runs"]]

    assert await ids() == [first, second]
    assert await ids(session_id=sid) == [first]
    assert await ids(status="queued") == [second]
    assert await ids(status=["queued", "running"]) == [first, second]
    assert (await call("state_run_get", run_id=first))["note"] == "kept"


async def test_checkpoint_list_and_thread_delete(call):
    _, rid = await new_run(call)
    for n in ("1", "2"):
        await call("state_commit", commit_id=n, run_id=rid, checkpoint={
            "thread_id": "t", "checkpoint_id": n, "checkpoint": BLOB, "metadata": {"step": n}})
    listed = (await call("state_checkpoint_list", thread_id="t"))["checkpoints"]
    assert [c["checkpoint_id"] for c in listed] == ["2", "1"]
    assert listed[0]["checkpoint"] == BLOB and listed[0]["metadata"] == {"step": "2"}
    older = await call("state_checkpoint_list", thread_id="t", before="2", limit=5)
    assert [c["checkpoint_id"] for c in older["checkpoints"]] == ["1"]
    one = await call("state_checkpoint_get", thread_id="t", checkpoint_id="1")
    assert one["checkpoint_id"] == "1" and one["pending_writes"] == []
    assert await call("state_thread_delete", thread_id="t") == {"deleted": 2}
    assert await call("state_checkpoint_get", thread_id="t") == {"checkpoint": None}


@pytest.mark.parametrize("name, args", [
    ("state_run_get", {"run_id": "x"}),
    ("state_session_get", {"session_id": "x"}),
    ("state_session_update", {"session_id": "x", "meta": {}}),
    ("state_run_create", {"run": {"session_id": "x", "status": "running"}}),
    ("state_commit", {"commit_id": "c", "run_id": "x"}),
])
async def test_state_not_found(call, name, args):
    with pytest.raises(ToolError) as e:
        await call(name, **args)
    assert e.value.code == "NOT_FOUND"


def _checkpoint(blob):
    return {"thread_id": "t", "checkpoint_id": "c", "checkpoint": blob}


def _write(**over):
    return {"thread_id": "t", "checkpoint_id": "c", "task_id": "n", "idx": 0, "channel": "c",
            "value": BLOB, **over}


@pytest.mark.parametrize("blob", ["%%%", "YQ", "YQ==\n", "Y Q==", "中文", 5, None])
async def test_bad_base64_is_invalid_argument(call, blob):
    for extra in ({"checkpoint": _checkpoint(blob)}, {"writes": [_write(value=blob)]}):
        with pytest.raises(ToolError) as e:
            await call("state_commit", commit_id="c", run_id="r", **extra)
        assert e.value.code == "INVALID_ARGUMENT"  # not NOT_FOUND: L4 was not asked


# What L4 would refuse, which must not come out as INTERNAL.
@pytest.mark.parametrize("name, args", [
    ("state_session_create", {"meta": {"title": 1}}),
    ("state_session_create", {"meta": {"x": float("nan")}}),
    ("state_session_create", {"meta": {"x": {"$b64": "YQ=="}}}),
    ("state_run_create", {"run": {"status": "running"}}),
    ("state_run_create", {"run": {"session_id": "s"}}),
    ("state_run_create", {"run": {"session_id": "s", "status": None}}),
    ("state_run_create", {"run": {"session_id": "s", "status": "q", "run_id": "mine"}}),
    ("state_run_create", {"run": {"session_id": "s", "status": "q", "pending_approvals": -1}}),
    ("state_run_create", {"run": {"session_id": "s", "status": "q", "loop": 3}}),
    ("state_commit", {"commit_id": "c", "run_id": "r", "run_fields": {"session_id": "s"}}),
    ("state_commit", {"commit_id": "c", "run_id": "r", "run_fields": {"created_at": "x"}}),
    ("state_commit", {"commit_id": "c", "run_id": "r", "events": [{"type": "a", "ts": "b"}]}),
    ("state_commit", {"commit_id": "c", "run_id": "r",
                      "events": [{"type": "a", "ts": "b", "data": 1, "seq": 9}]}),
    ("state_commit", {"commit_id": "c", "run_id": "r", "writes": [_write(idx=2**63)]}),
    ("state_commit", {"commit_id": "c", "run_id": "r",
                      "checkpoint": {**_checkpoint(BLOB), "nope": 1}}),
    ("state_events_read", {"run_id": "r", "after_seq": 2**63}),
    ("state_events_read", {"run_id": "r", "after_seq": 0, "limit": 0}),
    ("state_events_read", {"run_id": "r"}),
    ("state_checkpoint_list", {"thread_id": "t", "limit": 0}),
])
async def test_bad_arguments_are_invalid_argument(call, name, args):
    with pytest.raises(ToolError) as e:
        await call(name, **args)
    assert e.value.code == "INVALID_ARGUMENT"


async def test_tools_over_mcp(cfg, l3_server):
    server = l3_server(build_registry(cfg))
    async with Client(server.url("state-mcp")) as c:
        tools = {t.name: t for t in await c.list_tools()}
        sid = (await c.call_tool("state_session_create", {"meta": {}})).structured_content
        rid = (await c.call_tool(
            "state_run_create", {"run": {**sid, "status": "running"}})).structured_content
        await c.call_tool("state_commit", {
            "commit_id": "c", **rid, "checkpoint": _checkpoint(BLOB)})
        got = await c.call_tool("state_checkpoint_get", {"thread_id": "t"})
    assert set(tools) == STATE_TOOLS
    assert got.structured_content["checkpoint"] == BLOB
    async with Client(server.url("mcp")) as c:
        assert not STATE_TOOLS & {t.name for t in await c.list_tools()}
    async with Client(server.url("admin-mcp")) as c:
        assert STATE_TOOLS <= {t.name for t in await c.list_tools()}


async def test_module_switches(cfg, make_ctx):
    cfg.modules.state = False
    registry = build_registry(cfg)
    with pytest.raises(ToolError) as e:
        await run_tool(registry, make_ctx, "state_session_list", {})
    assert e.value.code == "MODULE_DISABLED"
    await run_tool(registry, make_ctx, "memory_list", {"scope": "s"})


async def test_events_read_unknown_run(call):
    with pytest.raises(ToolError) as e:
        await call("state_events_read", run_id="nope", after_seq=0)
    assert e.value.code == "NOT_FOUND"


async def test_tag_key_with_a_non_string_value_is_stored(call):
    meta = {"a": {"$b64": 1}, "b": {"$f32": None}}
    sid = (await call("state_session_create", meta=meta))["session_id"]
    assert (await call("state_session_get", session_id=sid))["meta"] == meta


async def test_checkpoint_non_default_fields_roundtrip(call):
    _, rid = await new_run(call)
    key = {"thread_id": "t", "checkpoint_ns": "sub", "checkpoint_id": "cp2"}
    await call("state_commit", commit_id="c", run_id=rid,
               checkpoint={**key, "parent_checkpoint_id": "cp1", "type": "msgpack",
                           "checkpoint": BLOB},
               writes=[{**key, "task_id": "n", "task_path": "a/b", "idx": 3, "channel": "c",
                        "type": "bytes", "value": BLOB}])
    got = await call("state_checkpoint_get", thread_id="t", checkpoint_ns="sub")
    [listed] = (await call(
        "state_checkpoint_list", thread_id="t", checkpoint_ns="sub"))["checkpoints"]
    for checkpoint in (got, listed):
        assert checkpoint["checkpoint_ns"] == "sub"
        assert checkpoint["parent_checkpoint_id"] == "cp1"
        assert checkpoint["type"] == "msgpack"
    [write] = got["pending_writes"]
    assert (write["task_path"], write["type"], write["idx"]) == ("a/b", "bytes", 3)


async def test_large_checkpoint_over_mcp(cfg, l3_server):
    """A long run's checkpoint is bigger than the MCP SDK's 4 MiB default request body."""
    server = l3_server(build_registry(cfg))
    blob = base64.b64encode(b"\x07" * (10 * 1024 * 1024)).decode()
    async with Client(server.url("state-mcp")) as c:
        sid = (await c.call_tool("state_session_create", {"meta": {}})).structured_content
        rid = (await c.call_tool(
            "state_run_create", {"run": {**sid, "status": "running"}})).structured_content
        done = await c.call_tool("state_commit", {
            "commit_id": "big", **rid, "checkpoint": _checkpoint(blob)})
        got = await c.call_tool("state_checkpoint_get", {"thread_id": "t"})
    assert done.structured_content["seqs"] == []
    assert got.structured_content["checkpoint"] == blob
