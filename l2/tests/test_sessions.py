"""Sessions over REST: titles and the user's instructions."""

from agentloop.mcp.state_store import StateUnavailable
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
    assert published[-1] == listed[0] and listed[0]["title"] == "標題"
    assert listed[0]["latest_run"] == {"run_id": rid, "status": "completed", "pause_reason": None,
                                       "loop": "react"}
    statuses = [p["latest_run"]["status"] for p in published if p["latest_run"]]
    assert statuses[:3] == ["queued", "running", "completed"]


async def test_title_failure_is_ignored(client, fake_llm):
    fake_llm.load([{"text": "ok"}])  # nothing left for the title
    sid, rid = await run_to_end(client, "q")
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "新對話"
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
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "新對話"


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
    assert (await store.session_get(sid))["meta"]["title"] == "新對話"
    await _next_run(client, sid)
    assert (await store.session_get(sid))["meta"]["title"] == "第二"


async def test_a_failed_title_is_made_by_the_next_run(client, fake_llm, store):
    fake_llm.load([{"text": "ok"}])  # nothing left for the title
    sid, _ = await run_to_end(client, "q")
    fake_llm.load([{"text": "ok"}, {"text": "第二"}])
    await _next_run(client, sid)
    assert (await store.session_get(sid))["meta"]["title"] == "第二"
