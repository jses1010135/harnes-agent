"""Sessions over REST: titles and the user's instructions."""

import asyncio

import pytest

from agentloop.mcp.state_store import StateError, StateUnavailable
from conftest import run_to_end, start_run, wait_status


async def test_user_instruction_saved_and_listed(client, fake_llm):
    fake_llm.load([{"text": "ok"}, {"text": "t"}]); sid, _ = await run_to_end(client, "只改 billing")
    msgs = (await client.get(f"/sessions/{sid}/messages")).json()
    assert [m["content"] for m in msgs] == ["只改 billing"] and msgs[0]["message_kind"] == "prompt"


async def test_auto_title_then_user_title_sticks(client, fake_llm):
    fake_llm.load([{"text": "ok"}, {"text": "自動標題"}]); sid, _ = await run_to_end(client, "q")
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "自動標題"
    await client.patch(f"/sessions/{sid}", json={"title": "我的"})
    assert (await client.get("/sessions")).json()[0]["title"] == "我的"


async def test_new_session(client):
    r = await client.post("/sessions")
    assert r.status_code == 201
    session = r.json()
    assert session["meta"] == {"title": "新對話", "title_source": "auto"}
    assert session["title"] == "新對話"  # as in the summaries
    got = (await client.get(f"/sessions/{session['session_id']}")).json()
    assert got == {"session": session, "runs": []}


async def test_unknown_session_is_404(client):
    assert (await client.get("/sessions/nope")).status_code == 404
    assert (await client.patch("/sessions/nope", json={"title": "x"})).status_code == 404
    assert (await client.get("/sessions/nope/messages")).status_code == 404


async def test_session_updated_data_is_a_sessions_item(client, fake_llm):
    """Spec 3.1: session.updated carries one GET /sessions item."""
    published = []
    client.services.events.publish_session = published.append
    fake_llm.load([{"text": "ok"}, {"text": "標題"}])
    sid, rid = await run_to_end(client, "q")
    listed = (await client.get("/sessions")).json()
    # A commit after the last event may move updated_at.
    assert {**published[-1], "updated_at": None} == {**listed[0], "updated_at": None}
    assert listed[0]["title"] == "標題"
    assert listed[0]["latest_run"] == {"run_id": rid, "status": "completed", "pause_reason": None,
                                       "loop": "react"}
    statuses = [p["latest_run"]["status"] for p in published if p["latest_run"]]
    assert statuses[:3] == ["queued", "running", "completed"]


async def test_the_last_session_updated_is_the_newest(client, gated_llm, store):
    """Two publishes of a session overlap, and the read of the first is answered last."""
    published = []
    client.services.events.publish_session = published.append
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await wait_status(client, rid, "running")
    session_list, held, go, calls = store.session_list, asyncio.Event(), asyncio.Event(), 0

    async def slow_first():
        nonlocal calls
        calls += 1
        first, listed = calls == 1, await session_list()
        if first:
            held.set()
            await go.wait()
        return listed

    store.session_list = slow_first
    patch = asyncio.create_task(client.patch(f"/sessions/{sid}", json={"title": "A"}))
    await held.wait()
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    await asyncio.sleep(0.05)  # the run's own publish overlaps now
    go.set()
    await patch
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()
    assert published[-1]["latest_run"]["status"] == "completed"


async def test_title_failure_is_ignored(client, fake_llm):
    fake_llm.load([{"text": "ok"}])  # nothing left for the title
    sid, rid = await run_to_end(client, "q")
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "q"
    assert (await client.get(f"/runs/{rid}")).json()["run"]["status"] == "completed"


async def test_only_the_first_run_names_the_session(client, fake_llm):
    fake_llm.load([{"text": "ok"}, {"text": "第一"}, {"text": "ok"}])
    sid, _ = await run_to_end(client, "q")
    r = await client.post(f"/sessions/{sid}/runs", json={"prompt": "again", "loop": "react"})
    await wait_status(client, r.json()["run_id"], "completed")
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "第一"
    assert len(fake_llm.requests) == 3


async def test_user_title_is_not_replaced(client, gated_llm):
    sid, rid = await start_run(client, "q")
    await client.patch(f"/sessions/{sid}", json={"title": "我的"})
    gated_llm.release(text="ok")
    await wait_status(client, rid, "completed")
    gated_llm.release(text="自動")
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()
    meta = (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]
    assert meta == {"title": "我的", "title_source": "user"}


async def test_shutdown_cancels_the_title(client, gated_llm):
    sid, rid = await start_run(client, "q")
    gated_llm.release(text="ok")
    await wait_status(client, rid, "completed")
    await client.services.runs.wait_idle()
    await gated_llm.wait_called(2)  # the title waits for its turn
    await client.services.shutdown()
    await client.services.sessions.wait_idle()
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "q"


async def test_a_failed_first_run_leaves_the_title_to_the_next(client, fake_llm):
    sid, rid = await start_run(client, "q")  # the script is empty: it fails
    await wait_status(client, rid, "failed")
    await client.services.runs.wait_idle()
    fake_llm.load([{"text": "ok"}, {"text": "第二"}])
    r = await client.post(f"/sessions/{sid}/runs", json={"prompt": "again", "loop": "react"})
    await wait_status(client, r.json()["run_id"], "completed")
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "第二"


async def _next_run(client, sid, prompt="again"):
    r = await client.post(f"/sessions/{sid}/runs", json={"prompt": prompt, "loop": "react"})
    assert r.status_code == 201, r.text
    await wait_status(client, r.json()["run_id"], "completed")
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()


async def test_a_title_missed_in_an_outage_is_made_by_the_next_run(client, fake_llm, store):
    fake_llm.load([{"text": "ok"}, {"text": "ok"}, {"text": "第二"}])
    real_get, real_list = store.session_get, store.run_list

    async def session_get(id):
        if await real_list(id, "completed"):
            raise StateUnavailable("down")
        return await real_get(id)

    async def run_list(session_id=None, status=None):
        if status == "completed":
            raise StateUnavailable("down")
        return await real_list(session_id, status)

    store.session_get, store.run_list = session_get, run_list
    sid, _ = await run_to_end(client, "q")
    store.session_get, store.run_list = real_get, real_list
    assert (await store.session_get(sid))["meta"]["title"] == "q"
    await _next_run(client, sid)
    assert (await store.session_get(sid))["meta"]["title"] == "第二"


async def test_a_failed_title_is_made_by_the_next_run(client, fake_llm, store):
    fake_llm.load([{"text": "ok"}])  # nothing left for the title
    sid, _ = await run_to_end(client, "q")
    fake_llm.load([{"text": "ok"}, {"text": "第二"}])
    await _next_run(client, sid)
    assert (await store.session_get(sid))["meta"]["title"] == "第二"


# -- the provisional title

async def _title(client, sid):
    session = (await client.get(f"/sessions/{sid}")).json()["session"]
    [listed] = [s for s in (await client.get("/sessions")).json() if s["session_id"] == sid]
    assert session["title"] == session["meta"]["title"] == listed["title"]
    return session["title"], session["meta"]["title_source"]


@pytest.mark.parametrize("prompt, title", [
    ("查 A", "查 A"), ("  第一行\n\t第二行 ", "第一行 第二行"), ("字" * 40, "字" * 40),
    ("字" * 41, "字" * 40 + "…"), (" \n ", "新對話")])
async def test_the_first_prompt_names_the_session_at_once(client, gated_llm, prompt, title):
    published = []
    client.services.events.publish_session = published.append
    sid, rid = await start_run(client, prompt)
    assert await _title(client, sid) == (title, "auto")
    assert {p["title"] for p in published if p["latest_run"]} == {title}
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    gated_llm.release("自動")
    await client.services.runs.wait_idle()
    await client.services.sessions.wait_idle()
    meta = (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]
    assert meta == {"title": "自動", "title_source": "auto"}


async def test_a_later_prompt_does_not_name_the_session(client, fake_llm):
    fake_llm.load([{"text": "ok"}])  # nothing left for the title
    sid, _ = await run_to_end(client, "第一個")
    fake_llm.load([{"text": "ok"}])
    await _next_run(client, sid, "第二個")
    assert await _title(client, sid) == ("第一個", "auto")


async def test_a_title_of_the_users_before_the_first_run_stays(client, fake_llm):
    sid = (await client.post("/sessions")).json()["session_id"]
    await client.patch(f"/sessions/{sid}", json={"title": "新對話"})  # even this one
    fake_llm.load([{"text": "ok"}, {"text": "自動"}])
    await _next_run(client, sid, "q")
    assert await _title(client, sid) == ("新對話", "user")


@pytest.mark.parametrize("when", ["provisional", "generated"])
async def test_a_title_given_while_l2_names_the_session_wins(client, fake_llm, store, when):
    """However the two overlap: here the user's request comes between L2's read and write."""
    fake_llm.load([{"text": "ok"}, {"text": "自動"}])
    ours = "q" if when == "provisional" else "自動"
    real, asked = store.session_update, []

    async def session_update(id, meta):
        if meta["title"] == ours:
            asked.append(asyncio.create_task(
                client.patch(f"/sessions/{id}", json={"title": "我的"})))
            await asyncio.sleep(0.05)
        await real(id, meta)

    store.session_update = session_update
    sid, _ = await run_to_end(client, "q")
    assert (await asked[0]).status_code == 200
    await client.services.sessions.wait_idle()
    assert await _title(client, sid) == ("我的", "user")


async def test_a_run_begins_though_the_session_cannot_be_named(client, fake_llm, store):
    async def refused(id, meta):
        raise StateError("INVALID_ARGUMENT", "no")

    store.session_update = refused
    fake_llm.load([{"text": "ok"}, {"text": "自動"}])
    sid, _ = await run_to_end(client, "q")
    assert await _title(client, sid) == ("新對話", "auto")
