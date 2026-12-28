"""L2 with a real L3 (server and worker) and L4: what a run leaves on disk and in the store."""

import hashlib
import json

import pytest

from agentloop.loop.state import OUTCOME_UNKNOWN
from conftest import (
    all_events, assert_valid_requests, run_to_end, start_run, wait_event, wait_status, wait_until)

pytest.importorskip("agentknow")
pytest.importorskip("ctxstore")
pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("valid_requests")]

AGENT_TOOLS = {"search", "read", "browse", "index_status", "memory_context", "db_query",
               "code_overview", "code_symbol", "code_edit"}
SEARCH = {"tool_calls": [{"name": "l3__search", "input": {"query": "請假"}}]}
TITLE = {"text": "標題"}


async def _post(client, path, expect=200, **body):
    r = await client.post(path, json=body)
    assert r.status_code == expect, r.text
    return r.json()


def _of(events, type):
    return [e["data"] for e in events if e["type"] == type]


def _statuses(events, rid):
    return [e["data"]["status"] for e in events
            if e["type"] == "run.status" and e["run_id"] == rid]


async def _log(l3, client, rid) -> list[dict]:
    """The run's events, read from L3 without L2's store: numbered without a gap."""
    stored = await l3.state_events_read(rid)
    assert [e["seq"] for e in stored] == list(range(1, len(stored) + 1))
    events = await all_events(client, rid)
    assert [(e["seq"], e["type"]) for e in events] == [(e["seq"], e["type"]) for e in stored]
    return events


def _results(llm, n=-1) -> list[tuple[str, bool]]:
    """The tool results that open the last message of the n-th request."""
    return [(b["content"], b["is_error"]) for b in llm.requests[n]["messages"][-1]["content"]
            if b["type"] == "tool_result"]


def _said(llm, n=-1) -> str:
    return json.dumps(llm.requests[n]["messages"], ensure_ascii=False)


# -- the brief's

async def test_full_stack_run(l4_gateway, l3_server, l2_app, fake_llm):     # 真的 L4 與 L3，假的 LLM
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "請假"}}]}, {"text": "完成"}, {"text": "標題"}])
    sid = (await l2_app.post("/sessions")).json()["session_id"]
    rid = (await l2_app.post(f"/sessions/{sid}/runs", json={"prompt": "請假規定", "loop": "react"})).json()["run_id"]
    await wait_status(l2_app, rid, "completed")
    seqs = [e["seq"] for e in await l3_server.state_events_read(rid)]
    assert seqs == list(range(1, len(seqs) + 1))
    assert [m["content"] for m in (await l2_app.get(f"/sessions/{sid}/messages")).json()] == ["請假規定"]

    await l2_app.services.sessions.wait_idle()
    [session] = [s for s in (await l2_app.get("/sessions")).json() if s["session_id"] == sid]
    assert session["title"] == "標題" and session["latest_run"]["status"] == "completed"


# -- tools

async def test_the_tools_are_l3s_nine(client, l3_server, fake_llm):
    assert set(await l3_server.tools("mcp")) == AGENT_TOOLS
    fake_llm.load([{"text": "好"}, TITLE])
    await run_to_end(client, "q")
    offered = {tool["name"] for tool in fake_llm.requests[0]["tools"]}
    assert offered == {f"l3__{name}" for name in AGENT_TOOLS} | {"l2__spawn_subagent"}
    assert (await client.get("/health")).json() == {
        "status": "ok", "mcp": {"l3": True}, "state": True}


async def test_the_model_reads_what_l3_finds_and_l3s_errors(
        client, l3_server, stack_folder, fake_llm):
    """A document added, indexed by the worker, found, and read; then a URI there is not."""
    folder = stack_folder / "handbook"
    folder.mkdir()
    (folder / "leave.md").write_text("# 請假\n\n特休須在三天前申請。\n", encoding="utf-8")
    await l3_server.call("docs_add", collection="handbook", path=str(folder))

    async def hits():
        return (await l3_server.call("search", query="特休", scope="doc://handbook"))["hits"]

    await wait_until(hits, bool, 20)
    fake_llm.load([
        {"tool_calls": [
            {"name": "l3__search", "input": {"query": "特休", "scope": "doc://handbook"}},
            {"name": "l3__read", "input": {"uri": "doc://handbook/none.md"}}]},
        {"text": "三天前"}, TITLE])
    _, rid = await run_to_end(client, "特休怎麼請")
    (found, failed), (error, is_error) = _results(fake_llm, 1)
    assert not failed and "doc://handbook/leave.md" in found
    assert is_error and error.startswith("錯誤 NOT_FOUND: ")
    events = await _log(l3_server, client, rid)
    assert [e["tool"] for e in _of(events, "tool.finished")] == ["l3__search"]
    assert [(e["tool"], e["code"]) for e in _of(events, "tool.error")] == [
        ("l3__read", "NOT_FOUND")]


# -- code_edit

async def _asked(client, llm, repo, **edit) -> tuple[str, dict]:
    """A run waiting for the approval of repo.edit(): (its id, approval.requested's data)."""
    llm.load([repo.edit(**edit)])
    _, rid = await start_run(client, "改 total")
    await wait_status(client, rid, "awaiting_approval")
    assert repo.file.read_bytes() == repo.BEFORE
    return rid, (await wait_event(client, rid, "approval.requested"))["data"]


async def test_an_approved_edit_is_on_disk(client, l3_server, fake_llm, repo):
    rid, asked = await _asked(client, fake_llm, repo)
    preview = asked["preview"]
    assert preview["files"] == ["pay.py"]
    assert preview["base_hashes"] == {"pay.py": hashlib.sha256(repo.BEFORE).hexdigest()}
    assert "-    return sum(items)\n+    return sum(items) + 1" in preview["diff"]

    fake_llm.load([{"text": "改好了"}, TITLE])
    path = f"/runs/{rid}/approvals/{asked['approval_id']}"
    await _post(client, path, decision="approve")
    await wait_status(client, rid, "completed")
    assert repo.file.read_bytes() == b"def total(items):\n    return sum(items) + 1\n"
    [(result, is_error)] = _results(fake_llm, 1)
    result = json.loads(result)
    assert not is_error and result["dry_run"] is False and result["edit_id"]
    assert result["new_hashes"] == {"pay.py": hashlib.sha256(repo.file.read_bytes()).hexdigest()}
    events = await _log(l3_server, client, rid)
    assert [(e["decision"], e["by"]) for e in _of(events, "approval.resolved")] == [
        ("approve", "user")]
    await _post(client, path, 409, decision="approve")  # once only


async def test_a_rejected_edit_changes_nothing(client, l3_server, fake_llm, repo):
    rid, asked = await _asked(client, fake_llm, repo)
    fake_llm.load([{"text": "好，不改"}, TITLE])
    await _post(client, f"/runs/{rid}/approvals/{asked['approval_id']}",
                decision="reject", reason="先不要")
    await wait_status(client, rid, "completed")
    assert repo.file.read_bytes() == repo.BEFORE
    assert _results(fake_llm, 1) == [("使用者拒絕：先不要", True)]
    assert not _of(await _log(l3_server, client, rid), "tool.started")


async def test_an_edit_of_a_file_changed_after_the_preview_is_a_conflict(
        client, l3_server, fake_llm, repo):
    """What the user approved is the change to the file as it was shown."""
    rid, asked = await _asked(client, fake_llm, repo)
    changed = repo.BEFORE + b"\n\nRATE = 2\n"
    repo.file.write_bytes(changed)
    fake_llm.load([{"text": "檔案變了"}, TITLE])
    await _post(client, f"/runs/{rid}/approvals/{asked['approval_id']}", decision="approve")
    await wait_status(client, rid, "completed")
    assert repo.file.read_bytes() == changed
    [(result, is_error)] = _results(fake_llm, 1)
    assert is_error and result.startswith("錯誤 CONFLICT: ")
    assert [e["code"] for e in _of(await _log(l3_server, client, rid), "tool.error")] == [
        "CONFLICT"]


async def test_an_edit_that_cannot_be_made_is_not_asked_about(client, fake_llm, repo):
    fake_llm.load([repo.edit(new_code="def total(:"), {"text": "寫錯了"}, TITLE])
    _, rid = await run_to_end(client, "改 total")
    [(result, is_error)] = _results(fake_llm, 1)
    assert is_error and result.startswith("錯誤 SYNTAX_ERROR: ")
    assert repo.file.read_bytes() == repo.BEFORE
    assert not _of(await all_events(client, rid), "approval.requested")


# -- stop, edit, resume, restart

async def test_stop_edit_and_resume(client, l3_server, gated_llm):
    sid, rid = await start_run(client, "一")
    await gated_llm.wait_called(1)
    assert (await _post(client, f"/runs/{rid}/stop"))["status"] == "pausing"
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    await wait_status(client, rid, "paused", "user_stop")

    await _post(client, f"/runs/{rid}/resume", edit_prompt="二")
    await gated_llm.wait_called(2)
    await _post(client, f"/runs/{rid}/edit", prompt="三")
    gated_llm.release("答一")
    await gated_llm.wait_called(3)
    gated_llm.release("答二")
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "答二"
    said = _said(gated_llm, 2)
    assert "一" in said and "二" in said and "三" in said
    messages = (await client.get(f"/sessions/{sid}/messages")).json()
    assert [(m["content"], m["message_kind"]) for m in messages] == [
        ("一", "prompt"), ("二", "resume_edit"), ("三", "edit")]
    assert _statuses(await _log(l3_server, client, rid), rid) == [
        "queued", "running", "pausing", "paused", "running", "pausing", "running", "completed"]


async def test_restart_while_awaiting_approval(client, l3_server, fake_llm, repo, restart):
    rid, asked = await _asked(client, fake_llm, repo)
    client = await restart(client)
    await wait_status(client, rid, "paused", "server_restart")
    old = f"/runs/{rid}/approvals/{asked['approval_id']}"
    await _post(client, old, 409, decision="approve")
    assert repo.file.read_bytes() == repo.BEFORE

    await _post(client, f"/runs/{rid}/resume")
    await wait_status(client, rid, "awaiting_approval")
    again = (await wait_event(client, rid, "approval.requested", 2))["data"]
    assert again["approval_id"] != asked["approval_id"] and again["preview"] == asked["preview"]
    await _post(client, old, 409, decision="approve")
    assert repo.file.read_bytes() == repo.BEFORE
    fake_llm.load([{"text": "改好了"}, TITLE])
    await _post(client, f"/runs/{rid}/approvals/{again['approval_id']}", decision="approve")
    await wait_status(client, rid, "completed")
    assert repo.file.read_bytes().count(b"+ 1") == 1
    events = await _log(l3_server, client, rid)
    assert [(e["approval_id"], e["decision"]) for e in _of(events, "approval.resolved")] == [
        (asked["approval_id"], "void"), (again["approval_id"], "approve")]
    assert len(_of(events, "tool.finished")) == 1


async def test_restart_while_running(client, l3_server, gated_llm, restart):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    await gated_llm.wait_called(2)  # the search's result is in the checkpoint
    client = await restart(client)
    await wait_status(client, rid, "paused", "server_restart")
    await _post(client, f"/runs/{rid}/resume")
    await gated_llm.wait_called(3)
    assert gated_llm.requests[2] == gated_llm.requests[1]
    gated_llm.release("好")
    assert (await wait_status(client, rid, "completed"))["result"] == "好"
    events = await _log(l3_server, client, rid)
    assert len(_of(events, "tool.finished")) == 1
    assert _statuses(events, rid) == ["queued", "running", "paused", "running", "completed"]


# -- memory

async def test_what_was_said_is_known_to_the_next_run(client, l3_server, fake_llm, restart):
    fake_llm.load([{"text": "答案甲"}, TITLE])
    sid, rid = await run_to_end(client, "記住甲")
    await l3_server.call("memory_write", scope=f"session:{sid}", content="甲是紅的", kind="fact")

    async def summaries(client):
        return [m["content"] for m in await client.services.store.memory_list(
            f"session:{sid}", metadata_filter={"source": "result", "run_id": rid})]

    assert await summaries(client) == ["答案甲"]
    assert (await client.services.store.run_get(rid))["summary_left"] is False
    client = await restart(client)
    await client.services.runs.wait_idle()
    assert await summaries(client) == ["答案甲"]

    fake_llm.load([{"text": "乙"}])
    body = await _post(client, f"/sessions/{sid}/runs", 201, prompt="問題乙", loop="react")
    await wait_status(client, body["run_id"], "completed")
    system = fake_llm.requests[-1]["system"]
    assert "記住甲" in system and "甲是紅的" in system and "目前無法取得記憶" not in system
    assert "問題乙" not in system
    messages = (await client.get(f"/sessions/{sid}/messages")).json()
    assert [m["content"] for m in messages] == ["記住甲", "問題乙"]  # no result among them


# -- the other loops

async def test_a_subagent(client, l3_server, fake_llm):
    fake_llm.load([
        {"tool_calls": [{"name": "l2__spawn_subagent", "input": {"task": "查 A"}}]},
        SEARCH, {"text": "A=1"}, {"text": "總結：1"}, TITLE])
    created, run_create = [], client.services.store.run_create

    async def noted(run):
        created.append(run["status"])
        return await run_create(run)

    client.services.store.run_create = noted
    sid, rid = await run_to_end(client, "q")
    assert created == ["queued", "aborted"]  # L3 takes a run that is born over
    body = (await client.get(f"/runs/{rid}")).json()
    [child] = body["children"]
    cid = child["run_id"]
    assert (child["parent_run_id"], child["status"], child["result"]) == (rid, "completed", "A=1")
    assert body["run"]["result"] == "總結：1"
    assert await l3_server.state_events_read(cid) == []  # all in the root's log
    events = await _log(l3_server, client, rid)
    assert _statuses(events, cid) == ["running", "completed"]
    assert [e["type"] for e in events if e["data"].get("run_id") == cid] == [
        "subagent.spawned", "subagent.finished"]
    assert [e["run_id"] for e in events if e["type"] == "tool.finished"
            and e["data"]["tool"] == "l3__search"] == [cid]
    assert "_run_id" not in json.dumps(events)
    offered = {tool["name"] for tool in fake_llm.requests[1]["tools"]}
    assert offered == {f"l3__{name}" for name in AGENT_TOOLS - {"code_edit"}}
    [session] = [s for s in (await client.get("/sessions")).json() if s["session_id"] == sid]
    assert session["latest_run"]["run_id"] == rid  # though the child is the newer one


async def test_a_plan_with_a_restart_between_its_steps(client, l3_server, gated_llm, restart):
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["查 A", "查 B"]}})
    gated_llm.release("A=1")
    gated_llm.release_turn({"json": {"done": False}})
    await gated_llm.wait_called(4)  # at the second step
    client = await restart(client)
    await _post(client, f"/runs/{rid}/resume")
    await gated_llm.wait_called(5)
    gated_llm.release("B=2")
    gated_llm.release_turn({"json": {"done": True, "answer": "3"}})
    assert (await wait_status(client, rid, "completed"))["result"] == "3"
    events = await _log(l3_server, client, rid)
    assert [e["plan"] for e in _of(events, "plan.updated")] == [["查 A", "查 B"]]


async def test_a_graph_routed_and_checked(client, l3_server, fake_llm):
    fake_llm.load([
        {"text": "v1"}, {"json": {"scores": {"c1": 5}, "total": 5, "critique": "不夠"}},
        {"text": "v2"}, {"json": {"scores": {"c1": 8.5}, "total": 8.5, "critique": "好"}}, TITLE])
    _, rid = await run_to_end(client, "寫一段", loop="graph:evaluator_optimizer",
                              graph_args={"rubric": ["正確"]})
    events = await _log(l3_server, client, rid)
    assert [e["total"] for e in _of(events, "evaluation")] == [5, 8.5]
    assert _of(events, "evaluation")[1]["scores"] == {"正確": 8.5}
    assert (await client.get(f"/runs/{rid}")).json()["run"]["result"] == "v2"


# -- sizes, and a server that goes away

async def _asked_times(llm, n) -> None:
    """Until the model has been asked n times, in the time a large history needs."""
    async def asked():
        return len(llm.requests)

    await wait_until(asked, lambda count: count >= n, 30)


async def test_a_run_whose_checkpoint_is_over_10_mib(client, l3_server, gated_llm, restart):
    """Through LangGraph: saved at each step, and gone on from after a restart."""
    prompt = "0123456789abcdef" * (11 * 2**15)  # 5.5 MiB, which a thread's state holds twice
    _, rid = await start_run(client, prompt)
    await _asked_times(gated_llm, 1)
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    await _asked_times(gated_llm, 2)
    found = await client.services.store.checkpoint_get(f"{rid}:0")
    assert len(found["checkpoint"]) > 10 * 2**20
    client = await restart(client)
    await wait_status(client, rid, "paused", "server_restart", timeout=30)
    await _post(client, f"/runs/{rid}/resume")
    await _asked_times(gated_llm, 3)
    assert gated_llm.requests[2]["messages"] == gated_llm.requests[1]["messages"]
    assert gated_llm.requests[2]["messages"][0]["content"] == prompt
    gated_llm.release("好")
    await wait_status(client, rid, "completed", timeout=30)
    await _log(l3_server, client, rid)


async def test_a_run_too_large_for_l3_fails_and_leaves_the_session_free(
        client, l3_server, fake_llm):
    sid = (await client.post("/sessions")).json()["session_id"]
    fake_llm.load([SEARCH, {"text": "好"}, TITLE])
    body = await _post(client, f"/sessions/{sid}/runs", 201, prompt="x" * (10 * 2**20),
                       loop="react")
    run = await wait_status(client, body["run_id"], "failed", timeout=30)
    assert run["detail"] == "state too large"
    assert _statuses(await _log(l3_server, client, body["run_id"]), body["run_id"]) == [
        "queued", "running", "failed"]
    body = await _post(client, f"/sessions/{sid}/runs", 201, prompt="q", loop="react")
    assert (await wait_status(client, body["run_id"], "completed"))["result"] == "好"


@pytest.mark.parametrize("dies", ["l3", "l4"])
async def test_an_outage_during_a_run(client, l3_server, own_stack, gated_llm, dies):
    """Killed while the model is at work: the run pauses, is stored so once the server is
    back, and goes on from there."""
    committer = client.services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.1,), 0.2
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    own_stack[dies].kill()
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    run = await wait_status(client, rid, "paused", "state_unavailable", timeout=30)
    assert run["run_id"] == rid
    assert (await client.get("/health")).json()["state"] is False
    await _post(client, f"/sessions/{sid}/runs", 503, prompt="x")
    await _post(client, f"/runs/{rid}/resume", 503)

    own_stack[dies].start()

    async def away():
        return committer.unavailable

    await wait_until(away, lambda down: not down, 30)
    stored = await l3_server.call("state_run_get", run_id=rid)
    assert (stored["status"], stored["pause_reason"]) == ("paused", "state_unavailable")
    await _post(client, f"/runs/{rid}/resume")
    await gated_llm.wait_called(2)
    [(result, is_error)] = _results(gated_llm, 1)
    assert not is_error and "hits" in result  # l3's tools are back too
    gated_llm.release("好")
    await wait_status(client, rid, "completed")
    events = await _log(l3_server, client, rid)
    assert _statuses(events, rid) == ["queued", "running", "paused", "running", "completed"]
    assert len(_of(events, "tool.finished")) == 1
    assert OUTCOME_UNKNOWN not in _said(gated_llm)
    assert_valid_requests(gated_llm)
