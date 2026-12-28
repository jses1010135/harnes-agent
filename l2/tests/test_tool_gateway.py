"""ToolGateway over the fake MCP server: the same fake is the trusted l3 and an untrusted ext."""

import asyncio
import json

import pytest
from fastmcp import Client

from agentloop.config import L2Config, McpServerConfig
from agentloop.mcp.tool_gateway import CallWithdrawn, ToolCallError, ToolGateway
from fake_mcp_server import WIDE
from fake_state_mcp import free_port


def _servers(url: str, **l3) -> dict[str, McpServerConfig]:
    """l2.yaml's mcp_servers: an l3 entry as the config reads it, and an untrusted one."""
    return L2Config.model_validate(
        {"mcp_servers": {"l3": {"url": url, **l3}, "ext": {"url": url}}}).mcp_servers


@pytest.fixture
async def make_gateway():
    made = []

    async def make(servers, **kwargs):
        gateway = ToolGateway(servers, **kwargs)
        made.append(gateway)
        await gateway.connect()
        return gateway

    yield make
    for gateway in made:
        await gateway.aclose()


@pytest.fixture
async def gateway(fake_mcp, make_gateway):
    return await make_gateway(_servers(fake_mcp.url))


def _names(tools):
    return {t["name"] for t in tools}


def _info(gateway, name):
    return next(t for t in gateway.tools() if t["name"] == name)


# -- discovery and filtering

async def test_hidden_tools_not_listed(gateway):
    names = _names(gateway.tools())
    assert "l3__search" in names and "l3__memory_write" not in names
    assert "l3__memory_list" not in names and "l3__state_commit" not in names
    # ext is an alias of L3 under another name: L3's hidden set holds there too.
    assert not {"ext__memory_write", "ext__memory_list", "ext__state_commit"} & names
    assert "ext__search" in names


async def test_tool_info_keeps_the_servers_schema(fake_mcp, gateway):
    async with Client(fake_mcp.url) as client:
        listed = {t.name: t for t in await client.list_tools()}
    assert _info(gateway, "l3__search") == {
        "name": "l3__search", "server": "l3", "tool": "search",
        "description": "Search the index.", "input_schema": listed["search"].input_schema,
        "approval": "never"}
    assert _info(gateway, "l3__code_edit")["approval"] == "unless_dry_run"
    assert _info(gateway, "ext__search")["approval"] == "always"


async def test_l3s_rules_hold_when_the_config_lists_less(fake_mcp, make_gateway):
    gateway = await make_gateway(_servers(
        fake_mcp.url, hidden_tools=[], approval_required_tools=[], trusted=True))
    assert not {"l3__memory_write", "l3__memory_list", "l3__state_commit"} & _names(
        gateway.tools())
    assert gateway.needs_approval("l3__code_edit", {"dry_run": False})
    assert (await gateway.call("l3__memory_write", {"scope": "s", "content": "c"}))["is_error"]
    assert fake_mcp.calls("memory_write") == []


async def test_config_hides_by_pattern(fake_mcp, make_gateway):
    gateway = await make_gateway(_servers(fake_mcp.url, hidden_tools=["hu*", "boom"]))
    names = _names(gateway.tools())
    assert "l3__huge" not in names and "l3__boom" not in names and "l3__search" in names


async def test_hidden_and_unknown_tools_are_refused_not_called(fake_mcp, gateway):
    for name in ("l3__state_commit", "l3__nope", "nope__search", "search"):
        r = await gateway.call(name, {"commit_id": "c"})
        assert r["is_error"] and r["error"]["code"] == "NOT_FOUND", name
        assert r["text"].startswith("錯誤 NOT_FOUND:")
    assert fake_mcp.calls("state_commit") == [] and fake_mcp.calls("search") == []


async def test_names_the_model_api_would_refuse_are_left_out(fake_mcp, make_gateway):
    """One such name would fail every request that lists it."""
    cfg = McpServerConfig(url=fake_mcp.url)
    gateway = await make_gateway({"a.b": cfg, "s" * 58: cfg})
    assert _names(gateway.tools()) == {f"{'s' * 58}__boom", f"{'s' * 58}__huge",
                                       f"{'s' * 58}__wide"}


# -- approval (D10)

async def test_approval_rules(gateway):
    assert gateway.needs_approval("l3__code_edit", {"dry_run": False})
    assert gateway.needs_approval("l3__code_edit", {})
    assert gateway.needs_approval("l3__code_edit", {"dry_run": "true"})
    assert not gateway.needs_approval("l3__code_edit", {"dry_run": True})
    assert not gateway.needs_approval("l3__search", {})
    assert gateway.needs_approval("ext__anything", {})                # 不受信任的 server
    assert gateway.needs_approval("ext__code_edit", {"dry_run": True})


async def test_dry_run_exempts_only_a_tool_that_has_one(gateway):
    assert gateway.needs_approval("ext__search", {"dry_run": True})


async def test_subagents_get_no_tool_that_may_need_approval(gateway):
    names = _names(gateway.tools(for_subagent=True))
    assert "l3__search" in names and "l3__code_edit" not in names
    assert not any(name.startswith("ext__") for name in names)


async def test_code_edit_needs_approval_on_every_server(fake_mcp, make_gateway):
    cfg = McpServerConfig(url=fake_mcp.url, trusted=True)
    gateway = await make_gateway({"code": cfg})
    assert gateway.needs_approval("code__code_edit", {"dry_run": False})
    assert not gateway.needs_approval("code__code_edit", {"dry_run": True})  # trusted
    assert _info(gateway, "code__code_edit")["approval"] == "unless_dry_run"
    assert not gateway.needs_approval("code__search", {})
    assert not {"code__memory_write", "code__state_commit"} & _names(gateway.tools())
    r = await gateway.call("code__memory_write", {"scope": "s", "content": "c"})
    assert r["is_error"] and fake_mcp.calls("memory_write") == []


async def test_no_other_tool_is_exempted_by_dry_run(fake_mcp, make_gateway):
    gateway = await make_gateway({"l3": McpServerConfig(
        url=fake_mcp.url, trusted=True, approval_required_tools=["purge"])})
    assert _info(gateway, "l3__purge")["approval"] == "always"
    assert gateway.needs_approval("l3__purge", {"dry_run": True})


# -- calls

async def test_a_call_returns_the_result_as_json_text(fake_mcp, gateway):
    r = await gateway.call("l3__search", {"query": "中文"})
    assert r["is_error"] is False and r["error"] is None
    assert json.loads(r["text"]) == {"hits": ["中文"], "truncated": False}
    assert "中文" in r["text"]
    assert fake_mcp.calls("search") == [{"query": "中文", "limit": 5}]


async def test_error_result_format(gateway):
    r = await gateway.call("l3__boom", {})
    assert r["is_error"] and r["text"].startswith("錯誤 NOT_FOUND:")
    assert r["text"] == "錯誤 NOT_FOUND: nothing there（look elsewhere）"
    assert r["error"] == {
        "code": "NOT_FOUND", "message": "nothing there", "hint": "look elsewhere"}


async def test_an_error_that_is_not_l3s_keeps_its_text(gateway):
    r = await gateway.call("l3__search", {"limit": "many"})
    assert r["is_error"] and r["error"]["code"] == "TOOL_ERROR"
    assert "limit" in r["text"]


async def test_huge_result_truncated_in_gateway(gateway):
    r = await gateway.call("l3__huge", {})
    assert len(r["text"]) <= 20100 and "已截斷" in r["text"]
    assert r["text"] == "x" * 20000 + "…（已截斷，共 2000000 字元）"


async def test_truncation_counts_characters_not_bytes(gateway):
    r = await gateway.call("l3__wide", {})
    full = WIDE
    assert r["text"] == full[:20000] + f"…（已截斷，共 {len(full)} 字元）"
    r["text"].encode("utf-8")  # no character was cut in half


async def test_a_huge_error_message_is_capped(gateway):
    r = await gateway.call("l3__boom", {"size": 50000})
    assert len(r["error"]["message"]) == 20000 and len(r["text"]) <= 20100


async def test_call_raw_returns_the_whole_result(fake_mcp, gateway):
    fake_mcp.files["app.py"] = "a\n" * 30000
    args = {"uri": "code://repo/app.py#f", "op": "replace", "new_code": "b", "dry_run": True}
    r = await gateway.call_raw("l3", "code_edit", args)
    assert len(r["diff"]) > 20000 and set(r["base_hashes"]) == {"app.py"}
    assert fake_mcp.edits == [] and fake_mcp.calls("code_edit", dry_run=False) == []


async def test_call_raw_raises_for_a_failed_call(gateway):
    with pytest.raises(ToolCallError) as caught:
        await gateway.call_raw("l3", "boom", {})
    assert caught.value.result["error"]["code"] == "NOT_FOUND"
    with pytest.raises(ToolCallError):
        await gateway.call_raw("nope", "boom", {})


async def test_the_fake_applies_an_edit_and_checks_its_hash(fake_mcp, gateway):
    args = {"uri": "code://repo/app.py#f", "op": "replace", "new_code": "new\n"}
    dry = await gateway.call_raw("l3", "code_edit", {**args, "dry_run": True})
    apply = {**args, "expected_hash": dry["base_hashes"]["app.py"]}
    assert (await gateway.call("l3__code_edit", apply))["is_error"] is False
    assert fake_mcp.files["app.py"] == "new\n" and fake_mcp.edits == ["app.py"]
    again = await gateway.call("l3__code_edit", apply)
    assert again["error"]["code"] == "CONFLICT"
    assert len(fake_mcp.calls("code_edit", dry_run=False)) == 2


async def test_a_claim_gives_the_arguments_or_withdraws_the_call(fake_mcp, gateway):
    claimed = []

    async def claim():
        claimed.append(1)
        return {"query": "claimed"}

    async def withdraw():
        raise CallWithdrawn("no")

    connection = gateway._connections["l3"]
    client = connection.client
    assert not (await gateway.call("l3__search", {"query": "x"}, claim=claim))["is_error"]
    with pytest.raises(CallWithdrawn):
        await gateway.call("l3__search", {"query": "y"}, claim=withdraw)
    assert [c["query"] for c in fake_mcp.calls("search")] == ["claimed"]
    assert connection.client is client and gateway.status()["l3"]

    async def refused():
        raise ConnectionError("down")

    connection._acquire = refused
    assert (await gateway.call("l3__search", {}, claim=claim))["is_error"]
    assert claimed == [1]


# -- servers that fail

async def test_down_server_marked(fake_mcp, make_gateway):
    servers = {"l3": McpServerConfig(url=fake_mcp.url, trusted=True),
               "dead": McpServerConfig(url=f"http://127.0.0.1:{free_port()}/mcp")}
    g = await make_gateway(servers)
    assert g.status() == {"l3": True, "dead": False}
    assert not any(t["server"] == "dead" for t in g.tools())


async def test_a_stopped_server_is_an_error_result_and_reconnects(fake_mcp, gateway):
    await fake_mcp.stop()
    r = await gateway.call("l3__search", {})
    assert r["is_error"] and r["error"]["code"] == "SOURCE_UNAVAILABLE"
    assert gateway.status()["l3"] is False
    await fake_mcp.start()
    assert (await gateway.call("l3__search", {}))["is_error"] is False
    assert gateway.status()["l3"] is True


async def test_a_timeout_is_an_error_result_and_is_not_retried(fake_mcp, make_gateway):
    gateway = await make_gateway(_servers(fake_mcp.url), call_timeout=0.3)
    calls = 0

    async def stuck(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(2)

    fake_mcp.stall = stuck
    r = await gateway.call("l3__search", {})
    assert r["is_error"] and r["error"]["code"] == "TIMEOUT"
    assert calls == 1 and gateway.status()["l3"] is True


# -- a server that was down is listed again

async def test_a_server_down_at_connect_is_discovered_later(fake_mcp, make_gateway):
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url), retry_interval=0)
    assert gateway.status() == {"l3": False, "ext": False} and gateway.tools() == []
    r = await gateway.call("l3__search", {})
    assert r["error"]["code"] == "SOURCE_UNAVAILABLE"
    await fake_mcp.start()
    await gateway.refresh()
    assert gateway.status() == {"l3": True, "ext": True}
    assert {"l3__search", "ext__search"} <= _names(gateway.tools())


async def test_tools_starts_a_rediscovery(fake_mcp, make_gateway):
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url), retry_interval=0)
    await fake_mcp.start()
    async with asyncio.timeout(5):
        while "l3__search" not in _names(gateway.tools()):
            await asyncio.sleep(0.02)
    assert gateway.status()["l3"] is True


async def test_a_call_discovers_its_server_first(fake_mcp, make_gateway):
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url), retry_interval=0)
    await fake_mcp.start()
    results = await asyncio.gather(*(gateway.call("l3__search", {}) for _ in range(3)))
    assert [r["is_error"] for r in results] == [False] * 3
    assert gateway.status() == {"l3": True, "ext": False}  # only the server named


async def test_rediscovery_is_rate_limited(fake_mcp, make_gateway):
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url))  # at most once per 10 s
    await fake_mcp.start()
    await gateway.refresh()
    assert gateway.tools() == []
    assert (await gateway.call("l3__search", {}))["error"]["code"] == "SOURCE_UNAVAILABLE"
    assert gateway.status()["l3"] is False and fake_mcp.calls("search") == []


async def test_a_failed_rediscovery_keeps_the_known_tools(fake_mcp, make_gateway):
    gateway = await make_gateway(_servers(fake_mcp.url), retry_interval=0)
    await fake_mcp.stop()
    assert (await gateway.call("l3__search", {}))["is_error"]
    await gateway.refresh()
    assert "l3__search" in _names(gateway.tools())
    assert (await gateway.call("l3__search", {}))["error"]["code"] == "SOURCE_UNAVAILABLE"


async def test_call_raw_does_not_stand_in_for_a_listing(fake_mcp, make_gateway):
    """D15: the run-start memory_context may be the first thing to reach a recovered L3."""
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url), retry_interval=0)
    await fake_mcp.start()
    await gateway.call_raw("l3", "search", {})
    assert gateway.status()["l3"] is False  # reached, but not listed
    await gateway.refresh()
    assert gateway.status()["l3"] is True and "l3__search" in _names(gateway.tools())
    assert (await gateway.call("l3__search", {}))["is_error"] is False
    assert len(fake_mcp.calls("search")) == 2


async def test_a_server_that_answers_is_listed_without_waiting(fake_mcp, make_gateway):
    """Down at the start and back within the interval: a run that begins has its tools."""
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url))
    await fake_mcp.start()
    await gateway.refresh()
    assert gateway.tools() == []  # tried a moment ago
    await gateway.call_raw("l3", "memory_context", {"session_id": "s"})
    await gateway.refresh()
    assert "l3__search" in _names(gateway.tools()) and gateway.status()["l3"] is True


async def test_retry_now_does_not_wait_for_the_interval(fake_mcp, make_gateway):
    await fake_mcp.stop()
    gateway = await make_gateway(_servers(fake_mcp.url))
    await fake_mcp.start()
    gateway.retry_now()
    await gateway.refresh()
    assert gateway.status() == {"l3": True, "ext": True}


async def test_connect_and_a_rediscovery_share_one_listing(fake_mcp, monkeypatch):
    gateway = ToolGateway(_servers(fake_mcp.url), retry_interval=0)
    listed, discover = [], gateway._discover

    async def counted(server):
        listed.append(server)
        await discover(server)

    monkeypatch.setattr(gateway, "_discover", counted)
    try:
        await asyncio.gather(gateway.connect(), gateway.refresh(), gateway.connect())
        assert sorted(listed) == ["ext", "l3"]
        assert gateway.status() == {"l3": True, "ext": True}
    finally:
        await gateway.aclose()


async def test_a_listing_that_raises_is_logged_and_leaves_others_up(fake_mcp, monkeypatch, caplog):
    gateway = ToolGateway(_servers(fake_mcp.url), retry_interval=0)
    discover = gateway._discover

    async def broken(server):
        if server == "ext":
            raise RuntimeError("unexpected")
        await discover(server)

    monkeypatch.setattr(gateway, "_discover", broken)
    try:
        await gateway.connect()
        assert gateway.status() == {"l3": True, "ext": False}
        assert "l3__search" in _names(gateway.tools())
        assert any("ext" in r.getMessage() and "unexpected" in r.getMessage()
                   for r in caplog.records if r.levelname == "ERROR")
    finally:
        await gateway.aclose()
