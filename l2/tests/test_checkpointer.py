"""CommitCheckpointer: LangGraph's saves wait in the pending commit until take()."""

import uuid
from typing import TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from agentloop.loop.checkpointer import CommitCheckpointer
from agentloop.mcp.state_store import InMemoryStateStore


class S(TypedDict):
    n: int


def _graph(asked: list):
    async def one(state):
        return {"n": state["n"] + 1}

    async def ask(state):
        asked.append(state["n"])
        answer = interrupt({"q": state["n"]})
        return {"n": state["n"] + answer}

    graph = StateGraph(S)
    graph.add_node("one", one)
    graph.add_node("ask", ask)
    graph.add_edge(START, "one")
    graph.add_edge("one", "ask")
    graph.add_edge("ask", END)
    return graph


async def _commit(store, saver, thread):
    cp = saver.take(thread)
    await store.commit(str(uuid.uuid4()), store.run_id, checkpoint=cp["checkpoint"],
                       writes=cp["writes"])


@pytest.fixture
async def store():
    store = InMemoryStateStore()
    sid = await store.session_create({})
    store.run_id = await store.run_create({"session_id": sid, "status": "running"})
    return store


CONFIG = {"configurable": {"thread_id": "t"}}


async def test_nothing_reaches_the_store_until_taken(store):
    saver = CommitCheckpointer(store)
    app = _graph([]).compile(checkpointer=saver)
    async for _ in app.astream({"n": 0}, CONFIG, durability="sync"):
        assert await store.checkpoint_get("t") is None
    # Read back from the pending commit alone.
    state = await app.aget_state(CONFIG)
    assert state.values == {"n": 1} and state.next == ("ask",)
    taken = saver.take("t")
    assert taken["checkpoint"]["thread_id"] == "t" and isinstance(taken["checkpoint"]["checkpoint"], bytes)
    assert all(isinstance(w["value"], bytes) for w in taken["writes"])
    assert saver.take("t") == {"checkpoint": None, "writes": []}


async def test_interrupt_resumes_from_the_store_with_a_new_checkpointer(store):
    """As after a restart: only what was committed is there."""
    asked = []
    first = CommitCheckpointer(store)
    app = _graph(asked).compile(checkpointer=first)
    async for _ in app.astream({"n": 0}, CONFIG, durability="sync"):
        pass
    await _commit(store, first, "t")

    second = CommitCheckpointer(store)
    app = _graph(asked).compile(checkpointer=second)
    assert (await app.aget_state(CONFIG)).next == ("ask",)
    async for _ in app.astream(Command(resume=10), CONFIG, durability="sync"):
        pass
    assert (await app.aget_state(CONFIG)).values == {"n": 11}  # pending commit + store
    await _commit(store, second, "t")
    third = _graph(asked).compile(checkpointer=CommitCheckpointer(store))
    state = await third.aget_state(CONFIG)
    assert state.values == {"n": 11} and state.next == () and asked == [1, 1]


async def test_writes_after_a_commit_join_the_stored_checkpoint(store):
    saver = CommitCheckpointer(store)
    app = _graph([]).compile(checkpointer=saver)
    async for _ in app.astream({"n": 0}, CONFIG, durability="sync"):
        pass
    await _commit(store, saver, "t")
    config = (await app.aget_state(CONFIG)).config
    await saver.aput_writes(config, [("n", 5)], "task-x", "p")
    found = await saver.aget_tuple(CONFIG)
    stored = (await store.checkpoint_get("t"))["pending_writes"]
    assert len(found.pending_writes) == len(stored) + 1
    assert ("task-x", "n", 5) in found.pending_writes


async def test_a_regular_write_is_kept_once_a_special_one_replaced(store):
    saver = CommitCheckpointer(store)
    config = {"configurable": {"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": "1"}}
    await saver.aput_writes(config, [("n", 1)], "a")
    await saver.aput_writes(config, [("n", 2)], "a")
    await saver.aput_writes(config, [("__resume__", 1)], "a")
    await saver.aput_writes(config, [("__resume__", 2)], "a")
    values = {(w["channel"], w["idx"]): saver.serde.loads_typed((w["type"], w["value"]))
              for w in saver.take("t")["writes"]}
    assert values == {("n", 0): 1, ("__resume__", -4): 2}


async def test_list_newest_first_across_pending_and_store(store):
    saver = CommitCheckpointer(store)
    app = _graph([]).compile(checkpointer=saver)
    async for _ in app.astream({"n": 0}, CONFIG, durability="sync"):
        pass
    pending_id = saver._pending["t"].checkpoint["checkpoint_id"]
    listed = [t.config["configurable"]["checkpoint_id"] async for t in saver.alist(CONFIG)]
    assert listed[0] == pending_id and listed == sorted(listed, reverse=True)
    assert len([t async for t in saver.alist(CONFIG, limit=1)]) == 1


async def test_subgraph_namespaces_are_refused(store):
    saver = CommitCheckpointer(store)
    with pytest.raises(NotImplementedError):
        await saver.aget_tuple({"configurable": {"thread_id": "t", "checkpoint_ns": "sub:1"}})


async def test_delete_thread(store):
    saver = CommitCheckpointer(store)
    app = _graph([]).compile(checkpointer=saver)
    async for _ in app.astream({"n": 0}, CONFIG, durability="sync"):
        pass
    await _commit(store, saver, "t")
    await saver.adelete_thread("t")
    assert await saver.aget_tuple(CONFIG) is None
