# AI Agent 系統規格書

- 日期：2026-12-21
- 版本：v3.1（草稿，待審）
- 範圍：只保留**系統架構**、**整體循序圖**、**四層之間的溝通介面（API 表）**。

> 名詞：本文件有兩個 gateway。**L3 Gateway** 是 L3 對 L2 的 MCP 入口；**L4 Storage Gateway**（簡稱 L4 Gateway）是 L4 對 L3 的 HTTP 入口。

---

## 1. 系統架構

使用者在桌面 App（L1）下任務。L2 選擇推理方式（loop）並執行，透過 MCP 呼叫 L3 取得程式碼、文件、資料庫與記憶等知識，也透過外部 MCP server（GitHub、Slack 等）做動作。L3 的所有內部資料存在 L4，並且只經過 L4 Storage Gateway 存取。

每一層都拆成相同的三段：**對外介面**（接收上一層的呼叫）→ **核心**（這一層的邏輯）→ **對下層的用戶端**（呼叫下一層）。L4 是最底層，沒有對下層的用戶端，核心直接操作儲存。

```mermaid
flowchart LR
    U((使用者)) --> UI
    subgraph PC [使用者電腦（Windows / macOS）]
      subgraph L1P ["L1（一個程序）"]
        UI["畫面<br/>NiceGUI native"]
        C1["L2 Client<br/>REST + SSE 用戶端"]
        UI --> C1
      end
      subgraph L2P ["L2（一個程序）"]
        WS["L2 Web Server<br/>FastAPI 127.0.0.1:8700<br/>REST + SSE"]
        AL["Agent Loop<br/>Run Manager · Router · loops · 子 agent<br/>核准 · 上限 · Context Manager"]
        MC["MCP Client<br/>Tool Gateway · StateStore"]
        WS --> AL --> MC
      end
      subgraph L3P ["L3（兩個程序）"]
        subgraph L3S ["server 程序"]
          GW["L3 Gateway<br/>127.0.0.1:8600<br/>/mcp · /state-mcp · /admin-mcp"]
          MOD["知識模組<br/>code · docs · db · memory · state<br/>Core：檢索 · URI · 預算"]
          SC3["StorageClient"]
          GW --> MOD --> SC3
        end
        subgraph L3W ["worker 程序"]
          WK["索引 worker<br/>解析 · 切塊 · embedding · 摘要"]
          SCW["StorageClient"]
          WK --> SCW
        end
      end
      subgraph L4P ["L4（一個程序）"]
        SG["L4 Storage Gateway<br/>127.0.0.1:8650 /v1"]
        SM["StorageManager<br/>寫入佇列 · 讀取連線池"]
        DB[("storage/<br/>SQLite + FTS5 + sqlite-vec<br/>檔案、JSON")]
        SG --> SM --> DB
      end
      OL["Ollama + 本地 embedding"]
    end
    C1 -- "REST + SSE" --> WS
    MC -- "MCP /mcp（agent 工具）<br/>MCP /state-mcp（狀態、記憶寫入）" --> GW
    MC -- MCP --> EXT["外部 MCP server<br/>GitHub / Slack ..."]
    AL -- HTTPS --> LLM["雲端 LLM（可換本地）"]
    SC3 -- "HTTP /v1" --> SG
    SCW -- "HTTP /v1" --> SG
    MOD -- 唯讀 --> XDB[("公司資料庫<br/>PG / MySQL / Mongo / ES / Neo4j")]
    MOD -- "code_edit（核准後）" --> REPO["Git repos / 文件資料夾"]
    WK -- 就地讀取 --> REPO
    WK --> OL
    MOD --> OL
```

| 層 | 對外介面 | 核心 | 對下層的用戶端 | 程序與位址 |
|---|---|---|---|---|
| L1 | 畫面（NiceGUI native）：送任務、看進度、核准、停止 | 畫面狀態 `RunView` 與事件處理 | L2 Client（httpx、httpx-sse）→ L2 Web Server | 1 個視窗 |
| L2 | L2 Web Server（FastAPI）：REST + SSE | Agent Loop（LangGraph）：Run Manager、Router、loops、子 agent、核准、上限、Context Manager | MCP Client：Tool Gateway（知識工具、外部工具）、StateStore（`/state-mcp`）→ L3 Gateway | `127.0.0.1:8700` |
| L3 | L3 Gateway（FastMCP）：`/mcp`、`/state-mcp`、`/admin-mcp` | 知識模組（code、docs、db、memory、state）與 Core（檢索、URI、預算）；索引 worker（獨立程序，沒有對外介面） | StorageClient（httpx）→ L4 Storage Gateway | L3 Gateway `127.0.0.1:8600`、索引 worker |
| L4 | L4 Storage Gateway（FastAPI）：HTTP `/v1` | StorageManager：寫入佇列、讀取連線池、資料表與索引 | —（直接操作 `storage/`） | `127.0.0.1:8650` |

**連線規則**：每一層只連它的下一層。L1 只連 L2；L2 只連 L3（另可直接連外部 MCP server 與 LLM）；L3 只連 L4（另以唯讀帳號直連公司資料庫）；L4 不主動連任何層。下層只回應呼叫，不主動連上層。

---

## 2. 整體循序圖

### 2.1 建立任務到完成

```mermaid
sequenceDiagram
    participant U as 使用者
    participant L1
    participant L2
    participant L3 as L3 Gateway
    participant L4 as L4 Storage Gateway
    U->>L1: 輸入任務、送出
    L1->>L2: POST /sessions/{id}/runs
    L2->>L3: /state-mcp state_run_create
    L3->>L4: POST /v1/call/create_run
    L2->>L3: /state-mcp memory_write(source=user)
    L3->>L4: POST /v1/call/save_message
    L2-->>L1: 201，L1 開 SSE GET /runs/{id}/events
    loop 每個 step
        L2->>L3: /mcp search / read / code_symbol ...
        L3->>L4: search_fts + search_vector ...（平行）
        L3-->>L2: 結果（≤ max_tokens）
        L2-->>L1: SSE llm.token / tool.* / progress
        L2->>L3: /state-mcp state_commit(commit_id, run_fields, events, checkpoint, writes)
        L3->>L4: POST /v1/call/commit_run_state（單一交易、冪等）
        L4-->>L3: seqs
        L3-->>L2: seqs
    end
    L2-->>L1: SSE run.result、run.status=completed
```

### 2.2 agent 修改程式碼（需要核准）

```mermaid
sequenceDiagram
    participant L1
    participant L2
    participant L3 as L3 Gateway
    participant R as repo 檔案
    participant L4 as L4 Storage Gateway
    L2->>L3: /mcp code_edit(dry_run=true)（免核准）
    L3-->>L2: diff
    L2-->>L1: SSE approval.requested（完整參數）
    L1->>L2: POST /runs/{id}/approvals/{aid} approve
    L2->>L3: /mcp code_edit(dry_run=false, expected_hash)
    L3->>R: 重新解析 → 驗證語法 → 原子寫入
    L3->>L4: POST /v1/batch：record_code_edit、save_ast、enqueue_job(priority 0)
    L3-->>L2: {edit_id, diff, reindex: queued}
    L2-->>L1: SSE approval.resolved、tool.finished
```

拒絕時檔案不變，agent 收到「使用者拒絕」的工具結果。寫入 L4 失敗時，L3 以修改前內容還原檔案並回 `SOURCE_UNAVAILABLE`。

### 2.3 重新打開舊 session

```mermaid
sequenceDiagram
    participant L1
    participant L2
    participant L3 as L3 Gateway
    participant L4 as L4 Storage Gateway
    L1->>L2: GET /sessions/{id}
    L2->>L3: /state-mcp state_session_get、state_run_list(session_id)
    L3->>L4: get_session、list_runs
    L2-->>L1: session 與 run 清單
    L1->>L2: GET /runs/{id}/events（每個 run）
    L2->>L3: /state-mcp state_events_read（記憶體快取不夠時）
    L3->>L4: read_run_events
    L2-->>L1: SSE 補送事件
    L1->>L2: GET /sessions/{id}/messages
    L2->>L3: /state-mcp memory_list(scope="session:{id}", metadata_filter={source: user})
    L3->>L4: list_messages
    L2-->>L1: 使用者指示清單
```

---

## 3. 層間溝通介面

| 介面 | 協定 | 位址 |
|---|---|---|
| L1 → L2 | REST + SSE | `http://127.0.0.1:8700` |
| L2 → L3 | MCP（Streamable HTTP） | `http://127.0.0.1:8600/mcp`、`/state-mcp`、`/admin-mcp` |
| L3 → L4 | HTTP + JSON | `http://127.0.0.1:8650/v1` |

### 3.1 L1 ↔ L2：REST + SSE

**REST 端點**

| 方法 | 路徑 | 說明 |
|---|---|---|
| POST | `/sessions` | 建立 session（標題由 L2 自動產生） |
| GET | `/sessions` | 列出 session，每筆附 `title`、`latest_run`、`pending_approvals` |
| GET | `/sessions/{id}` | 取得 session 與其所有 run |
| PATCH | `/sessions/{id}` | 改標題：`{title}` |
| GET | `/sessions/{id}/messages` | 使用者在這個 session 下過的所有指示（從 L3 記憶讀回） |
| POST | `/sessions/{id}/runs` | 建立 run：`{prompt, loop?, limits?, graph_args?}`；已有作用中的 run 回 `409`，L3 不可用回 `503`，`graph_args` 不合法回 `422` |
| GET | `/runs/{id}` | run 狀態、進度、用量、子 run |
| POST | `/runs/{id}/stop` | 停止（變成暫停；`queued` 直接變 `paused`） |
| POST | `/runs/{id}/resume` | 繼續：`{edit_prompt?, loop?, limits?}` |
| POST | `/runs/{id}/edit` | 執行中修改 prompt：等目前 step 結束後套用並繼續 |
| POST | `/runs/{id}/abort` | 放棄（只能對 `paused`） |
| POST | `/runs/{id}/approvals/{approval_id}` | `{decision: approve\|reject, reason?}`；作廢或已處理回 `409`，找不到回 `404` |
| GET | `/runs/{id}/events` | **SSE 串流**：該 run 與其子 run 的事件；重連時帶 `Last-Event-ID` |
| GET | `/events` | **全域 SSE 串流**：只推送 `session.updated`；連線時先送所有 session 的快照 |
| GET | `/loops` | 可用的 loop 與 Graph 清單；Graph 附 `args_schema`、`args_defaults` |
| GET | `/health` | L2 狀態、各 MCP server 連線狀態、state 是否可用 |

**SSE 事件**：每個事件 `{seq, run_id, type, ts, data}`，`seq` 為 SSE 的 `id`，每個 run 內遞增。

| type | data |
|---|---|
| `run.status` | 新狀態、`pause_reason` |
| `loop.selected` | loop 名稱、Router 理由 |
| `progress` | `{mode: "plan"\|"activity", current, total?, label}` |
| `plan.updated` | 完整計畫 |
| `llm.token` | `{step_id, text, final}`：最終回答的串流片段；`final=true` 為該 step 的完整文字 |
| `llm.thinking` | `{step_id, text, final}`：思考過程，格式同 `llm.token` |
| `session.updated` | session 的標題或狀態摘要改變（格式同 `GET /sessions` 的一筆） |
| `tool.started` / `tool.finished` / `tool.error` | 工具名稱、參數摘要、結果摘要 |
| `approval.requested` | `{approval_id, run_id, tool, server, args}`：`args` 為完整參數 |
| `approval.resolved` | `{approval_id, run_id, decision: approve\|reject\|void, reason?, by: user\|system}` |
| `subagent.spawned` / `subagent.finished` | 子 run id、任務、loop、摘要 |
| `usage.updated` | 步數、token、時間的已用量與上限 |
| `limit.reached` | 哪一種上限 |
| `context.compacted` | 壓縮前後 token 數 |
| `evaluation` | 內建 Graph 的檢查結果：成功條件或評分標準、每輪分數、critique 摘要 |
| `memory.error` | 記憶寫入失敗（`user_message_lost=true` 表示使用者指示沒存進 L3） |
| `run.result` | 最終回答 |

run 的狀態：`queued`、`running`、`awaiting_approval`、`pausing`、`paused`、`completed`、`failed`、`aborted`。`pause_reason`：`user_stop`、`limit_steps`、`limit_tokens`、`limit_time`、`server_restart`、`edit_pending`、`llm_error`、`state_unavailable`。

### 3.2 L2 ↔ L3：MCP

L3 Gateway 在同一個程序、同一個 port 開三個端點，**以端點決定能看到哪些工具**（不是權限控管，本版不驗證身分）。

| 端點 | 使用者 | 工具數 |
|---|---|---|
| `/mcp` | L2 Tool Gateway，轉給 agent 使用 | 9 |
| `/state-mcp` | L2 程式本身（StateStore、Memory Bridge），**agent 看不到** | 14 |
| `/admin-mcp` | 管理者（MCP Inspector、L3 CLI） | 27（全部） |

**`/mcp`：agent 工具**

| 工具 | 說明 |
|---|---|
| `search(query, modules?, scope?, mode="hybrid"\|"exact", filters?, limit=10)` | 跨模組檢索（code、docs、db、memory）。`scope` 為 URI 前綴。回傳 URI + 模組 + 摘要 + 分數 + 命中片段 |
| `read(uri, level="l1"\|"l2", cursor?)` | 讀任一物件：符號原始碼、文件 section、DB collection 的欄位與查詢語法、記憶事實；可分段續取 |
| `browse(uri?)` | 列出某節點的子項；不帶 uri 時列出各模組的根 |
| `index_status(module?)` | 索引進度、job 統計、最近錯誤、外部 DB 與 L4 連線狀態 |
| `db_query(source, query, max_rows=100)` | 以該資料庫的原生語言執行唯讀查詢 |
| `code_symbol(uri, relations=["callers","callees"], depth=1)` | 取符號定義與呼叫、引用、繼承關係 |
| `code_overview(uri)` | repo 或目錄的結構與重要符號簽名 |
| `code_edit(uri, op, new_code?, new_name?, expected_hash?, dry_run=false, edit_id?)` | 以 AST 修改程式碼（`replace`、`replace_body`、`insert_before`、`insert_after`、`delete`、`rename`、`undo`）。**`dry_run=false` 時 L2 要先取得使用者核准** |
| `memory_context(session_id, user_id?, project?)` | session 開始時取得「目前已知」的記憶摘要 |

**`/state-mcp`：L2 的狀態與記憶寫入**

| 工具 | 說明 |
|---|---|
| `state_session_create(meta)` | 建立 session，回傳 `{session_id}` |
| `state_session_get(session_id)` | 取得 `{session_id, meta, created_at, updated_at}` |
| `state_session_list()` | 依更新時間新到舊；每筆附 `latest_run` 與 `pending_approvals` |
| `state_session_update(session_id, meta)` | 取代 `meta` |
| `state_run_create(run)` | 建立 run 記錄，回傳 `{run_id}` |
| `state_run_get(run_id)` | 取得 run 記錄 |
| `state_run_list(session_id?, status?)` | 列出 run；`status` 可為陣列（重啟復原時用） |
| `state_commit(commit_id, run_id, run_fields?, events[], checkpoint?, writes[])` | 單一交易：更新 run、附加事件、存 checkpoint 與 pending writes；回傳 `{seqs}`。同一 `commit_id` 重送時回傳第一次的結果 |
| `state_events_read(run_id, after_seq, limit=500)` | 讀 `after_seq` 之後的事件 |
| `state_checkpoint_get(thread_id, checkpoint_ns="", checkpoint_id?)` | 不給 id 取最新；含 pending writes |
| `state_checkpoint_list(thread_id, checkpoint_ns?, before?, limit?)` | checkpoint 歷史，新到舊 |
| `state_thread_delete(thread_id)` | 刪除該 thread 的 checkpoint（事件與 run 保留） |
| `memory_write(scope, content, kind="event"\|"fact", metadata?)` | 寫入記憶；L2 以 `metadata.source=user` 標記使用者指示 |
| `memory_list(scope, kind?, metadata_filter?, after_id?, limit=100)` | 依時間列出某 scope 的事件；L2 用來讀回使用者指示 |

checkpoint 與 writes 的內容以 base64 傳遞，L3、L4 都不解讀。

**`/admin-mcp`：以上全部，再加管理工具**

| 工具 | 說明 |
|---|---|
| `code_add_repo(name, path, languages?, branch?, editable=false)` | 登記新的 repo 並開始索引 |
| `docs_add(collection, path?, file_name?, content_base64?)` | 登記文件資料夾，或上傳單一文件 |
| `index_refresh(uri_prefix)` | 重新掃描、索引某個 repo、目錄或文件集合 |
| `source_remove(uri_prefix)` | 移除以工具新增的來源（刪除索引，不刪原始檔） |

**錯誤**：工具錯誤一律回 `{code, message, hint}`。錯誤碼：`NOT_FOUND`、`INVALID_ARGUMENT`、`READONLY_VIOLATION`、`SOURCE_UNAVAILABLE`、`TIMEOUT`、`PATH_NOT_ALLOWED`、`MODULE_DISABLED`、`CONFLICT`、`SYNTAX_ERROR`、`INTERNAL`。

### 3.3 L3 ↔ L4：Storage Gateway HTTP API

L3 只透過 `StorageClient` 呼叫，方法名稱與下表相同。

**端點**

| 方法與路徑 | 說明 |
|---|---|
| `POST /v1/call/{method}` | 呼叫一個方法；body 為參數物件 |
| `POST /v1/batch` | `{ops: [{method, args}]}`：多個寫入方法在同一個交易內依序執行，任一失敗全部回滾；最多 500 個 op |
| `GET /v1/methods` | 方法清單：名稱、類別、參數 JSON Schema |
| `GET /v1/health` | `{status, api_version, schema_version, embedding_dim, writer_queue_depth}` |
| `POST /v1/admin/backup` | `{dest_path}`：線上備份資料庫 |

**回應格式**

```json
{"ok": true,  "result": {...}, "request_id": "..."}
{"ok": false, "error": {"code": "NOT_FOUND", "message": "..."}, "request_id": "..."}
```

- header `X-Request-Id` 由 L3 帶入，L3 與 L4 的 log 用同一個值。
- bytes 以 `{"$b64": "..."}` 表示；向量以 `{"$f32": "<base64 float32>"}` 或數字陣列表示；時間為 ISO 8601（UTC）。

**方法**（讀＝不改資料；寫＝改資料；冪等＝可安全重送。只有寫入方法能放進 `batch`）

| 類別 | 方法 |
|---|---|
| 訊息 | `save_message`（寫）、`get_messages`（讀）、`execute_query`（讀，只允許 SELECT） |
| 檔案 | `save_file`（寫）、`delete_file`、`register_external_file`、`update_file_status`（寫，冪等）、`read_file`、`get_file_info`、`list_files`、`detect_changes`（讀） |
| 索引物件 | `upsert_item`、`delete_items`、`save_content`（寫，冪等）、`get_item`、`list_children`、`read_content`（讀） |
| 檢索 | `replace_chunks`（寫，冪等）、`search_fts`、`search_vector`（讀） |
| 關係圖 | `add_edges`、`replace_edges_from`（寫，冪等）、`get_neighbors`（讀） |
| 記憶 | `save_fact`（寫）、`mark_consolidated`、`invalidate_fact`、`purge_messages`（寫，冪等）、`get_unconsolidated_messages`、`get_facts`、`list_messages`（讀） |
| 工作佇列 | `claim_job`、`fail_job`（寫）、`enqueue_job`（寫；有 `dedupe_key` 時冪等）、`complete_job`、`requeue_stale_jobs`（寫，冪等）、`job_stats`（讀） |
| JSON | `save_json`（寫，冪等）、`load_json`（讀） |
| Checkpoint | `put_checkpoint`、`put_checkpoint_writes`、`delete_checkpoint_thread`（寫，冪等）、`get_checkpoint`、`list_checkpoints`（讀） |
| 程式碼修改紀錄 | `record_code_edit`、`mark_code_edit_undone`（寫）、`purge_code_edits`（寫，冪等）、`get_code_edit`、`list_code_edits`（讀） |
| State | `create_session`、`create_run`（寫）、`update_session`、`commit_run_state`（寫，冪等）、`get_session`、`list_sessions`、`get_run`、`list_runs`、`read_run_events`（讀） |
| AST | `save_ast`、`delete_ast`（寫，冪等）、`get_ast`、`list_ast_errors`（讀） |
| 管理 | `health`（讀）、`backup`（寫，只經 `/v1/admin/backup`） |

L3 state 工具與 L4 方法的對應：`state_session_*` → `create_session` / `get_session` / `list_sessions` / `update_session`；`state_run_*` → `create_run` / `get_run` / `list_runs`；`state_commit` → `commit_run_state`；`state_events_read` → `read_run_events`；`state_checkpoint_get` / `_list` → `get_checkpoint` / `list_checkpoints`；`state_thread_delete` → `delete_checkpoint_thread`；`memory_write` → `save_message` 或 `save_fact`；`memory_list` → `list_messages`。

**錯誤碼**

| 錯誤碼 | HTTP | 意義 |
|---|---|---|
| `NOT_FOUND` | 404 | 資料或方法不存在 |
| `INVALID_ARGUMENT` | 400 | 參數不合法、batch 放了不允許的方法或超過上限 |
| `READONLY_VIOLATION` | 403 | `execute_query` 收到非 SELECT |
| `CONFLICT` | 409 | `record_code_edit` 的 `edit_id` 重複 |
| `STORAGE_BUSY` | 503 | 寫入佇列已滿 |
| `TIMEOUT` | 504 | 超過伺服端逾時（寫入可能已提交，只能重試冪等方法） |
| `INTERNAL` | 500 | 其他錯誤（訊息不含堆疊） |
