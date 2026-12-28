"""The tool definitions a conversation is sent with: chosen once per thread, and the same in
every request of it. Whether a call may run is still decided by the rules of the moment."""

import asyncio
import json

import pytest

from agentloop.config import L2Config
from agentloop.loop.subagent import SPAWN
from agentloop.mcp.state_store import StateUnavailable
from agentloop.mcp.tool_gateway import ToolGateway
from conftest import all_events, run_to_end, start_run, wait_status, wait_until
from fake_mcp_server import FakeMcpServer
from fake_state_mcp import free_port

TITLE = {"text": "t"}
pytestmark = pytest.mark.usefixtures("valid_requests")


def _call(name, thinking="想", **input):
    return {"thinking": thinking, "tool_calls": [{"name": name, "input": input}]}


SEARCH = _call("l3__search", query="x")


def _sent(llm):
    """The tools of each request of a conversation, as text: the order counts too."""
    return [json.dumps(r["tools"]) for r in llm.requests if r["tools"]]


def _names(tools: str) -> set[str]:
    return {tool["name"] for tool in json.loads(tools)}


def _descriptions(tools: str) -> list[str]:
    return [tool["description"] for tool in json.loads(tools)]


def _result(llm, request=-1):
    [block] = llm.requests[request]["messages"][-1]["content"]
    return block


async def _post(client, rid, action, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == 200, r.text


@pytest.fixture
async def second(fake_mcp, services_factory, client_for, store):
    """A second MCP server, gh, that comes and goes, and processes of L2 that use both."""
    class Second:
        port = free_port()
        server = None

        async def up(self):
            self.server = FakeMcpServer()
            self.server.port = self.port
            await self.server.start()

        async def down(self):
            if self.server is not None:
                await self.server.stop()
                self.server = None

        async def process(self, **gh):
            """The client of a new process, with its own gateway."""
            servers = L2Config.model_validate({"mcp_servers": {
                "l3": {"url": fake_mcp.url},
                "gh": {"url": f"http://127.0.0.1:{self.port}/mcp", "trusted": True, **gh},
            }}).mcp_servers
            tools = ToolGateway(servers, retry_interval=0)
            gateways.append(tools)
            await tools.connect()
            services = services_factory(store, tools)
            await services.runs.recover()
            return client_for(services)

    gateways, second = [], Second()
    yield second
    for tools in gateways:
        await tools.aclose()
    await second.down()


async def test_a_server_that_comes_up_changes_nothing_in_the_run(second, gated_llm):
    client = await second.process()
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await second.up()
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    gated_llm.release_turn(_call("l3__search", query="y"))
    await gated_llm.wait_called(3)
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    first, *later = _sent(gated_llm)
    assert later == [first] * 2 and "gh__search" not in _names(first) and SPAWN in _names(first)
    gated_llm.release("t")
    await client.services.sessions.wait_idle()
    r = await client.post(f"/sessions/{sid}/runs", json={"prompt": "q", "loop": "react"})
    await gated_llm.wait_called(5)
    assert "gh__search" in _names(_sent(gated_llm)[-1])  # the next run has them
    gated_llm.release("ok")
    await wait_status(client, r.json()["run_id"], "completed")


@pytest.mark.parametrize("edits", [False, True])
async def test_a_server_that_is_away_after_a_restart(second, gated_llm, edits):
    await second.up()
    client = await second.process()
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    await client.services.shutdown()
    await second.down()
    client = await second.process()
    await _post(client, rid, "resume", **({"edit_prompt": "more"} if edits else {}))
    await gated_llm.wait_called(2)
    gated_llm.release_turn(_call("gh__search", query="x"))  # it was told of that one
    await gated_llm.wait_called(3)
    assert _result(gated_llm)["is_error"]
    assert "SOURCE_UNAVAILABLE" in _result(gated_llm)["content"]
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    first, *later = _sent(gated_llm)
    assert later == [first] * 2 and "gh__search" in _names(first)


async def test_changed_descriptions_reach_the_next_thread(client, gateway, gated_llm):
    tool = gateway._tools["l3"]["l3__search"]
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    tool["description"] = "新的說明"
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume", loop="plan_execute")  # another loop, another thread
    await gated_llm.wait_called(3)
    gated_llm.release_turn({"json": {"steps": ["a"]}})
    await gated_llm.wait_called(4)
    first, second, third = _sent(gated_llm)
    assert first == second and "新的說明" not in _descriptions(first)
    assert "新的說明" in _descriptions(third)


async def test_a_server_that_is_back_is_found_before_the_choice(second, fake_llm):
    """However recent the last try: what is missing now stays missing for the thread."""
    client = await second.process()
    client.services.tools._retry_interval = 60
    await second.up()
    fake_llm.load([{"text": "ok"}, TITLE])
    await run_to_end(client, "q")
    assert "gh__search" in _names(_sent(fake_llm)[0])


async def test_a_child_has_a_list_of_its_own(second, gated_llm, store):
    client = await second.process()
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await second.up()
    gated_llm.release_turn(_call(SPAWN, task="x"))
    await gated_llm.wait_called(2)
    [child] = [r for r in await store.run_list() if r["parent_run_id"]]
    assert _names(child["tools"]["json"]) == _names(_sent(gated_llm)[1])
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(3)
    gated_llm.release("c")
    await gated_llm.wait_called(4)
    gated_llm.release("p")
    await wait_status(client, rid, "completed")
    root, child1, child2, root2 = _sent(gated_llm)
    assert root == root2 and child1 == child2
    assert SPAWN not in _names(child1) and "gh__search" in _names(child1) - _names(root)
    assert not {n for n in _names(child1) if n.endswith("code_edit")}
    assert (await store.run_get(child["run_id"]))["tools"] is None
    gated_llm.release("t")


async def test_the_present_rules_decide_not_the_stored_list(second, gated_llm):
    """Of the tools the model was told of one is hidden by now, and one needs an approval."""
    await second.up()
    client = await second.process()
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    await client.services.shutdown()
    client = await second.process(hidden_tools=["wide"], approval_required_tools=["search"])
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert {"gh__wide", "gh__search"} <= _names(_sent(gated_llm)[1])
    gated_llm.release_turn(_call("gh__wide"))
    await gated_llm.wait_called(3)
    assert "NOT_FOUND" in _result(gated_llm)["content"]
    gated_llm.release_turn(_call("gh__search", query="x"))
    await wait_status(client, rid, "awaiting_approval")
    assert second.server.calls("wide") == second.server.calls("search") == []
    assert len(set(_sent(gated_llm))) == 1


async def test_a_run_from_before_the_list_was_stored(client, gated_llm, store, fake_mcp):
    fake_mcp.memory_context = {"facts": [{"statement": "第一"}], "instructions": []}
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    del client.services.runs._runs[rid].record["tools"]
    fake_mcp.memory_context = {"facts": [{"statement": "第二"}], "instructions": []}
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert _sent(gated_llm)[1] == (await store.run_get(rid))["tools"]["json"]
    first, second = [r["system"] for r in gated_llm.requests]
    assert first == second and "第一" in first  # what it had it keeps


async def test_the_list_is_stored_first_once_and_shown_to_nobody(
        client, gated_llm, store, monkeypatch):
    commits = []
    real = store.commit

    async def commit(*args, **kwargs):
        commits.append((len(gated_llm.requests), kwargs.get("run_fields") or {}))
        return await real(*args, **kwargs)

    monkeypatch.setattr(store, "commit", commit)
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    assert (await store.run_get(rid))["tools"]["json"] == _sent(gated_llm)[0]

    async def away(id):
        raise StateUnavailable("x")

    async def shown():
        return [(await client.get(path)).text for path in (
            f"/runs/{rid}", f"/sessions/{sid}", "/sessions")]

    texts = await shown()
    monkeypatch.setattr(store, "run_get", away)
    texts += await shown()
    monkeypatch.undo()
    monkeypatch.setattr(store, "commit", commit)
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    texts += [json.dumps(await all_events(client, rid)), *await shown()]
    assert not [t for t in texts if "input_schema" in t or '"tools"' in t]
    assert [(n, bool(f["tools"])) for n, f in commits if "tools" in f] == [(0, True), (2, False)]
    assert (await store.run_get(rid))["tools"] is None  # nor kept in what is listed
    gated_llm.release("t")


async def test_a_server_that_hangs_holds_a_run_up_once(client, gateway, gated_llm, monkeypatch):
    """The gateway's time for a listing, and none later while the model is not calling."""
    asked = []

    async def refresh():
        asked.append(len(gated_llm.requests))

    monkeypatch.setattr(gateway, "refresh", refresh)
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    assert asked == [0]
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    assert asked == [0]
    gated_llm.release("t")
    await wait_until(lambda: asyncio.sleep(0, len(gated_llm.requests)), lambda n: n == 2)
