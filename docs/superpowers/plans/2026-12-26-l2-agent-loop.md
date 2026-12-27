# L2 Agent Loop 實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 做出 L2：一個程序。L2 Web Server（FastAPI，127.0.0.1:8700）提供規格 §3.1 的 REST 與 SSE；Agent Loop（LangGraph）負責 Run Manager、Router、ReAct、Plan-and-Execute、內建 Graph、子 agent、核准、上限與 Context Manager；MCP Client 包含 Tool Gateway 與經 `/state-mcp` 存狀態的 StateStore。

**Architecture:** 三段分開：`web/`（REST、SSE）只呼叫 `RunManager` 與 `SessionService`；`loop/` 是 LangGraph 圖，透過 `LoopDeps` 取得 LLM、工具與事件出口；`mcp/` 包含 Tool Gateway 與 `StateStore`。每個 LangGraph node 執行完就是一個 step，step 結束時把狀態更新、事件、checkpoint 與 pending writes 合成一次 `state_commit`。核准用 LangGraph 的 `interrupt()`，所以停止、伺服器重啟之後都能從 checkpoint 接著做。

**Tech Stack:** Python 3.11+、FastAPI + uvicorn、sse-starlette、pydantic 2、PyYAML、LangGraph 1.3 與 langgraph-checkpoint、官方 `anthropic` Python SDK、fastmcp 4.2（MCP client）、pytest + pytest-asyncio、httpx 與 httpx-sse（測試）。

**Spec:** `2026-12-21-system-spec.md`（v3.1 精簡版）的 §1（L2 列與連線規則）、§2.1–2.3 中 L2 的步驟、§3.1 全節、§3.2 中 L2 會用到的工具。精簡版沒寫的細節以本計畫的「補充決定」為準。L3 工具的確切參數與錯誤格式以 `docs/superpowers/plans/2026-12-26-l3-agent-knowledge.md` 為準。

**前置條件：** Task 1–12 只需要 `InMemoryStateStore`、測試用的假 MCP server 與 `FakeLLM`，不需要 L3。Task 13 的整合測試需要 L3 與 L4 計畫都已完成。

## Global Constraints

- 只聽 `127.0.0.1:8700`；L2 只連 L3（`/mcp`、`/state-mcp`）、外部 MCP server 與 LLM，不連 L4，也不開任何資料庫或檔案儲存。
- REST 路徑、方法、狀態碼完全照規格 §3.1 的表：`POST /sessions/{id}/runs` 在已有作用中的 run 時回 409、L3 不可用時回 503、`graph_args` 不合法時回 422；核准端點在已作廢或已處理時回 409、找不到時回 404；`abort` 只能用在 `paused`。
- SSE 事件的形狀是 `{seq, run_id, type, ts, data}`，`seq` 就是 SSE 的 `id`，每個 run 內遞增；事件類型只能用規格 §3.1 表中的 17 種。
- run 狀態只能是 `queued`、`running`、`awaiting_approval`、`pausing`、`paused`、`completed`、`failed`、`aborted`；`pause_reason` 只能是 `user_stop`、`limit_steps`、`limit_tokens`、`limit_time`、`server_restart`、`edit_pending`、`llm_error`、`state_unavailable`。
- agent 看不到 `memory_write`、`memory_list` 與 `state_*`；`code_edit` 在 `dry_run=false` 時要先經使用者核准。
- 使用者指示以 `memory_write(scope="session:{id}", kind="event", metadata={source: "user", run_id, message_kind, ts})` 寫入，並以 `memory_list(..., metadata_filter={"source": "user"})` 讀回。
- 每次 `state_commit` 都有 `commit_id`，重試時沿用同一個。
- checkpoint 與 writes 的內容以 base64 傳給 L3。
- 呼叫 Claude 一律用官方 `anthropic` SDK，不用 OpenAI 相容層或 langchain-anthropic。

## 補充決定（精簡版未規定，本計畫補上）

| # | 決定 |
|---|---|
| D1 | 套件 `agentloop`，放在 `l2/`；進入點 `python -m agentloop --config l2.yaml`。 |
| D2 | `l2.yaml`：`listen {host: 127.0.0.1, port: 8700}`；`llm {provider: anthropic, model: claude-opus-5-6, effort: medium, max_tokens: 64000, fallbacks: default, compaction: true}`；`limits {steps: 50, tokens: 500000, time_seconds: 1800}`；`max_concurrent_runs: 4`；`subagents {max_steps: 20}`；`mcp_servers {l3: {transport: streamable_http, url: http://127.0.0.1:8600/mcp, trusted: true, hidden_tools: [memory_write, memory_list, "state_*"], approval_required_tools: [code_edit]}}`；`state_store {type: l3_mcp, url: http://127.0.0.1:8600/state-mcp}`（另可設 `type: memory`，供開發用）。 |
| D3 | LLM 呼叫（依 claude-api 技能）：`AsyncAnthropic().beta.messages.stream(model, max_tokens, system, messages, tools, thinking={"type": "adaptive", "display": "summarized"}, output_config={"effort": effort}, betas=["server-side-fallback-2026-07-01", "compact-2026-01-12"], fallbacks="default", context_management={"edits": [{"type": "compact_20260112"}]})`，最後用 `get_final_message()` 取得完整回應。每個工具都設 `eager_input_streaming: true`；執行工具前先以 schema 驗證參數，而且只在 `stop_reason == "tool_use"` 時執行。歷史訊息**只附加不改寫**：每次都把 `response.content` 原樣附加，thinking 與 compaction block 都保留。注意 `claude-opus-5-6` 需要 30 天資料保留；在零資料保留的組織要把 `model` 改成 `claude-opus-5-5`。本機 LLM（Ollama）的 provider 留給後續計畫，本計畫只定義 `LLMClient` 介面。 |
| D4 | 停止原因的處理：`refusal` → run 暫停，`pause_reason=llm_error`，`run.status.data.detail = "refusal"`；`schema_enforcement_failed` → 丟掉這次回應、不執行其中任何工具呼叫，最多重送 2 次；SDK 例外（重試用盡後）→ `llm_error`。 |
| D5 | Router 用 structured output：`output_config={"effort": "low", "format": {"type": "json_schema", "schema": {loop: enum, reason: str}}}`，不用強制 `tool_choice`（這個模型會回 400）。Router 只在 `react` 與 `plan_execute` 之間選；Graph 必須由使用者指定。解析失敗時用 `react`，理由寫「Router 失敗，預設 ReAct」。 |
| D6 | 「作用中的 run」是指狀態不是 `completed`、`failed`、`aborted` 的 run（也就是 `paused` 也算作用中，必須先繼續或放棄）。 |
| D7 | step：LangGraph 每完成一個 node（`astream(stream_mode=["updates", "custom"])` 的每個 `updates` 片段）就是一個 step。step 結束時，把累積的事件、checkpoint、pending writes 與 run 欄位合成**一次** `state_commit`。`commit_id` 用 uuid4；失敗時以同一個 id 重試 3 次（0.5、1、2 秒）；還是失敗就把 run 標成 `paused`／`state_unavailable`（先只放在記憶體），L2 進入 state 不可用模式（新 run 回 503），每 5 秒探測一次，恢復後補送這次 commit。 |
| D8 | 暫時性事件：`llm.token`、`llm.thinking` 中 `final=false` 的片段只即時推給 SSE，沒有 `seq`、沒有 SSE `id`、不寫入 L3；step 結束時，每個 step 各寫一筆 `final=true` 的完整文字。其他事件全部寫入。 |
| D9 | 子 agent 的事件寫在**根 run** 的事件流裡（`seq` 屬於根 run），事件的 `run_id` 是子 run 的 id；子 run 自己的狀態欄位與 checkpoint 另外 commit 到子 run。因此 `GET /runs/{root}/events` 一條流就包含所有子 run 的事件，`Last-Event-ID` 也只需要一個數字。`GET /runs/{child}/events` 會從根 run 的事件中篩出該子 run 的事件。 |
| D10 | 核准：LangGraph 圖中工具執行前有一個沒有副作用的 `approve` node，對每個需要核准的工具呼叫執行 `interrupt({"approval_id", "tool", "server", "args"})`；`tools` node 才真正執行工具。需要核准的情形：該工具列在 `approval_required_tools`，或所屬 server 不是 `trusted`。例外：參數中 `dry_run is True` 時不需核准。拒絕時，工具結果為 `使用者拒絕：{reason}`，並設 `is_error=true`。run 被停止、放棄、修改 prompt，或伺服器重啟時，所有待核准一律作廢，發 `approval.resolved`（`decision=void`、`by=system`）。繼續執行時重新跑 `approve` node，產生新的 approval_id。子 agent 看不到需要核准的工具。 |
| D11 | 上限：steps = 已完成的 step 數；tokens = 每次 LLM 回應的 `input_tokens + output_tokens` 加總；time = 只計 `running` 狀態的秒數。每個 LLM node 開始前檢查，超過就發 `limit.reached` 並暫停（`limit_steps`、`limit_tokens` 或 `limit_time`）。`resume` 可以帶新的 limits。每個 step 結束時發一次 `usage.updated`。 |
| D12 | Context Manager 用伺服端 compaction（D3）：回應中出現 compaction block 時，發 `context.compacted {before: 上一次的 input_tokens, after: 這一次的 input_tokens}`。L2 自己不改寫歷史，因為改寫會讓 thinking block 驗證失敗。 |
| D13 | 切換 loop：`resume(loop=...)` 或 Router 改選時，同一個 run 換一個新的 `thread_id`（`f"{run_id}:{n}"`），把前一個 thread 的最後回答與使用者指示整理成新 thread 的第一則 user 訊息；`loop_history` 記在 run 的 data 裡。 |
| D14 | Session 標題：`POST /sessions` 先用「新對話」，`title_source="auto"`；第一個 run 建立後，在背景以 `effort=low` 產生一個 20 字以內的標題。`PATCH` 會把 `title_source` 設為 `"user"`，之後就不再自動改。每次標題或狀態摘要改變都在 `/events` 上發 `session.updated`。 |
| D15 | 記憶：建立 run、`resume(edit_prompt)`、`/edit` 時，把使用者文字以 `message_kind` 為 `prompt`、`edit` 或 `resume_edit` 寫入；寫入失敗時發 `memory.error {user_message_lost: true}`，但 run 照常進行。run 開始時呼叫 L3 的 `memory_context(session_id)`，結果放進 system prompt。run 結束時把結果摘要以 `metadata.source="result"` 寫入。 |
| D16 | 重啟復原：啟動後只要 state 可用，就把狀態為 `queued`、`running`、`awaiting_approval`、`pausing` 的 run 逐一 commit 成 `paused`／`server_restart`。`resume` 時以 `astream(None, config)` 從該 thread 最新的 checkpoint 接續。 |
| D17 | 工具名稱對 LLM 顯示為 `{server}__{tool}`，L2 內建 `spawn_subagent(task: str, loop: "react" \| "plan_execute" = "react")`。工具結果轉成 JSON 字串後截在 20000 字元；L3 的錯誤（`isError` 加 JSON 文字）轉成 `錯誤 {code}: {message}（{hint}）`，並設 `is_error=true`，同時發 `tool.error`。 |
| D18 | 內建 Graph：`graph:reflexion`，args 為 `{success_criteria: str, max_rounds: int = 3}`；`graph:evaluator_optimizer`，args 為 `{rubric: list[str], threshold: float = 8.0, max_rounds: int = 3}`。每一輪的生成都是一個 ReAct 子圖，檢查或評分則是一次 structured-output 的 LLM 呼叫；每一輪都發 `evaluation`。Deep Research 留給後續計畫。 |
| D19 | SSE 實作用 sse-starlette。每個事件送出 `id: {seq}`（暫時性事件沒有 id）與 `data: <JSON>`。每個 run 在記憶體中保留最近 1000 筆事件；重連時要的 seq 比快取中最早的還舊，就呼叫 `state_events_read` 分頁補齊。 |

## Review Focus

1. **SSE 在 run 執行中斷線重連**：帶 `Last-Event-ID` 重連後，事件不重複、也不漏，暫時性的 token 片段不會被重送。由 Task 3 的 `test_reconnect_no_dup_no_gap` 鎖住。
2. **按下核准時 run 已被停止**：已作廢的核准再送 approve 必須回 409，工具不能被執行。由 Task 8 的 `test_approve_after_stop_is_409` 鎖住。
3. **連按兩次送出**：同一個 session 同時送兩個 `POST /runs`，只有一個 201，另一個 409。由 Task 6 的 `test_concurrent_create_one_wins` 鎖住。
4. **工具回傳巨大結果**：200 萬字元的工具結果送給 LLM 前要截斷，不能讓請求爆掉。由 Task 8 的 `test_huge_tool_result_truncated` 鎖住。
5. **等待核准時伺服器重啟**：重啟後 run 為 `paused`／`server_restart`，繼續之後重新請求核准，工具只執行一次。由 Task 8 的 `test_restart_while_awaiting_approval` 鎖住。

---

## 檔案結構

```
l2/
├─ pyproject.toml   l2.yaml
├─ src/agentloop/
│  ├─ __main__.py              # 進入點、組裝
│  ├─ config.py                # L2Config、load_config()
│  ├─ models.py                # RunStatus、PauseReason、EVENT_TYPES、Event、請求與回應的 pydantic 模型
│  ├─ events.py                # EventHub（每個 run 的快取、即時訂閱、全域 session 流）
│  ├─ mcp/
│  │  ├─ state_store.py        # StateStore protocol、InMemoryStateStore、L3StateStore
│  │  └─ tool_gateway.py       # ToolGateway、ToolInfo、ToolResult
│  ├─ llm/
│  │  ├─ client.py             # LLMClient protocol、LLMResponse、AnthropicLLM
│  │  └─ fake.py               # FakeLLM（測試用）
│  ├─ loop/
│  │  ├─ state.py              # AgentState、append_only reducer
│  │  ├─ checkpointer.py       # CommitCheckpointer（BaseCheckpointSaver）
│  │  ├─ deps.py               # LoopDeps、emit()
│  │  ├─ react.py  plan_execute.py  router.py  subagent.py
│  │  ├─ graphs/{registry,reflexion,evaluator_optimizer}.py
│  │  └─ registry.py           # LoopRegistry（/loops）
│  ├─ runs/
│  │  ├─ manager.py            # RunManager：狀態機、執行、停止、繼續、放棄、修改、核准、復原
│  │  ├─ limits.py             # Usage、Limits、check()
│  │  └─ committer.py          # StepCommitter（commit_id、重試、state 不可用模式）
│  ├─ sessions.py              # SessionService（標題、使用者指示）
│  └─ web/{app,sse}.py
└─ tests/
   ├─ conftest.py              # cfg、store（InMemoryStateStore）、fake_llm、fake_mcp（fastmcp 假 server）、client（ASGI）
   └─ test_*.py
```

---

### Task 1: 骨架、設定、模型、健康檢查

**Files:**
- Create: `l2/pyproject.toml`、`l2/l2.yaml`、`src/agentloop/config.py`、`models.py`、`web/app.py`
- Test: `tests/test_config.py`、`tests/test_health.py`

**Interfaces:**
- Produces:
  - `L2Config`（D2 的欄位與預設值）；`load_config(path) -> L2Config`；`listen.host` 不是 loopback 時拋 `ValueError`。
  - `RunStatus`、`PauseReason`（`Literal`，值照 Global Constraints）；`ACTIVE_STATUSES = {"queued", "running", "awaiting_approval", "pausing", "paused"}`；`EVENT_TYPES`（規格 §3.1 的 17 種）；`Event = {seq: int | None, run_id, type, ts, data}`；`TRANSIENT = lambda ev: ev["type"] in ("llm.token", "llm.thinking") and not ev["data"].get("final")`。
  - 請求模型：`CreateRun {prompt: str (min 1), loop: str | None, limits: LimitsIn | None, graph_args: dict | None}`；`ResumeIn {edit_prompt?, loop?, limits?}`；`EditIn {prompt}`；`ApprovalIn {decision: "approve" | "reject", reason?}`；`PatchSession {title (1..100)}`；`LimitsIn {steps?: int > 0, tokens?: int > 0, time_seconds?: int > 0}`。
  - `create_app(services: Services) -> FastAPI`；`Services` 是一個 dataclass，欄位為 `config, store, tools, runs, sessions, events, loops`，後續 task 陸續填入。本 task 只做 `GET /health`，回傳 `{status: "ok" | "degraded", mcp: {name: bool}, state: bool}`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_config_defaults(tmp_path):
    p = tmp_path / "l2.yaml"; p.write_text("{}"); c = load_config(p)
    assert (c.listen.port, c.llm.model, c.limits.steps, c.max_concurrent_runs) == (8700, "claude-opus-5-6", 50, 4)
    assert c.mcp_servers["l3"].approval_required_tools == ["code_edit"]

def test_config_rejects_non_loopback(tmp_path):
    p = tmp_path / "l2.yaml"; p.write_text("listen: {host: 0.0.0.0}")
    with pytest.raises(ValueError): load_config(p)

async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200 and set(r.json()) == {"status", "mcp", "state"}
```

- [ ] **Step 2: 執行，確認失敗** — Run: `cd l2 && pip install -e .[test] && pytest tests/test_config.py tests/test_health.py -v`，Expected: FAIL
- [ ] **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git add l2 && git commit -m "L2: skeleton, config, models, health"`

---

### Task 2: StateStore（記憶體版與 L3 版）

**Files:**
- Create: `src/agentloop/mcp/state_store.py`
- Test: `tests/test_state_store.py`（同一組合約測試跑兩種實作；L3 版用一個假的 fastmcp `/state-mcp` server，內部轉給 `InMemoryStateStore`）

**Interfaces:**
- Produces: `StateStore` protocol，所有方法都是 async，一對一對應 L3 的 state 工具：`session_create(meta) -> str`、`session_get(id) -> dict | None`、`session_list() -> list[dict]`、`session_update(id, meta)`、`run_create(run) -> str`、`run_get(id) -> dict | None`、`run_list(session_id=None, status=None) -> list[dict]`、`commit(commit_id, run_id, *, run_fields=None, events=[], checkpoint=None, writes=[]) -> list[int]`、`events_read(run_id, after_seq, limit=500) -> list[dict]`、`checkpoint_get(thread_id, ns="", checkpoint_id=None) -> dict | None`、`checkpoint_list(thread_id, ns=None, before=None, limit=None) -> list[dict]`、`thread_delete(thread_id) -> int`、`memory_write(scope, content, kind="event", metadata=None) -> dict`、`memory_list(scope, kind=None, metadata_filter=None, after_id=None, limit=100) -> list[dict]`、`available() -> bool`。checkpoint 中的 `checkpoint` 與 writes 中的 `value` 一律是 **bytes**，base64 只在 L3 版內部轉換。
  - 例外：`StateNotFound`、`StateUnavailable`（連不上、`SOURCE_UNAVAILABLE`、`TIMEOUT`）、`StateError(code, message)`。
  - `InMemoryStateStore`：語意與 L4 計畫 Task 7 相同（`commit` 冪等、seq 連續、`session_list` 附 `latest_run` 與 `pending_approvals`）。
  - `L3StateStore(url)`：用 `fastmcp.Client`；每次呼叫都解析 structured content；`isError` 的 JSON 依 code 轉成上面的例外。

- [ ] **Step 1: 寫失敗的測試**（`@pytest.fixture(params=["memory", "l3"])` 的 `store`）

```python
async def test_commit_idempotent_and_seq(store):
    sid = await store.session_create({"title": "t"}); rid = await store.run_create({"session_id": sid, "status": "running"})
    ev = [{"type": "progress", "ts": "t", "data": {}}]
    assert await store.commit("c1", rid, events=ev) == [1] and await store.commit("c1", rid, events=ev) == [1]
    assert await store.commit("c2", rid, events=ev * 2) == [2, 3]

async def test_checkpoint_bytes_roundtrip(store):
    sid = await store.session_create({}); rid = await store.run_create({"session_id": sid, "status": "running"})
    await store.commit("c", rid, checkpoint={"thread_id": "t", "checkpoint_ns": "", "checkpoint_id": "1", "parent_checkpoint_id": None,
                                             "type": "msgpack", "checkpoint": b"\x00\xff", "metadata": {}})
    assert (await store.checkpoint_get("t"))["checkpoint"] == b"\x00\xff"

async def test_not_found(store):
    assert await store.run_get("nope") is None
    with pytest.raises(StateNotFound): await store.commit("c", "nope")

async def test_unavailable_when_server_down(l3_store_down):
    with pytest.raises(StateUnavailable): await l3_store_down.session_list()
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: StateStore protocol with in-memory and L3 MCP implementations"`

---

### Task 3: EventHub 與 SSE 端點

**Files:**
- Create: `src/agentloop/events.py`、`web/sse.py`
- Modify: `web/app.py`（掛上 `GET /runs/{id}/events`、`GET /events`）
- Test: `tests/test_sse.py`

**Interfaces:**
- Consumes: Task 2 的 `StateStore.events_read`、`run_get`、`session_list`。
- Produces:
  - `EventHub(store, cache_size=1000)`：`publish(root_run_id, ev: Event)`（把事件放進快取，並推給訂閱者；`ev["seq"]` 為 None 表示暫時性事件）；`async subscribe(run_id, after_seq: int) -> AsyncIterator[Event]`（先補送 `after_seq` 之後已寫入的事件，從快取取，不夠時呼叫 `events_read` 分頁；接著接即時事件；`run_id` 是子 run 時，對根 run 訂閱並篩選，見 D9）；`publish_session(summary: dict)`、`async subscribe_sessions() -> AsyncIterator[dict]`。
  - SSE 端點：`GET /runs/{id}/events` 從 header `Last-Event-ID` 讀起點（沒有時為 0），run 不存在時回 404；`GET /events` 先對每個 session 送一筆 `session.updated` 快照，再送即時事件。每 15 秒送一次 ping 註解。

- [ ] **Step 1: 寫失敗的測試**（用 `httpx_sse.aconnect_sse` 搭配 ASGI client；`hub_with_run` fixture 建立一個 run，並以 `store.commit` 加上 `hub.publish` 寫入事件）

```python
async def test_replay_then_live(sse_client, hub_with_run):
    rid = hub_with_run.run_id; await hub_with_run.emit(3)          # seq 1..3 已寫入
    got = await collect(sse_client, f"/runs/{rid}/events", n=4, during=lambda: hub_with_run.emit(1))
    assert [e.id for e in got] == ["1", "2", "3", "4"] and json.loads(got[0].data)["run_id"] == rid

async def test_reconnect_no_dup_no_gap(sse_client, hub_with_run):                  # Review Focus 1
    rid = hub_with_run.run_id; await hub_with_run.emit(5); await hub_with_run.emit_transient("tok")
    got = await collect(sse_client, f"/runs/{rid}/events", headers={"Last-Event-ID": "3"}, n=2)
    assert [e.id for e in got] == ["4", "5"]                                         # 暫時性片段不重送

async def test_transient_has_no_id(sse_client, hub_with_run):
    got = await collect(sse_client, f"/runs/{hub_with_run.run_id}/events", n=1, during=lambda: hub_with_run.emit_transient("hi"))
    assert got[0].id in ("", None) and json.loads(got[0].data)["data"]["final"] is False

async def test_replay_beyond_cache_reads_store(sse_client, hub_small_cache):         # cache_size=2
    await hub_small_cache.emit(5)
    got = await collect(sse_client, f"/runs/{hub_small_cache.run_id}/events", n=5)
    assert [e.id for e in got] == ["1", "2", "3", "4", "5"]

async def test_global_events_snapshot(sse_client, two_sessions):
    got = await collect(sse_client, "/events", n=2)
    assert {json.loads(e.data)["data"]["session_id"] for e in got} == set(two_sessions)

async def test_unknown_run_404(client):
    assert (await client.get("/runs/nope/events")).status_code == 404
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: event hub and SSE endpoints with Last-Event-ID replay"`

---

### Task 4: LLM 用戶端與 FakeLLM

**Files:**
- Create: `src/agentloop/llm/client.py`、`llm/fake.py`
- Test: `tests/test_llm.py`

**Interfaces:**
- Produces:
  - `LLMResponse = {content: list[dict], stop_reason: str, usage: {input_tokens, output_tokens}, compacted: bool, model: str}`。`content` 是 Anthropic 的 content block dict（`text`、`thinking`、`tool_use`、`compaction`……），由 SDK 回應的 `model_dump()` 取得，原樣保留。
  - `LLMClient` protocol：`async complete(*, system: str, messages: list[dict], tools: list[dict], on_delta: Callable[[str, str], Awaitable[None]] | None = None, effort: str | None = None, output_schema: dict | None = None) -> LLMResponse`。`on_delta(kind, text)` 的 kind 為 `"text"` 或 `"thinking"`。有 `output_schema` 時改用 `output_config.format`（D5），而且不帶 tools。
  - `AnthropicLLM(cfg.llm)`：依 D3 組出請求；`schema_enforcement_failed` 時重送，最多 2 次（D4）；`refusal` 時拋 `LLMRefusal`；SDK 例外包成 `LLMError`。tools 的形狀為 `{name, description, input_schema, eager_input_streaming: True}`。
  - `FakeLLM(script: list[FakeTurn])`：`FakeTurn = {text?: str, thinking?: str, tool_calls?: [{name, input}], json?: dict, stop_reason?: str, usage?: {...}}`；依序回放，有 text 時分兩段呼叫 `on_delta`；`.requests` 記錄每次呼叫的參數；script 用完時拋 `AssertionError`。
  - `validate_tool_input(schema: dict, value: dict) -> str | None`：用 `jsonschema` 驗證，錯誤時回傳錯誤訊息。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_fake_llm_streams_and_records():
    deltas = []
    llm = FakeLLM([{"text": "你好世界"}])
    r = await llm.complete(system="s", messages=[{"role": "user", "content": "hi"}], tools=[], on_delta=lambda k, t: _append(deltas, (k, t)))
    assert "".join(t for k, t in deltas if k == "text") == "你好世界" and r["stop_reason"] == "end_turn"

def test_anthropic_request_shape(monkeypatch):
    captured = capture_stream_kwargs(monkeypatch)            # 把 AsyncAnthropic().beta.messages.stream 換成記錄參數的假物件
    run(AnthropicLLM(L2Config().llm).complete(system="s", messages=[], tools=[{"name": "l3__search", "description": "", "input_schema": {"type": "object"}}]))
    k = captured()
    assert k["model"] == "claude-opus-5-6" and k["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert k["output_config"]["effort"] == "medium" and "compact-2026-01-12" in k["betas"] and k["fallbacks"] == "default"
    assert k["tools"][0]["eager_input_streaming"] is True and "tool_choice" not in k

def test_validate_tool_input():
    assert validate_tool_input({"type": "object", "required": ["q"], "properties": {"q": {"type": "string"}}}, {}) is not None
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: LLM client (Anthropic SDK) and FakeLLM"`

---

### Task 5: Tool Gateway

**Files:**
- Create: `src/agentloop/mcp/tool_gateway.py`
- Test: `tests/test_tool_gateway.py`（`fake_mcp` fixture：一個 fastmcp server，工具有 `search`、`code_edit(uri, op, dry_run=False)`、`memory_write`、`state_commit`、`boom`（回傳 L3 格式的錯誤）、`huge`（回傳 200 萬字元））

**Interfaces:**
- Produces:
  - `ToolInfo = {name: "{server}__{tool}", server, tool, description, input_schema, approval: Literal["always", "unless_dry_run", "never"]}`。
  - `ToolGateway(cfg.mcp_servers)`：`async connect()`（對每個 server 列出工具，套用 `hidden_tools`（`*` 結尾當前綴比對）；某個 server 連不上時，把它標成未連線，不拋錯）；`tools(*, for_subagent=False) -> list[ToolInfo]`（子 agent 版本排除 `approval != "never"` 的工具）；`needs_approval(name, args) -> bool`（D10）；`async call(name, args) -> ToolResult`；`status() -> dict[str, bool]`；`async call_raw(server, tool, args) -> dict`（給 L2 自己呼叫 L3 的 `memory_context` 用）。
  - `ToolResult = {text: str, is_error: bool, error: {code, message, hint} | None}`；`text` 截在 20000 字元，超過時結尾加 `…（已截斷，共 N 字元）`（D17）。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_hidden_tools_not_listed(gateway):
    names = {t["name"] for t in gateway.tools()}
    assert "l3__search" in names and "l3__memory_write" not in names and "l3__state_commit" not in names

async def test_approval_rules(gateway):
    assert gateway.needs_approval("l3__code_edit", {"dry_run": False})
    assert not gateway.needs_approval("l3__code_edit", {"dry_run": True})
    assert not gateway.needs_approval("l3__search", {})
    assert gateway.needs_approval("ext__anything", {})                # 不受信任的 server

async def test_error_result_format(gateway):
    r = await gateway.call("l3__boom", {})
    assert r["is_error"] and r["text"].startswith("錯誤 NOT_FOUND:")

async def test_huge_result_truncated_in_gateway(gateway):
    r = await gateway.call("l3__huge", {})
    assert len(r["text"]) <= 20100 and "已截斷" in r["text"]

async def test_down_server_marked(cfg_with_dead_server):
    g = ToolGateway(cfg_with_dead_server.mcp_servers); await g.connect()
    assert g.status() == {"l3": True, "dead": False}
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: tool gateway with hidden tools and approval rules"`

---

### Task 6: ReAct 圖、Checkpointer、Run Manager 主流程

**Files:**
- Create: `loop/state.py`、`loop/deps.py`、`loop/checkpointer.py`、`loop/react.py`、`loop/registry.py`、`runs/limits.py`、`runs/committer.py`、`runs/manager.py`、`sessions.py`
- Modify: `web/app.py`（掛上 sessions 與 runs 的 REST 端點）
- Test: `tests/test_runs_basic.py`、`tests/test_sessions.py`

**Interfaces:**
- Consumes: Tasks 2–5。
- Produces:
  - `AgentState`（TypedDict）：`messages: Annotated[list[dict], append_only]`、`plan: list[str] | None`、`final: str | None`、`decisions: dict[str, dict]`、`round: int`。`append_only(old, new)` 只能附加，`new` 必須是 list。
  - `LoopDeps`：`llm: LLMClient`、`tools: ToolGateway`、`emit: Callable[[str, dict], Awaitable[None]]`（事件出口，由 RunManager 提供）、`system: str`、`limits_check: Callable[[], Awaitable[str | None]]`（回傳 pause_reason 或 None）、`spawn: Callable | None`（Task 10 填入）、`for_subagent: bool`。
  - `CommitCheckpointer(BaseCheckpointSaver)`：`aput`、`aput_writes` 不寫出去，只把內容放進該 thread 的 `PendingCommit` 緩衝區（以 `self.serde.dumps_typed` 序列化成 `(type, bytes)`）；`aget_tuple`、`alist` 先看緩衝區，再查 `StateStore.checkpoint_get` 與 `checkpoint_list`；`take(thread_id) -> {checkpoint: dict | None, writes: list[dict]}` 取出並清空緩衝區。
  - `build_react(deps) -> StateGraph`：node 依序為 `agent`（呼叫 LLM，把 `response.content` 以 assistant 訊息附加；沒有 tool_use 時設定 `final` 並結束）→ `approve`（D10）→ `tools`（依序執行所有 tool_use，結果合成**一則** user 訊息，裡面是所有 `tool_result` block；被拒絕的呼叫不執行）→ 回到 `agent`。每個 node 結束時發 `progress {mode: "activity", current: step 數, label: "思考中" 或 "執行 {工具名稱}"}`。`agent` node 開始前呼叫 `limits_check()`，回傳值不是 None 時以 `interrupt({"limit": reason})` 停下。
  - `LoopRegistry`：`register(name, kind, builder, args_model=None, description="")`；`get(name)`；`describe() -> list[{name, kind, description, args_schema?, args_defaults?}]`；本 task 註冊 `react`。
  - `StepCommitter(store, on_unavailable, on_recovered)`：`async commit(run_id, *, run_fields, events, cp: dict) -> list[int]`（D7）。
  - `RunManager(services)`：
    - `async create(session_id, body: CreateRun) -> dict`：session 不存在 → 404；state 不可用 → 503；已有作用中的 run（D6）→ 409；loop 不存在或 `graph_args` 驗證失敗 → 422。同一個 session 用 `asyncio.Lock` 保護「檢查加建立」。建立後寫入使用者指示（D15），狀態設 `queued`，回傳 `{run_id, status}`。
    - 執行器：全域 `asyncio.Semaphore(max_concurrent_runs)`；每個 run 一個 task。`queued` 改成 `running`，發 `run.status`，接著 `graph.astream(input, {"configurable": {"thread_id": tid}}, stream_mode=["updates", "custom"])`。custom 串流用來推即時事件。每個 `updates` 片段是一個 step（D7）：更新 usage、發 `usage.updated`、取出 checkpointer 的緩衝區、呼叫 `StepCommitter.commit`，並把寫入的事件 publish 出去。圖結束時發 `run.result {text}` 與 `run.status completed`，以及 `session.updated`。發生例外時 `failed`。
    - `get(run_id) -> dict`：`{run: ..., children: [...]}`（不存在時 404）。
  - `SessionService(store, llm, hub)`：`create() -> dict`、`list() -> list[dict]`、`get(id) -> {session, runs}`、`patch(id, title)`、`messages(id) -> list[{content, run_id, message_kind, ts}]`、`async auto_title(session_id, prompt)`（D14）。
  - `Services.shutdown()`：取消所有 run 的 task，不再 commit（模擬程序結束）。
  - 測試輔助函式（`tests/conftest.py`，後續 task 共用）：`start_run(client, prompt, loop="react", limits=None, graph_args=None) -> (sid, rid)`、`run_to_end(client, prompt, **kw) -> (sid, rid)`、`status(client, rid) -> str`、`wait_status(client, rid, status, reason=None, timeout=5)`、`wait_event(client, rid, type, nth=1)`、`wait_run_events(client, rid, until: str) -> list[Event]`、`all_events(client, rid)`、`wait_until(get, pred, timeout)`；LLM 替身有 `fake_llm`（`.load(script)`、`.requests`）、`gated_llm`（`.wait_called(n)`、`.release(text=... | tool_call=(name, args))`）、`slow_llm`（每次呼叫睡 0.5 秒）；`full_semaphore`（把 `max_concurrent_runs` 設為 0，讓 run 一直停在 queued）。
  - REST：`POST /sessions`（201）、`GET /sessions`、`GET /sessions/{id}`、`PATCH /sessions/{id}`、`GET /sessions/{id}/messages`、`POST /sessions/{id}/runs`（201）、`GET /runs/{id}`。

- [ ] **Step 1: 寫失敗的測試**（`app_services` fixture：`InMemoryStateStore`、`FakeLLM`、連到 `fake_mcp` 的 `ToolGateway`）

```python
async def test_run_to_completion_with_tool(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}, {"text": "完成"}, {"text": "標題"}])
    sid = (await client.post("/sessions")).json()["session_id"]
    rid = (await client.post(f"/sessions/{sid}/runs", json={"prompt": "找 x", "loop": "react"})).json()["run_id"]
    events = await wait_run_events(client, rid, until="run.result")
    types = [e["type"] for e in events]
    assert types[0] == "run.status" and {"tool.started", "tool.finished", "usage.updated", "progress"} <= set(types)
    assert events[-1]["data"]["text"] == "完成"
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert (await client.get(f"/runs/{rid}")).json()["run"]["status"] == "completed"

async def test_tool_results_in_single_user_message(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "a"}}, {"name": "l3__search", "input": {"query": "b"}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "兩個查詢")
    second = fake_llm.requests[1]["messages"]
    assert second[-1]["role"] == "user" and [b["type"] for b in second[-1]["content"]] == ["tool_result", "tool_result"]

async def test_history_is_append_only(client, fake_llm):
    fake_llm.load([{"thinking": "想", "tool_calls": [{"name": "l3__search", "input": {"query": "a"}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q")
    first, second = fake_llm.requests[0]["messages"], fake_llm.requests[1]["messages"]
    assert second[:len(first)] == first and second[len(first)]["content"][0]["type"] == "thinking"

async def test_create_errors(client, unavailable_store_client):
    sid = (await client.post("/sessions")).json()["session_id"]
    assert (await client.post(f"/sessions/{sid}/runs", json={"prompt": "x", "loop": "nope"})).status_code == 422
    assert (await client.post("/sessions/none/runs", json={"prompt": "x"})).status_code == 404
    assert (await unavailable_store_client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})).status_code == 503

async def test_concurrent_create_one_wins(client, slow_llm):                         # Review Focus 3
    sid = (await client.post("/sessions")).json()["session_id"]
    codes = sorted(r.status_code for r in await asyncio.gather(*[client.post(f"/sessions/{sid}/runs", json={"prompt": "x", "loop": "react"}) for _ in range(2)]))
    assert codes == [201, 409]

async def test_user_instruction_saved_and_listed(client, fake_llm):
    fake_llm.load([{"text": "ok"}, {"text": "t"}]); sid, _ = await run_to_end(client, "只改 billing")
    msgs = (await client.get(f"/sessions/{sid}/messages")).json()
    assert [m["content"] for m in msgs] == ["只改 billing"] and msgs[0]["message_kind"] == "prompt"

async def test_auto_title_then_user_title_sticks(client, fake_llm):
    fake_llm.load([{"text": "ok"}, {"text": "自動標題"}]); sid, _ = await run_to_end(client, "q")
    assert (await client.get(f"/sessions/{sid}")).json()["session"]["meta"]["title"] == "自動標題"
    await client.patch(f"/sessions/{sid}", json={"title": "我的"})
    assert (await client.get("/sessions")).json()[0]["title"] == "我的"

async def test_memory_write_failure_emits_event(client, fake_llm, store):
    store.fail_memory_write = True; fake_llm.load([{"text": "ok"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    assert any(e["type"] == "memory.error" and e["data"]["user_message_lost"] for e in await all_events(client, rid))
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: ReAct graph, commit checkpointer, run manager, sessions REST"`

---

### Task 7: 停止、繼續、修改、放棄、上限、重啟復原

**Files:**
- Modify: `runs/manager.py`、`runs/limits.py`、`web/app.py`
- Test: `tests/test_runs_control.py`

**Interfaces:**
- Consumes: Task 6 的 `RunManager`。
- Produces（REST 端點與 `RunManager` 方法同名）：
  - `stop(run_id)`：`queued` → 直接 `paused`／`user_stop`；`running` → `pausing`／`user_stop`，目前的 step 結束後變成 `paused`；`awaiting_approval` → 作廢所有核准，然後 `paused`；其他狀態 → 409。
  - `resume(run_id, body: ResumeIn)`：只能用在 `paused`，否則 409。有 `edit_prompt` 時，附加成新的 user 訊息並寫入記憶（D15）；有 `loop` 時換 thread（D13）；有 `limits` 時取代原上限。之後 `running`，以 `astream(None 或 新的 input)` 接續。
  - `edit(run_id, body: EditIn)`：用在 `running`、`awaiting_approval`、`pausing`，否則 409。狀態設為 `pausing`／`edit_pending`；目前的 step 結束後附加 user 訊息，回到 `running`。若原本是 `awaiting_approval`，先作廢核准。
  - `abort(run_id)`：只能用在 `paused`，否則 409。狀態 `aborted`，並呼叫 `thread_delete` 刪掉這個 run 所有的 thread。
  - 上限（D11）：`limit.reached {kind}`，接著 `run.status paused` 加對應的 pause_reason。
  - `recover()`：啟動時執行（D16）。
  - `llm_error`（D4）：`LLMRefusal` 或 `LLMError` → `paused`／`llm_error`。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_stop_running_then_resume(client, gated_llm):          # gated_llm：每次 LLM 呼叫都等測試放行
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1); assert (await client.post(f"/runs/{rid}/stop")).status_code == 200
    assert await status(client, rid) == "pausing"
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    await wait_status(client, rid, "paused", reason="user_stop")
    await client.post(f"/runs/{rid}/resume", json={}); gated_llm.release(text="done")
    await wait_status(client, rid, "completed")

async def test_stop_queued_goes_paused(client, full_semaphore):
    sid, rid = await start_run(client, "q")
    await client.post(f"/runs/{rid}/stop"); assert await status(client, rid) == "paused"

async def test_abort_only_paused(client, gated_llm):
    sid, rid = await start_run(client, "q")
    assert (await client.post(f"/runs/{rid}/abort")).status_code == 409
    await client.post(f"/runs/{rid}/stop"); gated_llm.release(text="x"); await wait_status(client, rid, "paused")
    assert (await client.post(f"/runs/{rid}/abort")).status_code == 200 and await status(client, rid) == "aborted"

async def test_step_limit_pauses_and_resume_with_new_limit(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": str(i)}}]} for i in range(5)] + [{"text": "ok"}])
    sid, rid = await start_run(client, "q", limits={"steps": 2})
    await wait_status(client, rid, "paused", reason="limit_steps")
    assert any(e["type"] == "limit.reached" for e in await all_events(client, rid))
    await client.post(f"/runs/{rid}/resume", json={"limits": {"steps": 100}}); await wait_status(client, rid, "completed")

async def test_edit_applies_after_step(client, gated_llm):
    sid, rid = await start_run(client, "q"); await gated_llm.wait_called(1)
    await client.post(f"/runs/{rid}/edit", json={"prompt": "改成只看 docs"})
    assert (await client.get(f"/runs/{rid}")).json()["run"]["pause_reason"] == "edit_pending"
    gated_llm.release(tool_call=("l3__search", {"query": "x"})); await gated_llm.wait_called(2)
    assert gated_llm.requests[1]["messages"][-1]["content"][-1]["text"] == "改成只看 docs"

async def test_refusal_pauses_llm_error(client, fake_llm):
    fake_llm.load([{"stop_reason": "refusal"}])
    sid, rid = await start_run(client, "q"); await wait_status(client, rid, "paused", reason="llm_error")

async def test_recover_marks_server_restart(services_factory, store):
    sid = await store.session_create({}); rid = await store.run_create({"session_id": sid, "status": "running"})
    await services_factory(store).runs.recover()
    assert (await store.run_get(rid))["pause_reason"] == "server_restart"

async def test_state_unavailable_pauses_and_blocks_new_runs(client, fake_llm, store):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}, {"text": "ok"}])
    sid, rid = await start_run(client, "q"); store.fail_commits = True
    await wait_status(client, rid, "paused", reason="state_unavailable")          # 從 L2 記憶體中的狀態讀
    sid2 = (await client.post("/sessions")).json()["session_id"]
    assert (await client.post(f"/sessions/{sid2}/runs", json={"prompt": "x"})).status_code == 503
    store.fail_commits = False
    await wait_until(lambda: store.run_get(rid), lambda r: r["pause_reason"] == "state_unavailable", timeout=8)   # 恢復後補送
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: stop/resume/edit/abort, limits, restart recovery"`

---

### Task 8: 核准流程

**Files:**
- Modify: `runs/manager.py`、`loop/react.py`（`approve` node）、`web/app.py`
- Test: `tests/test_approvals.py`

**Interfaces:**
- Consumes: Task 5 的 `needs_approval`；Task 6 的 `approve` node。
- Produces:
  - 圖在 `approve` node 的 `interrupt` 停下時：run 變成 `awaiting_approval`，`pending_approvals` 加 1，發 `approval.requested {approval_id, run_id, tool, server, args}`，其中 `args` 為完整參數。
  - `approve(run_id, approval_id, body: ApprovalIn)`：找不到時 404；已經處理過或已作廢時 409。接著發 `approval.resolved {decision, by: "user", reason?}`，`pending_approvals` 減 1，以 `Command(resume={approval_id: {"decision", "reason"}})` 接續執行。
  - 作廢（D10）時發 `approval.resolved {decision: "void", by: "system"}`。

- [ ] **Step 1: 寫失敗的測試**

```python
EDIT = ("l3__code_edit", {"uri": "code://r/a.py#f", "op": "delete", "dry_run": False})

async def test_approve_executes_tool(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}, {"text": "done"}, {"text": "t"}])
    sid, rid = await start_run(client, "刪掉 f")
    req = await wait_event(client, rid, "approval.requested")
    assert req["data"]["args"] == EDIT[1] and await status(client, rid) == "awaiting_approval"
    assert fake_mcp.calls("code_edit") == 0
    await client.post(f"/runs/{rid}/approvals/{req['data']['approval_id']}", json={"decision": "approve"})
    await wait_status(client, rid, "completed"); assert fake_mcp.calls("code_edit") == 1

async def test_reject_returns_user_rejected(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}, {"text": "ok"}, {"text": "t"}])
    sid, rid = await start_run(client, "q"); req = await wait_event(client, rid, "approval.requested")
    await client.post(f"/runs/{rid}/approvals/{req['data']['approval_id']}", json={"decision": "reject", "reason": "不要"})
    await wait_status(client, rid, "completed")
    tr = fake_llm.requests[1]["messages"][-1]["content"][0]
    assert tr["is_error"] and "使用者拒絕" in tr["content"] and fake_mcp.calls("code_edit") == 0

async def test_dry_run_needs_no_approval(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": "l3__code_edit", "input": {**EDIT[1], "dry_run": True}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q"); assert fake_mcp.calls("code_edit") == 1

async def test_approve_after_stop_is_409(client, fake_llm, fake_mcp):                # Review Focus 2
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}])
    sid, rid = await start_run(client, "q"); req = await wait_event(client, rid, "approval.requested")
    await client.post(f"/runs/{rid}/stop")
    assert (await wait_event(client, rid, "approval.resolved"))["data"]["decision"] == "void"
    r = await client.post(f"/runs/{rid}/approvals/{req['data']['approval_id']}", json={"decision": "approve"})
    assert r.status_code == 409 and fake_mcp.calls("code_edit") == 0
    assert (await client.post(f"/runs/{rid}/approvals/nope", json={"decision": "approve"})).status_code == 404

async def test_restart_while_awaiting_approval(services_factory, store, fake_llm, fake_mcp, client_for):   # Review Focus 5
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}, {"text": "done"}, {"text": "t"}])
    s1 = await services_factory(store); c1 = client_for(s1)
    sid, rid = await start_run(c1, "q"); await wait_event(c1, rid, "approval.requested")
    await s1.shutdown()                                                  # 模擬程序結束
    s2 = await services_factory(store); await s2.runs.recover(); c2 = client_for(s2)
    assert (await store.run_get(rid))["pause_reason"] == "server_restart"
    await c2.post(f"/runs/{rid}/resume", json={})
    req2 = await wait_event(c2, rid, "approval.requested", nth=2)
    await c2.post(f"/runs/{rid}/approvals/{req2['data']['approval_id']}", json={"decision": "approve"})
    await wait_status(c2, rid, "completed"); assert fake_mcp.calls("code_edit") == 1

async def test_huge_tool_result_truncated(client, fake_llm):                        # Review Focus 4
    fake_llm.load([{"tool_calls": [{"name": "l3__huge", "input": {}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q")
    assert len(fake_llm.requests[1]["messages"][-1]["content"][0]["content"]) <= 20100
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: approval flow via LangGraph interrupt"`

---

### Task 9: Router 與 Plan-and-Execute

**Files:**
- Create: `loop/router.py`、`loop/plan_execute.py`
- Modify: `loop/registry.py`、`runs/manager.py`
- Test: `tests/test_router.py`、`tests/test_plan_execute.py`

**Interfaces:**
- Produces:
  - `async route(llm, prompt: str, loops: list[dict]) -> {loop, reason}`（D5）。`CreateRun.loop` 是 None 或 `"auto"` 時，RunManager 先呼叫 route，再發 `loop.selected {loop, reason}`；使用者有指定 loop 時也發，此時 reason 為「使用者指定」。
  - `build_plan_execute(deps) -> StateGraph`：`planner`（structured output `{steps: list[str]}`，1–10 步；發 `plan.updated {plan}` 與 `progress {mode: "plan", current: 0, total, label}`）→ `execute`（對目前這一步跑一個 ReAct 子圖，輸入是該步的文字加上前面幾步的結果摘要）→ `replan`（structured output `{done: bool, plan?: list[str], answer?: str}`；計畫有改變時發 `plan.updated`；每完成一步發 `progress`）→ 尚未完成就回到 `execute`，完成就設定 `final = answer`。註冊名稱為 `plan_execute`。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_router_selects_and_emits(client, fake_llm):
    fake_llm.load([{"json": {"loop": "plan_execute", "reason": "多步驟"}}, {"json": {"steps": ["a"]}}, {"text": "A 完成"}, {"json": {"done": True, "answer": "全部完成"}}, {"text": "t"}])
    sid, rid = await start_run(client, "請分三步完成", loop=None)
    ev = await wait_event(client, rid, "loop.selected")
    assert ev["data"] == {"loop": "plan_execute", "reason": "多步驟"}
    assert "tool_choice" not in fake_llm.requests[0] and fake_llm.requests[0]["output_schema"]

async def test_router_bad_output_falls_back(fake_llm):
    fake_llm.load([{"json": {"loop": "nonsense"}}])
    assert (await route(fake_llm, "q", [{"name": "react"}, {"name": "plan_execute"}]))["loop"] == "react"

async def test_plan_execute_progress_and_replan(client, fake_llm):
    fake_llm.load([{"json": {"steps": ["查 A", "查 B"]}}, {"text": "A=1"}, {"json": {"done": False, "plan": ["查 B", "合併"]}},
                   {"text": "B=2"}, {"json": {"done": False}}, {"text": "合併=3"}, {"json": {"done": True, "answer": "3"}}, {"text": "t"}])
    sid, rid = await start_run(client, "q", loop="plan_execute")
    events = await wait_run_events(client, rid, until="run.result")
    plans = [e["data"]["plan"] for e in events if e["type"] == "plan.updated"]
    assert plans == [["查 A", "查 B"], ["查 B", "合併"]]
    assert [e["data"]["current"] for e in events if e["type"] == "progress"][-1] == 3 and events[-1]["data"]["text"] == "3"
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: router and plan-and-execute loop"`

---

### Task 10: 子 agent

**Files:**
- Create: `loop/subagent.py`
- Modify: `loop/react.py`（`spawn_subagent` 內建工具）、`runs/manager.py`
- Test: `tests/test_subagent.py`

**Interfaces:**
- Produces:
  - 內建工具 `l2__spawn_subagent`，schema 為 `{task: str, loop: "react" | "plan_execute" = "react"}`；只有主 run 看得到，子 run 看不到（深度上限 1）。
  - `RunManager.run_child(parent_run_id, task, loop) -> str`：建立子 run（`parent_run_id`；`limits.steps = subagents.max_steps`；tools 用 `for_subagent=True`），在父 run 的 `tools` node 中 await 到子 run 結束。子 run 的事件依 D9 寫進根 run 的事件流。發 `subagent.spawned {run_id, task, loop}` 與 `subagent.finished {run_id, summary}`（最終回答截到 2000 字元）。子 run 碰到步數上限時，以「已達步數上限」加目前的最後回答結束，狀態設為 `completed`。
  - 父 run 被停止時，子 run 也一起停止。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_subagent_events_in_parent_stream(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l2__spawn_subagent", "input": {"task": "查 A"}}]}, {"text": "A=1"}, {"text": "總結：1"}, {"text": "t"}])
    sid, rid = await start_run(client, "q", loop="react")
    events = await wait_run_events(client, rid, until="run.result")
    spawned = next(e for e in events if e["type"] == "subagent.spawned"); child = spawned["data"]["run_id"]
    assert any(e["run_id"] == child for e in events)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert next(e for e in events if e["type"] == "subagent.finished")["data"]["summary"] == "A=1"
    assert (await client.get(f"/runs/{rid}")).json()["children"][0]["run_id"] == child

async def test_subagent_cannot_see_approval_tools_or_spawn(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l2__spawn_subagent", "input": {"task": "x"}}]}, {"text": "c"}, {"text": "p"}, {"text": "t"}])
    await run_to_end(client, "q")
    child_tools = {t["name"] for t in fake_llm.requests[1]["tools"]}
    assert "l3__code_edit" not in child_tools and "l2__spawn_subagent" not in child_tools
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: sub-agents streaming into the root run"`

---

### Task 11: 內建 Graph、`/loops`、`graph_args`

**Files:**
- Create: `loop/graphs/registry.py`、`loop/graphs/reflexion.py`、`loop/graphs/evaluator_optimizer.py`
- Modify: `loop/registry.py`、`web/app.py`（`GET /loops`）
- Test: `tests/test_graphs.py`

**Interfaces:**
- Produces:
  - `register_graph(name: str, builder: Callable[[LoopDeps, BaseModel], StateGraph], args_model: type[BaseModel], description: str)`：名稱以 `graph:` 開頭。
  - `graph:reflexion`：`generate`（ReAct 子圖）→ `check`（structured output `{passed: bool, critique: str}`，發 `evaluation {criteria: success_criteria, round, passed, critique}`）→ 沒通過而且 `round < max_rounds` 時，把 critique 當成 user 訊息附加，然後回到 `generate`。
  - `graph:evaluator_optimizer`：`generate` → `evaluate`（structured output `{scores: {criterion: number}, total: number, critique: str}`，發 `evaluation {rubric, round, scores, total, critique}`）→ `total < threshold` 而且 `round < max_rounds` 時回到 `generate`。
  - `GET /loops` 回傳 `LoopRegistry.describe()`；Graph 附上 `args_schema`（`model_json_schema()`）與 `args_defaults`。
  - `CreateRun.graph_args` 以 `args_model.model_validate` 驗證，失敗時回 422，`detail` 列出欄位。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_loops_listing(client):
    loops = {l["name"]: l for l in (await client.get("/loops")).json()}
    assert {"react", "plan_execute", "graph:reflexion", "graph:evaluator_optimizer"} <= set(loops)
    assert loops["graph:evaluator_optimizer"]["args_defaults"] == {"threshold": 8.0, "max_rounds": 3}
    assert "rubric" in loops["graph:evaluator_optimizer"]["args_schema"]["required"]

async def test_graph_args_invalid_422(client):
    sid = (await client.post("/sessions")).json()["session_id"]
    r = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x", "loop": "graph:evaluator_optimizer", "graph_args": {"threshold": "high"}})
    assert r.status_code == 422

async def test_evaluator_optimizer_rounds(client, fake_llm):
    fake_llm.load([{"text": "v1"}, {"json": {"scores": {"正確": 5}, "total": 5, "critique": "不夠"}},
                   {"text": "v2"}, {"json": {"scores": {"正確": 9}, "total": 9, "critique": "好"}}, {"text": "t"}])
    sid, rid = await start_run(client, "寫一段", loop="graph:evaluator_optimizer", graph_args={"rubric": ["正確"]})
    events = await wait_run_events(client, rid, until="run.result")
    assert [e["data"]["total"] for e in events if e["type"] == "evaluation"] == [5, 9] and events[-1]["data"]["text"] == "v2"

async def test_reflexion_stops_at_max_rounds(client, fake_llm):
    fake_llm.load([{"text": "a"}, {"json": {"passed": False, "critique": "x"}}, {"text": "b"}, {"json": {"passed": False, "critique": "y"}}, {"text": "t"}])
    sid, rid = await start_run(client, "q", loop="graph:reflexion", graph_args={"success_criteria": "含 c", "max_rounds": 2})
    events = await wait_run_events(client, rid, until="run.result")
    assert len([e for e in events if e["type"] == "evaluation"]) == 2 and events[-1]["data"]["text"] == "b"
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: built-in graphs, /loops, graph_args validation"`

---

### Task 12: Context Manager、記憶情境、結果摘要

**Files:**
- Modify: `runs/manager.py`、`loop/react.py`
- Test: `tests/test_context.py`

**Interfaces:**
- Produces:
  - run 開始時呼叫 `ToolGateway.call_raw("l3", "memory_context", {"session_id"})`，把結果組進 system prompt，放在「已知記憶」段落。L3 失敗時 system prompt 改成「（目前無法取得記憶）」，不讓 run 失敗。
  - `LLMResponse.compacted` 為 true 時發 `context.compacted {before, after}`（D12）。
  - run 完成時以 `memory_write(scope=session, content=final[:2000], metadata={source: "result", run_id})` 寫入結果摘要。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_memory_context_in_system_prompt(client, fake_llm, fake_mcp):
    fake_mcp.memory_context = {"facts": [{"statement": "偏好繁體中文"}], "instructions": []}
    fake_llm.load([{"text": "ok"}, {"text": "t"}]); await run_to_end(client, "q")
    assert "偏好繁體中文" in fake_llm.requests[0]["system"]

async def test_compaction_event(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "a"}}], "usage": {"input_tokens": 160000, "output_tokens": 10}},
                   {"text": "ok", "compacted": True, "usage": {"input_tokens": 20000, "output_tokens": 5}}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    ev = next(e for e in await all_events(client, rid) if e["type"] == "context.compacted")
    assert ev["data"] == {"before": 160000, "after": 20000}

async def test_result_summary_written(client, fake_llm, store):
    fake_llm.load([{"text": "最終答案"}, {"text": "t"}]); sid, rid = await run_to_end(client, "q")
    assert [m["content"] for m in await store.memory_list(f"session:{sid}", metadata_filter={"source": "result"})] == ["最終答案"]
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L2: memory context, compaction events, result summaries"`

---

### Task 13: 進入點與 L2–L3–L4 整合測試

**Files:**
- Create: `src/agentloop/__main__.py`
- Test: `tests/test_main.py`、`tests/integration/test_l2_l3_l4.py`（`@pytest.mark.integration`，需要 `ctxstore` 與 `agentknow` 都已安裝）

**Interfaces:**
- Produces: `main(argv) -> int`。流程：讀設定 → 建立 StateStore（`l3_mcp` 或 `memory`）→ `ToolGateway.connect()`（連不上照常啟動）→ state 可用時執行 `RunManager.recover()`，不可用時每 5 秒重試 → `uvicorn.run(create_app(services), host, port)`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_main_refuses_non_loopback(tmp_path):
    assert main(["--config", str(write_cfg(tmp_path, host="0.0.0.0"))]) == 2

@pytest.mark.integration
async def test_full_stack_run(l4_gateway, l3_server, l2_app, fake_llm):     # 真的 L4 與 L3，假的 LLM
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "請假"}}]}, {"text": "完成"}, {"text": "標題"}])
    sid = (await l2_app.post("/sessions")).json()["session_id"]
    rid = (await l2_app.post(f"/sessions/{sid}/runs", json={"prompt": "請假規定", "loop": "react"})).json()["run_id"]
    await wait_status(l2_app, rid, "completed")
    seqs = [e["seq"] for e in await l3_server.state_events_read(rid)]
    assert seqs == list(range(1, len(seqs) + 1))
    assert [m["content"] for m in (await l2_app.get(f"/sessions/{sid}/messages")).json()] == ["請假規定"]
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行全部** `cd l2 && pytest -v`，以及 `pytest -m integration -v`，Expected: all passed → **Step 5: Commit** `git commit -m "L2: entrypoint and full-stack integration test"`

---

## 完成條件

- `cd l2 && pytest -v` 全部通過（integration 測試預設跳過）；在 L3、L4 都已安裝的環境下，`pytest -m integration -v` 也通過。
- 手動冒煙測試：依序啟動 L4、L3 worker、L3 server，再執行 `python -m agentloop --config l2.yaml`（需要 Claude 的憑證：`ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart`）。以 `curl -N` 訂閱 `/runs/{id}/events`，送出一個需要 `code_edit` 的任務，應該看到 `approval.requested`；核准後，repo 檔案被修改，最後收到 `run.result`。
- 不在本計畫：本機 LLM provider、`graph:deep_research`、L1。

## L3 實作後的修正（2026-12-27，L3 執行紀錄）

L3 已實作完成（見 `2026-12-26-l3-execution-notes.md`）。L2 依下列實際行為實作與測試：

- `code_edit` 核准流程（規格 §2.2，補 D10）：`approve` node 遇到需要核准的 `code_edit(dry_run=false)` 時，先以相同參數加 `dry_run=true` 呼叫一次（無副作用，免核准），把結果的 `diff`（受 token 預算限制，可能 `truncated`）、`files`、`base_hashes {相對路徑: sha256}` 放進 `approval.requested.data.preview`；dry run 本身回錯誤時不請求核准，直接把錯誤當工具結果。核准後 `tools` node 以 `dry_run=false` 呼叫，模型沒給 `expected_hash` 時補上 `base_hashes[uri 的檔案路徑]`（`code://repo/路徑#符號` 的路徑部分）；檔案在中間被改過時 L3 回 `CONFLICT`，照一般工具錯誤交給模型。`expected_hash` 只保護主檔案；多檔 rename 的其他檔案列在 `files`。rename 以名稱比對，可能改到同名的無關識別字，所以 preview 要完整給使用者看。測試中計算「工具被執行幾次」時只算 `dry_run=false` 的呼叫。
- `search` 結果多一個 `degraded` 欄位：embedder（Ollama）停掉時為 `"embedder unavailable: full-text results only"`，否則為 null。L2 不需處理，可原樣交給模型。
- `code_symbol` 的 `references` 這一版永遠是空的；`inherits` 有值。
- L3 錯誤一律是 `isError` 的 JSON `{code, message, hint}`；`READONLY_VIOLATION`（`db_query` 拒絕寫入）屬於模型可自行修正的錯誤，與 `INVALID_ARGUMENT` 同等處理。
- `server.yaml` 列出的來源由 L3 worker 啟動時自動排入索引；L2 不必呼叫 `index_refresh`。
- L3 server 只聽 loopback；L4 版本不符時 worker 以 2 結束，server 繼續執行但工具回 `SOURCE_UNAVAILABLE`。L2 的 `/health` 以 MCP 可連線與否判斷，不需辨認版本。
- 整合測試（`-m integration`）以真的 `python -m ctxstore`、`python -m agentknow.worker`、`python -m agentknow.server` 啟動，至少列出 `/mcp` 的 9 個工具並呼叫一次 `search`（取代先前待補的「透過 MCP client 實測 L3 工具」）。
