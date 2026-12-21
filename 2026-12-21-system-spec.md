# AI Agent 系統規格書

- 日期：2026-12-21
- 版本：v3.0（草稿，待審）。取代 2026-12-20 的各層規格（L1 v1.1、L2 v1.4、L3、L4 v2.0）與其整合版。
- 範圍：整個系統，分四層：L1 UI、L2 Agent Loop、L3 Agent Knowledge（MCP server）、L4 儲存層（含 L4 Storage Gateway）。
- 組成：

  | 部 | 內容 |
  |---|---|
  | 第 0 部 | 系統總覽、連線矩陣、部署、跨層契約、資料歸屬、端到端流程、故障行為 |
  | 第 1 部 | L1 UI：桌面 App |
  | 第 2 部 | L2 Agent Loop：loop、子 agent、核准、上限、狀態保存 |
  | 第 3 部 | L3 Agent Knowledge：MCP server、四個知識模組與 state 模組、索引 worker、CLI |
  | 第 4 部 | L4 儲存層：資料結構、StorageManager 介面、L4 Storage Gateway |
  | 第 5 部 | 全系統驗收、待決事項、全系統實作順序 |

> 標記說明：**【決定】** 是使用者拍板的；**【提案】** 是撰寫者的判斷，可推翻。沒有標記的內容是規格本身的描述，或由標記過的決定直接推得。
>
> 引用方式：「第 2 部 15.2」指第 2 部的第 15.2 節。各部的節號各自獨立。
>
> 名詞：本文件有兩個 gateway。**L3 Gateway** 是 L3 對 L2 的 MCP 入口（第 3 部 4.3）；**L4 Storage Gateway**（簡稱 L4 Gateway）是 L4 對 L3 的 HTTP 入口（第 4 部第 5 節）。

---

## 0.1 系統總覽

使用者在桌面 App（L1）下任務。L2 選擇推理方式（loop）並執行。執行時透過 MCP 呼叫 L3 取得程式碼、文件、資料庫與記憶等知識，也透過外部 MCP server（GitHub、Slack 等）做動作。L3 的所有內部資料存在 L4，並且只經過 L4 Storage Gateway 存取。

```mermaid
flowchart LR
    U((使用者)) --> L1
    subgraph PC [使用者電腦（Windows / macOS）]
      L1["L1 桌面 App<br/>NiceGUI native"]
      L2["L2 Agent Loop<br/>FastAPI 127.0.0.1:8700"]
      subgraph L3P ["L3（兩個程序）"]
        GW["L3 Gateway<br/>127.0.0.1:8600<br/>/mcp · /state-mcp · /admin-mcp"]
        WK["L3 索引 worker"]
      end
      subgraph L4P ["L4（一個程序）"]
        SG["L4 Storage Gateway<br/>127.0.0.1:8650 /v1"]
        DB[("storage/<br/>SQLite + FTS5 + sqlite-vec<br/>檔案、JSON")]
      end
      OL["Ollama + 本地 embedding"]
    end
    L1 -- "REST + SSE" --> L2
    L2 -- "MCP /mcp（agent 工具）" --> GW
    L2 -- "MCP /state-mcp（狀態、記憶寫入）" --> GW
    L2 -- MCP --> EXT["外部 MCP server<br/>GitHub / Slack ..."]
    L2 -- HTTPS --> LLM["雲端 LLM（可換本地）"]
    L2 -. tracing .-> LS["LangSmith"]
    GW -- "HTTP（StorageClient）" --> SG
    WK -- "HTTP（StorageClient）" --> SG
    SG --> DB
    GW -- 唯讀 --> XDB[("公司資料庫<br/>PG / MySQL / Mongo / ES / Neo4j")]
    WK -- 就地讀取 --> REPO["Git repos / 文件資料夾"]
    GW -- "code_edit（核准後）" --> REPO
    SG -. "只讀：計算已登記檔案的 hash" .-> REPO
    WK --> OL
    GW --> OL
```

| 層 | 是什麼 | 技術 | 程序 |
|---|---|---|---|
| L1 | 桌面 App：送任務、看進度、核准、停止 | Python、NiceGUI native、httpx | 1 |
| L2 | Agent 的大腦：loop、子 agent、核准、上限 | Python、LangGraph、FastAPI、MCP client | 1 |
| L3 | 知識層：code / docs / db / memory 四模組，加上保存 L2 狀態的 state 模組 | Python、FastMCP、tree-sitter、Docling、本地模型 | 2（L3 Gateway、索引 worker），另有需要時才執行的 CLI |
| L4 | 儲存：SQLite + FTS5 + sqlite-vec、檔案、JSON、快取，以 L4 Storage Gateway 對外 | Python、SQLite、HTTP（JSON） | 1（L4 Storage Gateway） |

**L4 是一個服務，只給 L3 用。【決定】** L4 Storage Gateway 是唯一開啟 SQLite 檔案與 `storage/` 目錄的程序。L3 的 server、worker 與 CLI 都透過 `StorageClient` 以 HTTP 呼叫它。L1、L2 不連 L4。

**為什麼 L4 要有 gateway。【決定】** 原本 L4 是 L3 程序內的函式庫，L3 的 server 與 worker 各開一份 SQLite 連線，造成三個問題：兩個程序搶同一把寫鎖；兩個程序都必須掛載同一個本機 `storage/`；換語言實作 worker 時，必須重寫 SQLite schema 與交易規則。改成 gateway 後，寫入只有一個程序、L3 不碰儲存檔案、跨程序的契約變成一份 HTTP API。代價是每次存取多一次本機 HTTP 往返，以及「跨多次呼叫的交易」改成 `batch`（第 4 部 5.4）。

## 0.2 連線矩陣

| 從 → 到 | 允許？ | 方式 | 依據 |
|---|---|---|---|
| L1 → L2 | ✓ | REST + SSE，`http://127.0.0.1:8700` | 第 1 部【決定】 |
| L1 → L3、L4、任何 MCP、資料庫 | ✗ | — | 第 1 部【決定】 |
| L2 → L3 | ✓ | MCP Streamable HTTP：`/mcp`（agent 工具）、`/state-mcp`（狀態與記憶寫入） | 第 2 部【決定】、本部 0.4.2 |
| L2 → 外部 MCP server | ✓ | MCP（stdio 或 HTTP）；工具一律需使用者核准 | 第 2 部【決定】 |
| L2 → L4、任何資料庫或檔案儲存 | ✗ | — | 第 2 部【決定】 |
| L3 → L4 | ✓ | HTTP + JSON，`http://127.0.0.1:8650/v1`，只透過 `StorageClient` | 第 4 部第 5 節【決定】 |
| L3 → 公司資料庫 | ✓ | 唯讀帳號直連（不經 L4） | 第 3 部 7.1 |
| L3 → repo、文件資料夾 | ✓ | 就地讀取；`editable` repo 可經 `code_edit` 寫入 | 第 3 部 7.2 |
| L4 → repo、文件資料夾 | ✓（只讀） | `detect_changes` 計算已登記外部檔案的 hash；不寫入 | 第 4 部 1.2 |
| L3 → L2、L4 → L3 | ✗ | 下層只回應呼叫，不主動連上層 | — |

## 0.3 部署與啟動（練習階段）

- 全部在**同一台使用者電腦**上執行（Windows 或 macOS）。L3、L4 可直接以 Python 執行，或用 Docker Desktop 跑第 3 部第 8 節的 Compose。`storage/` 一定要在本機磁碟（SQLite 的檔案鎖在網路檔案系統上不可靠），而且只有 L4 Gateway 會開啟它。
- 程序與連接埠：

  | 程序 | 位址 | 設定檔 |
  |---|---|---|
  | L4 Storage Gateway | `127.0.0.1:8650`（`/v1`） | `storage.yaml` |
  | L3 Gateway（server） | `127.0.0.1:8600`（MCP 三個端點；選配 REST 在 `/api`） | `server.yaml` |
  | L3 索引 worker | — | `server.yaml`（同一份） |
  | L3 CLI（開發／管理用，需要時才執行） | 預設連 `127.0.0.1:8600/admin-mcp` | `server.yaml`（同一份） |
  | Ollama | `127.0.0.1:11434` | — |
  | L2 | `127.0.0.1:8700` | `l2.yaml` |
  | L1 | 視窗 | `settings.json`（使用者設定資料夾） |

- **啟動順序建議**：Ollama → L4 Gateway → L3 worker → L3 server → L2 → L1。任何一個先後顛倒都不會當機：
  - L1 連不到 L2 時顯示「無法連線」並每 5 秒重試（第 1 部 11）。
  - L2 連不到 L3 時仍能啟動，但不接受新 run（回 `503`），連上後才執行重啟復原（第 2 部 15.5、16）。
  - L3 連不到 L4 時仍能啟動：需要 L4 的工具回 `SOURCE_UNAVAILABLE`，worker 每 5 秒重試，L4 恢復後自動接上（第 3 部 4.2、第 4 部 5.7）。
  - L3 server 與 worker 彼此獨立，只透過 L4 的 jobs 交換工作（第 3 部 4.2）。

## 0.4 跨層契約總表

### 0.4.1 L1 ↔ L2
REST 端點與 SSE 事件全部以**第 2 部第 13 節**為準；L1 的使用方式見第 1 部。

### 0.4.2 L2 ↔ L3：三個 MCP 端點

L3 Gateway 在同一個程序、同一個 port 開三個端點，**以端點決定能看到哪些工具**（不是權限控管，本版不驗證身分）。L2 只走 MCP；L3 另有 CLI 與選配的 REST adapter 給開發與管理使用，與 MCP 共用同一個應用層與 profile 設定（第 3 部 4.4）：

| 端點 | profile | 使用者 | 工具 | 數量 |
|---|---|---|---|---|
| `/mcp` | agent | L2 Tool Gateway，轉給 agent 使用 | `search`、`read`、`browse`、`index_status`、`db_query`、`code_symbol`、`code_overview`、`code_edit`、`memory_context` | 9 |
| `/state-mcp` | state | L2 程式本身（StateStore、Memory Bridge），**agent 看不到** | 12 個 `state_*`（第 3 部 7.6）、`memory_write`、`memory_list` | 14 |
| `/admin-mcp` | admin | 管理者（例如用 MCP Inspector 或 L3 CLI） | 以上全部，加上 `code_add_repo`、`docs_add`、`index_refresh`、`source_remove` | 27 |

L2 端在 `l2.yaml` 的設定（第 2 部 17）：

```yaml
mcp_servers:
  l3:
    transport: streamable_http
    url: http://127.0.0.1:8600/mcp
    trusted: true
    hidden_tools: [memory_write, memory_list, "state_*"]   # 第二道保護
    approval_required_tools: [code_edit]                    # 唯一會改外部來源的 L3 工具
state_store:
  type: l3_mcp
  url: http://127.0.0.1:8600/state-mcp
```

- **核准規則**：L3 的工具預設自動執行，唯一例外是 `code_edit`：`dry_run=false` 時會修改 repo 檔案，要走 L2 的核准流程（第 2 部 9.2），L1 的核准卡片會顯示完整參數，包含 `new_code`。`dry_run=true` 只產生 diff，不需核准。
- **記憶寫入**：只有 L2 的 Memory Bridge 寫記憶（`memory_write`），agent 只讀（`search(modules=["memory"])`、`memory_context`）。
- **使用者指示**：L2 以 `memory_write(scope="session:{id}", kind="event", metadata={source: "user", run_id, message_kind, ts})` 寫入，以 `memory_list(scope, metadata_filter={"source": "user"})` 讀回。L3 與 L4 保證 `source=user` 的事件不被清除（第 3 部 7.3、第 4 部 4.6）。

### 0.4.3 L3 ↔ L4：Storage Gateway HTTP API

- L3 只透過 `StorageClient` 存取資料（第 4 部 5.7）。`StorageClient` 的方法與 `StorageManager` 的方法同名、同參數（第 4 部第 4 節），底下呼叫 L4 Gateway 的 `POST /v1/call/{method}`。
- L3 不寫 SQL、不操作虛擬表、不開啟 `storage/` 下的任何檔案。
- 單一方法呼叫就是一個交易；需要多個寫入一起成功或一起失敗時，用 `batch`（第 4 部 5.4）。L3 worker 每索引完一個檔案，就以一次 `batch` 寫入 item、chunks、edges 與 AST。
- L3 的 state 模組每個工具都對應一個 L4 方法（第 3 部 7.6 的表格）。`state_commit` 對應 `commit_run_state`，它本身就是單一交易且冪等。
- bytes（checkpoint、修改前內容、上傳的檔案）與向量在 HTTP 上的編碼見第 4 部 5.3；L3 的 state 工具收到的 base64 可以直接轉交，不必解碼再編碼。
- 版本：L4 Gateway 的 `GET /v1/health` 回報 `api_version` 與 `embedding_dim`；L3 啟動時檢查主版本相同、`embedding_dim` 與 `server.yaml` 相同，不同就拒絕啟動。

### 0.4.4 識別碼共用

| 識別碼 | 由誰產生 | 在哪裡出現 |
|---|---|---|
| `session_id` | L4（`create_session`，UUID；L2 經 `state_session_create` 取得） | L1 畫面、L2 REST 路徑、L3 記憶 scope `session:{id}`、L4 `conversations.session_id`、`messages.session_id` |
| `run_id` | L4（`create_run`，UUID；L2 經 `state_run_create` 取得） | L1、L2 REST/SSE、L4 `runs` |
| `thread_id` | L2（每個 run 一個 LangGraph thread；切換 loop 時同一 run 換新 thread） | L4 `checkpoints.thread_id` |
| `checkpoint_id` | LangGraph（可排序的 UUIDv6） | L4 `checkpoints` |
| `seq` | L4（`commit_run_state` 時在交易內遞增） | SSE 的 `id`、`Last-Event-ID` |
| `commit_id` | L2（每次 `state_commit` 一個，重試時沿用） | L4 `state_commits`（冪等） |
| URI（`code://`、`doc://`、`db://`、`mem://`） | L3 | L2 的 Deep Research 引用、L1 顯示、L4 主鍵 |
| `edit_id` | L3（`code_edit`） | L2 工具結果、L4 `code_edits` |
| `request_id` | L3 應用層（每次工具呼叫一個） | L3 log；L3 呼叫 L4 時以 `X-Request-Id` 帶入，L4 log 同一個值 |

## 0.5 資料歸屬

| 資料 | 產生者 | 擁有者（誰能改） | L4 位置 | 保留 |
|---|---|---|---|---|
| session（標題、`title_source`） | L2 | L2（經 `/state-mcp`） | `conversations` | 本版不自動清除 |
| run（狀態、loop、用量、上限、待核准數） | L2 | L2 | `runs` | 同上 |
| SSE 事件 | L2 | L2（只附加） | `run_events` | 同上（待決，見第 5 部 5.2） |
| LangGraph checkpoint 與 pending writes | L2（LangGraph） | L2 | `checkpoints`、`checkpoint_writes` | 到 `state_thread_delete`（放棄 run 時） |
| 使用者指示 | L1 輸入 → L2 寫入 | L2 | `messages`（`metadata.source=user`） | **永久** |
| step 摘要、結果摘要 | L2 | L2 | `messages` | 整併後 30 天 |
| 長期記憶事實 | L3（由事件整併） | L3 | `memory_facts` + `items` + `chunks` | 不刪，只標失效 |
| code / docs / db 索引 | L3 worker | L3 | `items`、`chunks*`、`edges`、`contents`、`file_registry` | 隨來源更新 |
| 程式碼修改紀錄 | L3（`code_edit`） | L3 | `code_edits` | 30 天 |
| AST（必用） | L3 worker（索引）、L3 server（`code_edit` 後） | L3 | `file_asts` | 隨檔案更新；檔案登記刪除時一併刪除 |
| 索引工作 | L3 | L3 | `jobs` | 完成後保留紀錄 |
| 來源清單（以工具新增的 repo、文件集合） | L3 | L3 | JSON `sources` | 到 `source_remove` |
| 畫面設定 | L1 | L1 | 不在 L4（使用者設定資料夾） | — |
| L2 設定 | 使用者 | 使用者 | 不在 L4（`l2.yaml`） | — |
| L3、L4 設定 | 使用者 | 使用者 | 不在 L4 的資料庫（`server.yaml`、`storage.yaml`） | — |

L4 只保存資料，不決定資料的意義與保留規則：清除（`purge_messages`、`purge_code_edits`）由 L3 依上表呼叫。

## 0.6 端到端流程

### 0.6.1 建立任務到完成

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

### 0.6.2 agent 修改程式碼（需要核准）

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
    L3->>L4: batch：record_code_edit、save_ast、update_file_status、enqueue_job(priority 0)
    L3-->>L2: {edit_id, diff, reindex: queued}
    L2-->>L1: SSE approval.resolved、tool.finished
```

agent 不一定要先 `dry_run`；直接呼叫 `dry_run=false` 也會觸發核准。拒絕時檔案不變，agent 收到「使用者拒絕」的工具結果。repo 檔案已寫入、但寫 L4 失敗時，L3 以修改前內容還原檔案並回 `SOURCE_UNAVAILABLE`，確保「檔案改了就一定有 undo 紀錄」（第 3 部 7.2）。

### 0.6.3 重新打開舊 session

1. L1 `GET /sessions/{id}` → L2 `state_session_get` + `state_run_list(session_id)`。
2. L1 對每個 run `GET /runs/{id}/events` → L2 從記憶體快取或 `state_events_read` 補送。
3. L1 `GET /sessions/{id}/messages` → L2 `memory_list(scope="session:{id}", metadata_filter={"source":"user"})`。

## 0.7 故障時各層的行為

| 故障 | L4 | L3 | L2 | L1 |
|---|---|---|---|---|
| L4 寫入佇列滿或寫入逾時 | 回 `STORAGE_BUSY`（503）或 `TIMEOUT`（504）；讀取照常 | 工具回 `SOURCE_UNAVAILABLE` 或 `TIMEOUT`；worker 稍後重試 | 重試 `state_commit` 3 次，仍失敗 → `paused(state_unavailable)` | 顯示暫停原因 |
| L4 Gateway 停止 | — | 需要 L4 的工具回 `SOURCE_UNAVAILABLE`；`index_status` 顯示 L4 不可用；worker 停止領工作並每 5 秒重試 | 同上：state 寫入失敗 → `paused(state_unavailable)`；不接受新 run | 狀態列「L3 不可用」 |
| L3 server 停止 | 不受影響 | — | 知識工具回錯誤給 agent；state 寫入同上；不接受新 run（`503`） | 狀態列「L3 不可用」，停用「送出」 |
| L3 worker 停止 | 不受影響 | 索引停在舊狀態；`index_status` 顯示 job 堆積；檢索照常 | 不受影響 | 不受影響 |
| 公司某資料庫斷線 | — | 只有該 source 不可用 | agent 收到錯誤 | 時間軸顯示工具錯誤 |
| Ollama 停止 | — | 摘要 job 失敗重試；embedding 若由 Ollama 提供則檢索降級為只用 BM25【提案】 | 不受影響 | 不受影響 |
| L2 重啟 | — | — | 執行中的 run 改為 `paused(server_restart)` | 重連後顯示，按繼續 |
| L1 關閉 | — | — | 任務繼續執行 | 重開後從 L2 讀回 |

L2 看不到 L4：對 L2 而言，L4 停止和 L3 的 state 不可用是同一件事，`GET /health` 都回報 state 不可用。

---

# 第 1 部　L1 UI

- 範圍：L1（桌面 App、對 L2 的 REST/SSE 用戶端、所有畫面）。L2 的行為以第 2 部為準，本部只寫 L1 如何使用 L2 的介面。
- **L1 只連接 L2。【決定】** L1 不連 L3、L4、任何 MCP server 或資料庫。
- **L1 不啟動 L2，只連線。【決定】** L2 沒在跑時，L1 顯示「無法連線」並自動重試。
- 技術選型：**全部 Python**【決定】：Python 3.11+、**NiceGUI native 模式**（pywebview 視窗）【決定】、httpx（REST）、httpx-sse（SSE）、PyInstaller 打包

## 1. 目的與背景

L1 是使用者看到、操作的那一層：送出任務、看 agent 做到哪裡、核准外部工具、隨時停止、修改指示、切換 loop、繼續或放棄。L1 不做任何推理，畫面上的所有狀態都來自 L2。

### 1.1 在四層架構中的位置

```mermaid
flowchart LR
    subgraph L1 [L1: 桌面 App（NiceGUI native）]
        V[畫面：側欄、儀表板、對話] --> S[RunView 狀態]
        S --> V
        C[L2Client：REST] --> S
        E[EventStream：SSE] --> S
        V --> C
    end
    C -- REST 指令 --> L2[L2: Agent Loop\n127.0.0.1:8700]
    L2 -- SSE 事件 --> E
```

### 1.2 設計原則
- **以 L2 的狀態為準。【提案】** 按下停止後，畫面顯示「停止中…」，等 L2 推送 `run.status=paused` 才顯示「已暫停」。L1 不自己猜狀態。
- **事件處理與畫面分開。【提案】** 所有 SSE 事件先經過一個純函式 `reduce(RunView, Event) -> RunView`，畫面只讀 `RunView`。這樣可以在沒有畫面的情況下用錄好的事件測試。
- **關掉 App 不影響任務。** L1 只是用戶端；任務在 L2 繼續跑，重新打開 App 後從 L2 讀回狀態。

## 2. 目標 / 非目標 / 反目標

### 目標
- G1 使用者可以建立任務，並即時看到串流回答、計畫、進度、用量、工具呼叫、子 agent、評分。
- G2 使用者可以在任務執行中**停止、繼續、放棄、修改指示、切換 loop、調整上限**（對應第 2 部 G2）。
- G3 外部工具的核准請求一定看得到，且核准前會看到**工具名稱與完整參數**。
- G4 儀表板區塊可在設定中逐一開關。【決定】
- G5 介面可切換**繁體中文 / 英文**。【決定】
- G6 可在 **Windows 與 macOS** 上執行（與第 2 部 G6 一致）。
- G7 L2 斷線、重啟或 L3 不可用時，L1 不當機、不遺失事件，恢復後自動接上。

### 非目標（這一版不做）
- 啟動或關閉 L2、L3。【決定】
- 多使用者、登入。
- 直接瀏覽 L3 的知識內容（docs、code、memory）。
- 在 L1 編輯 `l2.yaml`（例如新增 MCP server、換模型）。
- 系統通知（視窗不在前景時的提醒）。核准只以對話中的卡片呈現。【決定】
- 多個視窗。

### 反目標（即使能動也算失敗）
- 畫面顯示「已暫停」，但 L2 其實還在執行。
- 核准卡片沒有顯示完整參數，或使用者核准了已經作廢的請求。
- SSE 重連後事件重複或遺漏（例如同一段回答出現兩次）。
- L1 直接連 L3、MCP server 或任何資料庫。
- L2 沒在跑時 App 開不起來或卡住。

## 3. 畫面總覽

儀表板為主的版面。【決定】

```
┌──────────────┬──────────────────────────────────────────────────────────┐
│ ＋ 新 session │  [狀態：執行中 ●]  loop: plan_execute   ⏸停止  ✎修改  … │ ← 控制列
│              ├───────────────────────────────┬──────────────────────────┤
│ ● 修 bug     │                               │ 計畫／進度               │
│ ⚠ 寫週報 (1) │  對話                          │ ▓▓▓▓▓░░░ 3 / 5           │
│ ⏸ 研究 X     │  使用者指示、串流回答、        ├──────────────────────────┤
│ ✓ 整理文件   │  思考過程（摺疊）、            │ 用量                     │
│              │  核准卡片                      │ 步數 42/100 token … 時間 │
│              │                               ├──────────────────────────┤
│              │                               │ 子 agent                 │
│              │                               ├──────────────────────────┤
│              │                               │ 評分／檢查               │
│              ├───────────────────────────────┴──────────────────────────┤
│              │ 工具呼叫時間軸                                           │
│              ├──────────────────────────────────────────────────────────┤
│ ⚙ 設定       │ [輸入框……………………………………]  [進階 ▾]  [送出]              │
└──────────────┴──────────────────────────────────────────────────────────┘
 狀態列：L2 已連線 · L3 ✓ · github ✓ · slack ✗
```

| 區域 | 內容 | 可在設定中關閉 |
|---|---|---|
| 左側欄 | session 清單與狀態（第 4 節）【決定】 | 否 |
| 控制列 | 狀態、loop、停止／繼續／放棄／切換 loop（第 6 節） | 否 |
| 對話 | 指示、回答、思考過程、核准卡片（第 7、8 節） | 否（核准卡片在這裡，關掉就看不到核准）【提案】 |
| 計畫／進度 | 第 9.1 節 | 是【決定】 |
| 用量 | 第 9.2 節 | 是【決定】 |
| 子 agent | 第 9.3 節 | 是【決定】 |
| 評分／檢查 | 第 9.4 節 | 是【決定】 |
| 工具呼叫時間軸 | 第 9.5 節 | 是【決定】 |
| 輸入區 | 輸入框與進階選項（第 5 節） | 否 |
| 狀態列 | L2 連線、各 MCP server 狀態（第 11 節） | 否 |

- 預設所有區塊都打開。【提案】
- 被關掉的區塊在版面中直接移除，其他區塊補位。
- 只有一個區塊時不顯示空白欄。
- 視窗寬度小於 1100px 時，右側面板改放到對話下方。【提案】

## 4. 左側欄：Session 清單

【決定：左側欄清單】

- 資料來源：App 啟動時先呼叫 `GET /sessions` 取得清單，之後常駐連線全域串流 `GET /events`，收到 `session.updated` 就更新該列。全域串流斷線時改為**每 5 秒輪詢** `GET /sessions`，重新連上後停止輪詢。【提案】
- 目前開著的 session 另外用該 run 的 SSE 即時更新內容。
- 每一列顯示：標題、狀態圖示、最後更新時間。
- 狀態圖示（取該 session 最新 run 的狀態）：

| 圖示 | 狀態 |
|---|---|
| ● 藍 | `queued` / `running` / `pausing` |
| ⚠ 橘，附數字 | 有待核准請求（數字為 `pending_approvals`，含子 agent） |
| ⏸ 灰 | `paused`（滑鼠移上去顯示 `pause_reason`） |
| ✓ 綠 | `completed` |
| ✕ 紅 | `failed` |
| — | `aborted`，或還沒有 run |

- **待核准的 session 排在最上面**【提案】，其他依最後更新時間排序。
- 標題：由 L2 在第一個 run 建立後用 LLM 產生，L1 收到 `session.updated` 後顯示；產生前暫時顯示「新對話」。【提案】
- 改名：在清單上按右鍵 →「重新命名」，呼叫 `PATCH /sessions/{id} {title}`。改過名的 session，L2 不會再自動覆寫。
- 「＋ 新 session」：呼叫 `POST /sessions`，切換到空白的 session。

## 5. 輸入區與建立任務

### 5.1 輸入框依 run 狀態而變【提案】

同一個輸入框，送出時做的事依目前 run 的狀態決定，按鈕文字也跟著變：

| 目前 run 狀態 | 按鈕 | 送出時呼叫 |
|---|---|---|
| 沒有 run、`completed`、`failed`、`aborted` | 送出 | `POST /sessions/{id}/runs`（新任務） |
| `running`、`awaiting_approval` | 修改指示 | `POST /runs/{id}/edit` |
| `paused` | 修改並繼續 | `POST /runs/{id}/resume`（`edit_prompt`） |
| `queued`、`pausing` | （停用） | — |

- `Enter` 送出，`Shift+Enter` 換行。
- L2 回 `409`（這個 session 已有作用中的 run）時，顯示「上一個任務還沒結束」。
- L2 回 `503`（L3 的 state 不可用）時，顯示「目前無法建立任務：L3 不可用」，輸入內容保留不清除。

### 5.2 進階選項

所有選項都收在「進階 ▾」裡，預設收起，只看到輸入框。【決定】

| 選項 | 內容 | 預設 |
|---|---|---|
| loop【決定】 | 下拉選單：`auto`、`react`、`plan_execute`，以及 `GET /loops` 回傳的每個 `graph:<id>`（顯示 description） | `auto` |
| 本次上限【決定】 | `max_steps`、`max_tokens`、`max_minutes` 三個數字欄位 | 留空 = 用 L2 預設 |
| Graph 參數【決定】 | 選了 `graph:*` 才出現。依 `GET /loops` 的 `args_schema`（JSON Schema）產生表單：字串 → 文字框（長文字用多行）、數字 → 數字欄位、布林 → 開關、列舉 → 下拉，欄位名稱與說明取自 `title`、`description`。`args_schema` 為 `null` 時改為 JSON 文字框 | 預填 `args_defaults` |

- 建立 run 時 L2 回 `422`（Graph 參數不合法），在對應欄位下方顯示錯誤，輸入內容保留。
- 進階選項的值在同一個 session 內記住，下次送出沿用；可在設定中改預設值。【提案】
- `GET /loops` 在 App 啟動與重新連上 L2 時讀取一次。

## 6. 控制列：停止、繼續、放棄、切換 loop

| 按鈕 | 出現時機 | 動作 |
|---|---|---|
| ⏸ 停止 | `running`、`awaiting_approval`、`queued` | `POST /runs/{id}/stop`；按鈕立刻變成「停止中…」並停用，等 `run.status=paused` |
| ▶ 繼續 | `paused` | 直接 `POST /runs/{id}/resume` |
| ▶ 繼續…（下拉） | `paused` | 開「繼續」對話框（6.1） |
| ✕ 放棄 | `paused` | 確認對話框後 `POST /runs/{id}/abort` |

- 控制列也顯示：目前狀態、目前 loop（`loop_history` 有切換紀錄時可展開）、`pause_reason` 的說明文字。
- `pause_reason` 的說明【提案】：

| pause_reason | 顯示 | 建議動作 |
|---|---|---|
| `user_stop` | 你停止了這個任務 | 繼續／放棄 |
| `limit_steps` / `limit_tokens` / `limit_time` | 已達步數／token／時間上限 | 開「繼續」對話框並把該上限欄位標出來 |
| `server_restart` | L2 重新啟動過 | 繼續 |
| `llm_error` | LLM 呼叫失敗 | 檢查 L2 的模型設定後繼續 |
| `state_unavailable` | L3 暫時不可用 | 等 L3 恢復後繼續 |
| `edit_pending` | 正在套用你的修改 | （會自動繼續，不顯示按鈕） |

### 6.1 「繼續」對話框
- 欄位：修改指示（選填）、換 loop（選填）、新的上限（預填目前上限）。
- 送出 `POST /runs/{id}/resume {edit_prompt?, loop?, limits?}`。
- 換 loop 時提示：「會以交接摘要在新的 loop 中繼續，已完成的工作不會重做。」

### 6.2 Router 選完 loop 時
- 收到 `loop.selected` 時，在對話中顯示一行：「自動選擇：Plan-and-Execute（理由：…）」，旁邊有「改用其他 loop」。
- 按下後：先停止，暫停後開「繼續」對話框並預選 loop 欄位。【提案】L2 不另設換 loop 的端點；停止時若還沒做任何一步（例如仍在 `queued`），L2 不產生交接摘要，直接以新 loop 開始；若已做完一步，則以交接摘要接續。

## 7. 對話區

| 內容 | 來源事件 | 呈現 |
|---|---|---|
| 使用者指示 | 送出時本地加入；重新打開 session 時從 `GET /sessions/{id}/messages` 讀回（`message_kind=task`） | 右側氣泡 |
| 修改指示 | 送出時本地加入；讀回時為 `message_kind=edit` 或 `resume` | 右側氣泡，標「修改指示」 |
| 回答 | `llm.token`、`run.result` | 左側，**Markdown** 呈現，含程式碼上色、表格、Mermaid |
| 思考過程 | `llm.thinking` | **預設摺疊**，顯示「思考中…」，可點開看全文【決定】；設定中可改為預設展開或不顯示 |
| 核准卡片 | `approval.requested` / `approval.resolved` | 第 8 節 |
| 系統訊息 | `loop.selected`、`context.compacted`、`limit.reached`、`run.status`（failed 附錯誤訊息與節點名稱） | 置中的灰色小字 |

- 串流時每 50 ms 合併一次 token 再更新畫面，避免卡頓。【提案】
- 收到 `memory.error` 且 `user_message_lost=true` 時，在該則指示旁標示「未存進 L3，下次打開可能看不到」。【提案】
- Deep Research 報告裡的 L3 URI（如 `code://billing/src/invoice.py#Invoice.total`）以等寬字顯示，點一下複製。L1 不連 L3，所以不能開啟。
- 預設只顯示主 run 的回答；在子 agent 面板點選某個子 run 時，對話區切換成該子 run 的內容，上方顯示「正在看：子 agent X ← 回主任務」。【提案】

## 8. 核准卡片

【決定：對話中的卡片】

```
┌─ 需要核准 ───────────────────────────────────────────┐
│ github.create_issue          來自：子 agent「查 bug」 │
│ ┌──────────────────────────────────────────────────┐ │
│ │ { "repo": "me/billing",                          │ │
│ │   "title": "Invoice total rounding",             │ │
│ │   "body": "…" }                    [展開全部]    │ │
│ └──────────────────────────────────────────────────┘ │
│ 理由（選填）：[____________________]                  │
│                          [ 拒絕 ]   [ 核准 ]          │
└──────────────────────────────────────────────────────┘
```

- 顯示：工具全名（含 server 前綴）、**完整參數**（JSON 排版；超過 20 行時預設收合，但一定可以展開全部）、發起的 run（主任務或哪個子 agent）。
- 按「核准」或「拒絕」後，呼叫 `POST /runs/{id}/approvals/{approval_id}`，按鈕停用，等 `approval.resolved` 後卡片改成「已核准」或「已拒絕：理由」。
- 收到 `approval.resolved` 且 `decision=void`（例如在等待時按了停止），卡片顯示「已作廢」，按鈕移除。之後繼續時，若 agent 仍要呼叫該工具，會出現一張新的卡片。
- L2 回 `409`（`reason=void` 顯示「已作廢」、`already_resolved` 顯示「已處理」）或 `404` 時，卡片更新狀態，不重送。
- 有待核准的卡片時：對話區上方出現「有 N 個待核准 ↓」，點一下捲到第一張；左側欄該 session 顯示 ⚠。【提案】
- 鍵盤：卡片有焦點時，`A` 核准、`R` 拒絕。【提案】

## 9. 儀表板區塊

### 9.1 計畫／進度
- `progress` 事件 `mode=plan` 時：進度條 `current / total` 加上 `label`。
- `mode=activity` 時：顯示「第 N 輪：呼叫 l3.search」這類文字，沒有進度條。
- 收到 `plan.updated` 時列出計畫每一步，標示已完成、進行中、未開始；總步數改變時閃一下提示「計畫已更新」。
- Deep Research 的子問題、Reflexion 的「第 k / max_attempts 次嘗試」、Evaluator-Optimizer 的「第 k / max_rounds 輪」都在這裡顯示（來自 `progress` 的 `label`）。

### 9.2 用量
- 三條進度條：步數、token、時間，各自顯示「已用 / 上限」，來源 `usage.updated`。
- 超過 80% 變橘色，達上限變紅色。【提案】
- 收到 `limit.reached` 時，對應的那條閃紅，控制列出現「提高上限並繼續」。

### 9.3 子 agent
- 樹狀清單：主 run 底下列出每個子 run（`subagent.spawned`），顯示任務、loop、狀態、用量。
- `subagent.finished` 後可展開看 `handoff_summary`。
- 點選子 run：對話區與工具時間軸切換成只看該子 run（第 7 節）。

### 9.4 評分／檢查
- 來源：`evaluation` 事件。
- Evaluator-Optimizer：折線圖，橫軸為輪次，每條評分標準一條線，標出過關門檻（預設 4 分）；下方列出評分標準與最新的修改建議。
- Reflexion：列出成功條件，以及每次嘗試是否通過與 critique 摘要。
- 沒有 `evaluation` 事件的 run，這個區塊顯示「這個 loop 沒有評分」並自動縮到最小。【提案】

### 9.5 工具呼叫時間軸
- 每一列：時間、run（主／子）、工具名稱、狀態（執行中／完成／錯誤／等待核准／已拒絕）、耗時。
- 點開可看參數摘要與結果摘要（來自 `tool.started` / `tool.finished` / `tool.error`）。
- 篩選：全部／只看外部工具／只看錯誤／指定 run。
- 也在這裡顯示 `context.compacted`（壓縮前後 token 數）與 `memory.error`。

## 10. 事件處理

### 10.1 SSE 連線
- 打開一個 session 時，對它最新的 run 開 `GET /runs/{id}/events`。子 run 的事件也在同一條串流裡（第 2 部 13.2）。
- 換到別的 session 時關掉舊串流。
- 斷線：1、2、4、8 秒…最多 30 秒退避重連，帶 `Last-Event-ID` = 最後收到的 `seq`。【提案】
- **依 `seq` 去重**：每個 run 記錄最後處理的 `seq`，`seq` ≤ 已處理的事件直接丟掉。
- `llm.token`、`llm.thinking` 依 `step_id` 歸組。`final=false` 的即時片段不保存在 L2；重連後 L2 補送 `final=true` 的完整文字，L1 以它**取代**該 step 已收到的片段，不疊加。
- 全域串流 `GET /events`：App 開著時常駐連線，只處理 `session.updated`。它沒有 `seq`，重連時 L2 會先送一次所有 session 的快照，所以不帶 `Last-Event-ID`。

### 10.2 打開舊的 session
1. `GET /sessions/{id}` 取得 run 清單。
2. 每個舊 run 以 `GET /runs/{id}/events`（從頭）讀回事件建立對話歷史；已結束的 run 讀完就關閉串流。
3. 呼叫 `GET /sessions/{id}/messages` 取得使用者指示，依 `run_id` 與 `ts` 插入對話中。回 `503`（L3 不可用）時，對話上方顯示「使用者指示暫時讀不到」，其他內容照常顯示。
4. 最新 run 若還在進行中，保持串流連線。

### 10.3 RunView（畫面狀態）
```python
@dataclass
class RunView:
    run_id: str
    parent_run_id: str | None
    status: str
    pause_reason: str | None
    loop: str
    loop_history: list[str]
    last_seq: int
    messages: list[ChatItem]          # 指示、回答、思考、系統訊息、核准卡片
    plan: list[PlanStep] | None
    progress: Progress | None
    usage: Usage | None
    tools: list[ToolCall]
    approvals: dict[str, Approval]    # approval_id → 狀態
    evaluations: list[Evaluation]
    children: dict[str, "RunView"]

def reduce(view: RunView, event: Event) -> RunView: ...   # 純函式，不碰畫面、不碰網路
```

## 11. 連線與錯誤處理

| 狀況 | 處理 |
|---|---|
| App 啟動時連不到 L2 | 主畫面顯示「無法連線到 L2（http://127.0.0.1:8700）」與「重試」，背景每 5 秒重試【提案】；App 不卡住 |
| 執行中 L2 斷線 | 狀態列變紅，SSE 退避重連；按鈕停用，輸入內容保留 |
| 全域串流 `GET /events` 斷線 | 左側欄改為每 5 秒輪詢 `GET /sessions`，退避重連成功後停止輪詢 |
| L2 重新啟動 | 重連後 run 會是 `paused(server_restart)`，依第 6 節顯示 |
| `GET /health` 回報 state 不可用 | 狀態列顯示「L3 不可用」，停用「送出」新任務 |
| MCP server 斷線 | 狀態列該 server 顯示 ✗；工具錯誤照常顯示在時間軸 |
| REST 失敗（5xx、逾時） | 右下角提示錯誤，不自動重送會改變狀態的指令（停止、核准等）；由使用者再按一次 |
| 事件格式不認得（未知 `type`） | 記錄到 log，畫面忽略，不中斷串流 |

- 狀態列每 10 秒呼叫 `GET /health`。【提案】

## 12. 設定

設定存在使用者設定資料夾（Windows：`%APPDATA%\agent-ui\settings.json`；macOS：`~/Library/Application Support/agent-ui/settings.json`），以 `platformdirs` 取得路徑。【提案】

```json
{
  "l2_url": "http://127.0.0.1:8700",
  "language": "zh-TW",
  "theme": "system",
  "panels": {
    "plan": true,
    "usage": true,
    "subagents": true,
    "evaluation": true,
    "tools": true
  },
  "thinking": "collapsed",
  "new_run_defaults": {
    "loop": "auto",
    "limits": null,
    "graph_args": {}
  },
  "session_poll_seconds": 5,
  "health_poll_seconds": 10
}
```

| 設定 | 說明 |
|---|---|
| `l2_url` | L2 位址 |
| `language` | `zh-TW` / `en`【決定】，切換後立即生效 |
| `theme` | `system` / `light` / `dark`【提案】 |
| `panels` | 各儀表板區塊開關【決定】 |
| `thinking` | `collapsed`（預設）/ `expanded` / `hidden`【決定預設摺疊】 |
| `new_run_defaults` | 進階選項的預設值 |

- 設定畫面從左側欄底部的「⚙ 設定」打開。

### 12.1 多語系
- 所有畫面文字放在 `i18n/zh-TW.json` 與 `i18n/en.json`，程式中只用 key。
- L2 推送的內容（回答、計畫標題、Router 理由、錯誤訊息）原樣顯示，不翻譯。
- `pause_reason`、狀態名稱、事件類型這類固定值在 L1 端翻譯。

## 13. 打包與執行

- 開發：`python -m agentui`，以 `ui.run(native=True, reload=False)` 開啟視窗。
- 打包：PyInstaller（`nicegui-pack`），Windows 與 macOS 各打包一次。【提案】
- Windows 需要 Microsoft Edge WebView2（Windows 10/11 通常已內建），安裝說明要註明。
- macOS 使用系統的 WKWebView，未簽署的 App 第一次開啟需在「系統設定 → 隱私權與安全性」允許。
- 關閉視窗只關閉 L1，L2 的任務繼續執行。

## 14. 專案結構【提案】

```
agent-ui/
├─ pyproject.toml
├─ src/agentui/
│  ├─ __main__.py        # ui.run(native=True)
│  ├─ client/
│  │  ├─ rest.py         # L2Client：所有 REST 端點
│  │  └─ sse.py          # EventStream：連線、重連、Last-Event-ID
│  ├─ state/
│  │  ├─ models.py       # RunView、Event 等資料結構
│  │  └─ reducer.py      # reduce(view, event)
│  ├─ views/
│  │  ├─ layout.py       # 整體版面、依設定排區塊
│  │  ├─ sidebar.py
│  │  ├─ controls.py     # 控制列
│  │  ├─ composer.py     # 輸入框與進階選項
│  │  └─ dialogs.py      # 繼續、放棄、設定
│  ├─ panels/
│  │  ├─ conversation.py # 含核准卡片
│  │  ├─ plan.py
│  │  ├─ usage.py
│  │  ├─ subagents.py
│  │  ├─ evaluation.py
│  │  └─ tools.py
│  ├─ settings.py
│  └─ i18n/
│     ├─ zh-TW.json
│     └─ en.json
├─ dev/
│  └─ fake_l2.py         # 假的 L2：依腳本推送事件，L2 未完成前開發用
└─ tests/
   ├─ fixtures/          # 錄下的事件序列（ReAct、Plan、各 Graph、核准、重連）
   ├─ test_reducer.py
   └─ test_client.py     # 對 fake_l2 測 REST 與 SSE 重連
```

## 15. 驗收標準

1. **啟動**：L2 沒在跑時 App 能打開並顯示「無法連線」；L2 啟動後 10 秒內自動連上。
2. **建立任務**：送出後看到串流回答；選 `auto` 時顯示 Router 選的 loop 與理由。
3. **進階選項**：指定 loop、上限、Graph 參數後，`GET /runs/{id}` 的值與畫面輸入一致。
4. **停止**：在串流中、工具執行中、等待核准中按停止，畫面先顯示「停止中…」，L2 回報 `paused` 後才顯示「已暫停」。
5. **修改指示**：執行中送出修改後，對話中出現「修改指示」，任務自動繼續。
6. **繼續與切換 loop**：在「繼續」對話框換 loop、提高上限後繼續，控制列的 loop 與用量上限隨之更新。
7. **放棄**：確認後狀態變 `aborted`，輸入框變回「送出」。
8. **核准**：卡片顯示工具全名與完整參數；核准、拒絕都正確送出；子 agent 的請求標明來源；作廢的請求顯示「已作廢」且無法再按。
9. **儀表板**：五個區塊各自正確顯示對應事件；在設定中關掉任一區塊後立即消失，重開 App 後仍保持關閉。
10. **子 agent**：點選子 run 後，對話與時間軸只顯示該子 run 的內容，可以回到主任務。
11. **評分**：Evaluator-Optimizer 每輪分數出現在折線圖；Reflexion 每次嘗試的結果都列出。
12. **SSE 重連**：執行中中斷網路再恢復，回答不重複、事件不遺漏。
13. **L2 重啟**：執行中 kill L2 再啟動，畫面顯示 `paused(server_restart)`，按繼續後可以完成。
14. **L3 不可用**：狀態列顯示 L3 不可用，「送出」新任務停用；恢復後自動解除。
15. **舊 session**：關掉 App 再開，左側欄列出所有 session；打開舊 session 能看到完整對話歷史，**包含使用者的指示與修改指示**。
16. **語言**：切換英文後所有介面文字都變成英文（L2 產生的內容除外）。
17. **思考過程**：`llm.thinking` 預設摺疊；設定改為展開或不顯示後立即生效；重連後思考與回答都不重複。
18. **跨平台**：Windows 與 macOS 的打包版都通過 1–17、20–22。
19. **只連 L2**：L1 的設定與程式碼中只有 L2 的位址，沒有其他網路連線。
20. **Session 標題**：新 session 的第一個任務送出後，左側欄顯示 L2 產生的標題；右鍵改名後立即更新，之後不會被覆寫。
21. **Session 清單即時更新**：另一個 session 的 run 進入待核准時，左側欄在 1 秒內出現 ⚠；中斷全域串流後改為輪詢，狀態仍會更新。
22. **Graph 參數表單**：三個內建 Graph 都依 `args_schema` 產生表單並預填預設值；填入不合法的值時，對應欄位顯示 L2 回傳的錯誤。

## 16. 建議實作順序【提案】

1. `fake_l2.py` + `L2Client` + `EventStream`（含重連與去重）
2. `RunView` + `reducer` + 用錄好的事件寫測試
3. 版面骨架：左側欄、控制列、對話區、輸入框——先打通「建立 → 串流 → 停止 → 繼續」
4. 核准卡片
5. 計畫／進度、用量
6. 「繼續」對話框（修改指示、換 loop、上限）、放棄、`pause_reason` 說明
7. 工具呼叫時間軸、子 agent 面板
8. 進階選項（loop、上限、Graph 參數）
9. 評分面板
10. 設定畫面、區塊開關、多語系
11. 連線錯誤處理、狀態列
12. 對接真正的 L2；PyInstaller 打包 Windows 與 macOS

## 17. 留給實作者決定
- 顏色、字型、圖示的細節。
- Markdown 與程式碼上色使用 NiceGUI 內建元件或其他套件。
- log 的格式與存放位置。
- 測試框架與 CI 設定。

## 附錄 A：流程圖

### A.1 送出按鈕依狀態的行為

```mermaid
flowchart TD
  S["使用者按送出"] --> Q{"目前 run 狀態"}
  Q -- "沒有 run / completed / failed / aborted" --> N["POST /sessions/{id}/runs<br/>附進階選項"]
  N --> N1{"回應"}
  N1 -- 201 --> O["開 SSE 串流"]
  N1 -- 409 --> E1["顯示：上一個任務還沒結束"]
  N1 -- 503 --> E2["顯示：L3 不可用，保留輸入"]
  Q -- "running / awaiting_approval" --> ED["POST /runs/{id}/edit"]
  Q -- paused --> RS["POST /runs/{id}/resume<br/>edit_prompt"]
  Q -- "queued / pausing" --> X["按鈕停用"]
```

### A.2 事件處理

```mermaid
flowchart TD
  A["SSE 收到事件"] --> B{"seq ≤ 已處理的 seq？"}
  B -- 是 --> B1["丟掉"]
  B -- 否 --> C{"認得這個 type？"}
  C -- 否 --> C1["記 log，忽略"]
  C -- 是 --> D["reduce(RunView, event)"]
  D --> E["更新 last_seq"]
  E --> F["畫面依 RunView 重新繪製<br/>（串流文字每 50 ms 合併一次）"]
  G["SSE 斷線"] --> H["退避重連<br/>帶 Last-Event-ID"]
  H --> A
```

### A.3 停止與繼續

```mermaid
flowchart TD
  R["running"] --> S["按停止"]
  S --> S1["POST /stop<br/>按鈕：停止中…（停用）"]
  S1 --> W{"收到 run.status"}
  W -- paused --> P["顯示已暫停與 pause_reason<br/>出現 繼續 / 繼續… / 放棄"]
  P --> C1["繼續"] --> RS["POST /resume"]
  P --> C2["繼續…"] --> D["對話框：修改指示、換 loop、上限"] --> RS
  P --> C3["放棄"] --> CF{"確認？"}
  CF -- 是 --> AB["POST /abort → aborted"]
  RS --> R
```

---

# 第 2 部　L2 Agent Loop

- 範圍：L2（agent loop、對 L1 的 REST/SSE 介面、對 L3 與外部 MCP server 的工具呼叫、執行狀態的保存方式）。
- **L2 只連接 L1 與 L3。【決定】** L2 不連接 L4，也不直接連任何資料庫；需要保存的狀態一律透過 L3 的 MCP 工具存取。外部 MCP server 是工具來源，不算一層，L2 仍直接連線。【決定】
- 技術選型：Python 3.11+、LangGraph、FastAPI（REST + SSE）、MCP Python SDK（client）、LangSmith

## 1. 目的與背景

L2 是整個 agent 系統的「大腦」：接收 L1 的任務，選擇推理策略（loop），透過 MCP 呼叫 L3 的知識工具與外部工具，並把執行過程即時推送回 L1。

### 1.1 在四層架構中的位置

```mermaid
flowchart LR
    L1[L1: UI] -- REST 指令 --> L2
    L2 -- SSE 事件 --> L1
    subgraph L2 [L2: Agent Loop]
        API[API Server] --> RM[Run Manager]
        RM --> SURF[Agent Loop Surface]
        SURF --> P1[ReAct]
        SURF --> P2[Plan-and-Execute]
        SURF --> P3[Graph（Python 圖）]
        P1 & P2 & P3 --> TG[Tool Gateway]
    end
    TG -- MCP（知識工具） --> L3[L3: Agent Knowledge\nMCP server]
    TG -- MCP --> EXT[外部 MCP server\nGitHub / Slack ...]
    RM -- MCP（state 工具） --> L3
```

### 1.2 設計原則
- **全部模組化。【決定】** L2 對外只有兩個介面：L1 ↔ L2 用 REST + SSE；L2 ↔ L3 只走 MCP（知識工具、記憶寫入、狀態保存都是）。L2 內部以 `StateStore` 介面隔離狀態存放的實作。
- **L2 不知道 L4 存在。【決定】** L3 背後用什麼儲存，是 L3 的事。
- **所有 loop 都是可替換的 provider**，上層（Run Manager、API）只認識 Agent Loop Surface，不認識特定 loop。

## 2. 目標 / 非目標 / 反目標

### 目標
- G1 三種 loop（ReAct、Plan-and-Execute、Graph）共用同一個 Surface，新增 loop 不需改上層。
- G2 使用者可在任務執行中**停止、繼續、放棄、修改 prompt、切換 loop**。
- G3 使用者隨時看得到**任務進度**。
- G4 任務可以派出子 agent 平行處理。
- G5 所有會產生副作用的外部工具都需使用者核准。
- G6 可在 **Windows 與 macOS** 上執行。【決定】
- G7 所有執行預設接 **LangSmith tracing**。【決定】

### 非目標（這一版不做）
- 多使用者、驗證與權限（目前只在使用者自己的電腦上跑）。【決定】
- L2 自帶的檔案讀寫、shell、網路工具（動作一律透過外部 MCP server 提供）。【決定】
- 子 agent 再派子 agent（多層）。
- 讓 LLM 即時產生新的 Graph。

### 反目標（即使能動也算失敗）
- 使用者按了停止，agent 還在繼續呼叫外部工具。
- 外部工具沒經過核准就執行。
- 子 agent 的用量沒算進主任務上限，導致上限失效。
- L2 繞過 MCP 直接讀寫 L3 的資料，或直接連接 L4、任何資料庫或檔案儲存。
- agent 看得到或呼叫得到 L2 用來存狀態的 state 工具。
- 伺服器重啟後，執行到一半的任務遺失或被當成已完成。

## 3. 核心概念

| 概念 | 說明 |
|---|---|
| **Session** | 一個對話。可以有多個 run，但同一時間只有一個是作用中的。 |
| **Run** | 一次任務執行。對應一個 LangGraph thread。有自己的 loop、上限、用量與狀態。 |
| **Child run** | 子 agent 的執行，`parent_run_id` 指向主 run。 |
| **Step** | loop 中最小的可中斷單位：**一次 LLM 呼叫**，或**一次工具呼叫**（含等待核准）。 |
| **Step boundary** | 兩個 step 之間。停止、修改 prompt、上限檢查、切換 loop **都只在這裡生效**。【決定】 |
| **Checkpoint** | 每個 step boundary 由 LangGraph 寫入的狀態快照。 |
| **Event** | L2 推送給 L1 的事件，每個 run 內有遞增序號 `seq`。 |

### 3.1 Run 狀態機

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    running --> awaiting_approval : 呼叫外部工具
    awaiting_approval --> running : 核准 / 拒絕
    running --> pausing : 停止 / 修改 / 切換 loop / 超過上限
    pausing --> paused : 目前 step 結束
    paused --> running : 繼續（可附修改或新 loop）
    paused --> aborted : 放棄
    running --> completed
    running --> failed
    awaiting_approval --> pausing : 停止
    queued --> paused : 停止（還沒開始任何 step）
```

- 停止 = 暫停，不是取消；checkpoint 保留，可之後繼續或放棄。【決定】
- `paused` 一律帶 `pause_reason`：`user_stop` / `limit_steps` / `limit_tokens` / `limit_time` / `server_restart` / `edit_pending` / `llm_error` / `state_unavailable`。
- 主 run 進入 `pausing` 時，所有作用中的子 run 一起進入 `pausing`。【決定】
- `queued` 的 run 被停止時，因為還沒開始任何 step，直接變成 `paused(user_stop)`，不經過 `pausing`。【決定】

## 4. 元件

| 元件 | 職責 |
|---|---|
| API Server | FastAPI：REST 端點與 SSE 串流（第 13 節） |
| Run Manager | 建立、排程、暫停、繼續 run；管理並行數；重啟復原 |
| Router | 自動挑選 loop（第 6 節） |
| Agent Loop Surface | 所有 loop provider 的共同介面（第 5 節） |
| Loop Providers | ReAct、Plan-and-Execute、Graph registry（第 7 節） |
| Tool Gateway | MCP client 管理、工具清單、核准流程、結果截斷（第 9 節） |
| Memory Bridge | 自動透過 MCP 讀寫 L3 記憶（第 10 節） |
| Context Manager | 監控 context 長度並壓縮（第 11 節） |
| Budget Guard | 步數、token、時間上限（第 12 節） |
| Event Bus | 產生事件、編序號、保存、推送 SSE |
| StateStore | L2 對狀態存放的唯一介面，正式實作透過 L3 的 state MCP 工具（第 15 節） |
| LLM Provider | OpenAI 相容介面，雲端/本地可切換（第 14 節） |

L2 整體流程、Step 流程、中途介入與子 agent 的流程圖見附錄 A.1–A.4。

## 5. Agent Loop Surface

所有 loop 都實作成 LangGraph 圖，並透過下列介面讓上層使用。【決定：全部用 LangGraph】

```python
class LoopProvider(Protocol):
    name: str                      # "react" / "plan_execute" / "graph:<id>"
    description: str               # 給 Router 看的用途說明
    supports_plan: bool            # 是否能回報「第 i/n 步」

    def build(self, ctx: LoopContext) -> CompiledStateGraph: ...
    def progress(self, state: AgentState) -> Progress: ...
    def handoff_summary(self, state: AgentState) -> str: ...   # 切換 loop 時交接用
```

```python
class LoopContext:
    run_id: str
    llm: LLMProvider
    tools: list[ToolSpec]          # Tool Gateway 已過濾好的工具
    hooks: StepHooks               # 由 Surface 注入，provider 不可略過

class StepHooks:
    async def before_step(self, state) -> None   # 檢查停止旗標、上限；需要時丟出 PauseRequested
    async def after_step(self, state, usage) -> None  # 累計用量、發事件、寫記憶事件
```

### 5.1 共用狀態 `AgentState`（所有 provider 的最小共同欄位）

| 欄位 | 說明 |
|---|---|
| `messages` | 對話與工具訊息（LangGraph `add_messages`） |
| `summary` | Context Manager 壓縮後的舊內容摘要 |
| `plan` | `list[PlanStep] | None`（有計畫的 loop 才有） |
| `scratch` | provider 自用欄位（JSON） |
| `children` | 子 run 的 id 與狀態 |

### 5.2 Surface 對 provider 的硬性規定
- 每個 LLM 呼叫節點、工具呼叫節點都必須包在 `before_step` / `after_step` 之間。Surface 提供 `@step` decorator 自動包裝；**Graph 開發者只要用 decorator 就自動符合**。
- provider 不得自行建立 MCP 連線或 LLM client，只能用 `LoopContext` 給的。
- provider 不得直接寫儲存，狀態只能放在 `AgentState`（由 checkpoint 保存）。

## 6. Router（自動選 loop）

自動選，使用者可以指定。【決定】

- 使用者在建立 run 時傳 `loop`（`auto` / `react` / `plan_execute` / `graph:<id>`），預設 `auto`。
- `auto` 時以一次輕量 LLM 呼叫判斷，輸入 = 任務文字 + 所有 provider 的 `name` 與 `description`，輸出為 JSON `{loop, reason}`。
- 判斷原則【提案】：
  - 符合某個 Graph 的適用條件 → 該 Graph（內建 Graph 的適用條件見 7.4）
  - 需要 3 個以上明確階段、或使用者要求先規劃 → Plan-and-Execute
  - 其他 → ReAct
- Router 偏向保守：只有在任務**明確**符合內建 Graph 的條件時才選它們，因為這三個 Graph 的 token 用量都比 ReAct 高。【提案】
- Router 失敗或輸出不合法 → 退回 ReAct。
- 選擇結果與理由以 `loop.selected` 事件推送給 L1。使用者要換 loop 時，先停止，再以 `resume` 帶 `loop` 切換（13.4）；不另設換 loop 的端點。【決定】

## 7. Loop Providers

### 7.1 ReAct
流程圖見附錄 A.5。
- 節點：`agent`（LLM，原生 tool calling）→ `tools`（執行工具）→ 回到 `agent`，直到 LLM 不再呼叫工具。
- 進度：沒有計畫，顯示「第 N 輪」與目前動作（例如「呼叫 search」）。【決定】

### 7.2 Plan-and-Execute
流程圖見附錄 A.6。
- 節點：`planner`（產生 `plan`，每步含 `title`、`goal`）→ `executor`（每一步內部以 ReAct 子圖完成）→ `replanner`（依結果決定繼續、修改剩餘計畫或結束）。
- 進度：`已完成步數 / 計畫總步數`；replanner 改計畫時總數會變，以 `plan.updated` 事件通知。【決定】
- 計畫本身會推送給 L1 顯示。

### 7.3 Graph（Python 寫的 LangGraph 圖）【決定】
流程圖見附錄 A.7。
- 開發者在 `graphs/` 目錄下以 Python 定義圖，並用 decorator 註冊：

```python
@register_graph(
    id="code_review",
    description="審查指定 repo 的變更並產出報告",
    when_to_use="使用者要求 review 程式碼或 PR",
    total_steps=4,             # 選填；有的話進度顯示 i/n
    args_model=CodeReviewArgs, # 選填；Pydantic model，定義 graph_args 的欄位、型別、預設值與說明
)
def build(ctx: LoopContext) -> CompiledStateGraph: ...
```

- 每個節點必須用 `@step`（見 5.2）。啟動時檢查，沒有包裝的節點拒絕註冊。
- **Graph 參數格式。【決定】** `GET /loops` 對每個 Graph 回傳 `{name, description, when_to_use, args_schema, args_defaults}`：`args_schema` 由 `args_model` 轉成 JSON Schema（含每個欄位的 `title`、`description`，供 L1 產生表單），`args_defaults` 已套用 `l2.yaml` 的 `graphs` 設定。沒有 `args_model` 的 Graph，`args_schema` 為 `null`。
- 建立 run 時，`graph_args` 依 `args_model` 驗證，不合法回 `422` 並附欄位錯誤。
- 進度：有 `total_steps` 的用步數，沒有的顯示目前節點名稱。Graph 也可以自行實作 `progress()` 覆寫預設行為（內建 Graph 都這樣做）。

### 7.4 內建 Graph 範例【決定】

L2 隨附三個 Graph，放在 `graphs/builtin/`，與使用者自訂的 Graph 走同一套註冊機制（7.3）。它們同時是「怎麼寫 Graph」的參考實作。

| id | 一句話 | 適用 | 不適用 |
|---|---|---|---|
| `reflexion` | 做完先自我檢查，不合格就帶著反思重做 | 有明確成功條件的任務：查 bug 原因、回答需要精確的問題、需要驗證的資料查詢 | 開放式創作、沒有對錯的問題 |
| `evaluator_optimizer` | 一個產生、一個依評分標準打分，循環到過關 | 有品質標準的產出：報告、文件、說明文字、規格 | 需要大量工具呼叫的調查型任務 |
| `deep_research` | 拆成子問題，搜尋、閱讀、補缺，最後寫成附來源的報告 | 需要跨 code / docs / db / memory 蒐集資料的問題 | 一兩次查詢就能回答的問題 |

#### 7.4.1 Reflexion（`graph:reflexion`）

流程圖見附錄 A.8。

- **attempt**：以 ReAct 子圖執行任務。第 2 次以後，system prompt 附上所有前次的反思（`scratch.reflections`）。
- **self_check**：一次 LLM 呼叫，輸入為任務與本次結果，輸出 JSON `{pass: bool, critique: str}`。判斷依據是「任務的成功條件是否達成」；任務沒寫成功條件時，先由 LLM 推出 1–3 條並放進 `scratch.criteria`，以 `evaluation` 事件推給 L1。【提案】
- **reflect**：一次 LLM 呼叫，把 critique 轉成「下次要改什麼」的具體反思（≤ 150 tokens）。
- **上限**：`max_attempts` 預設 3【提案】。達上限仍未通過時，回傳**最後一次**結果，並在回答中註明未通過的原因。
- **外部工具不重放**【提案】：重做時，前次已核准並執行過的外部工具呼叫不會自動再執行；它們的結果以摘要形式留在 context 中，agent 若要再呼叫仍需重新核准。這是為了避免重做時重複產生副作用（例如重複開 issue）。
- **進度**：`第 k / max_attempts 次嘗試`，加上 ReAct 子圖目前的動作。

#### 7.4.2 Evaluator-Optimizer（`graph:evaluator_optimizer`）

流程圖見附錄 A.9。

- **rubric**：評分標準。建立 run 時可由使用者在 `graph_args.rubric` 提供；沒有提供時，由 LLM 依任務產生 3–5 條標準，以 `evaluation` 事件推給 L1 顯示。【提案】
- **generate**：產生初稿。可以呼叫工具蒐集資料（ReAct 子圖），但工具呼叫次數上限 10【提案】，避免變成調查型任務。
- **evaluate**：逐條評分（1–5 分）並給具體修改建議，輸出 JSON `{scores: {criterion: score}, feedback: [...], pass: bool}`。過關條件預設為「每一條 ≥ 4 分」【提案】，可設定。
- **評審模型可以分開設定**：`llm.evaluator`，預設沿用 `loop`。建議使用不同模型以降低自評偏誤。【提案】
- **revise**：依 feedback 修改上一版（不是從零重寫）。
- **上限**：`max_rounds` 預設 3【提案】。結束時回傳**總分最高**的版本，而不一定是最後一版，並附上最終分數。
- **進度**：`第 k / max_rounds 輪`，`evaluation` 事件帶每輪分數，L1 可顯示分數變化。

#### 7.4.3 Deep Research（`graph:deep_research`）

流程圖見附錄 A.10。

- **scope**：把問題拆成 2–6 個子問題【提案】，寫入 `AgentState.plan`，推送 `plan.updated`。使用者可以在這一步後暫停、修改子問題再繼續（沿用 13.3 的修改機制）。
- **search**：依子問題呼叫 L3 的 `search`，以 `modules` 指定 `docs`、`code`、`db`、`memory`（可一次多個）。設定檔若有提供網路搜尋的外部 MCP server，也可以使用（仍需核准）。
- **read**：對搜尋結果中最相關的項目取細節：`read`（文件、程式碼、DB 結構與查詢語法、記憶都用它）、`code_symbol`、`code_overview`、`db_query`。已讀過的 URI 記在 `scratch.visited`，不重複讀取。
- **gap_check**：一次 LLM 呼叫，判斷這個子問題是否已有足夠證據，輸出 `{answered: bool, missing: str, next_queries: [...]}`。每個子問題最多 3 輪【提案】，達上限就以現有資料作答並註明不足之處。
- **平行**：Deep Research 作為主 run 執行時，可以把子問題交給子 agent（ReAct）平行處理，同時最多 3 個（沿用第 8 節）。作為子 run 執行時，子 agent 不能再開子 agent，因此改為依序處理。【提案】
- **synthesize**：寫成 Markdown 報告，結構為「結論 → 各子問題的發現 → 不確定或資料不足之處」。**每個論點都要附上 L3 的 URI**（例如 `code://billing/src/invoice.py#Invoice.total`），報告末尾附來源清單。
- **引用檢查**【提案】：synthesize 之後，L2 以規則檢查報告中的每個 URI 都在 `scratch.visited` 裡，沒讀過的 URI 一律移除並在報告中標記「來源未驗證」。這個檢查不需要 LLM。
- **進度**：`子問題 i / n`，加上目前在 search、read 或 gap_check。

#### 7.4.4 三個 Graph 的共通規定
- 所有節點都用 `@step`，因此停止、修改 prompt、上限、核准的行為與其他 loop 完全相同。
- 所有自我檢查、評分、gap_check 的輸出都要求 JSON；解析失敗時視為「未通過／還缺資料」，並計入次數上限，避免卡住。【提案】
- 參數（`max_attempts`、`max_rounds`、子問題數等）可以在設定檔設定預設值，也可以在建立 run 時用 `graph_args` 覆寫。三個內建 Graph 都提供 `args_model`（見 7.3）。
- 這三個 Graph 消耗的 token 較多，仍受第 12 節上限控制。

## 8. 子 Agent

主 agent 與子 agent 都可以同時執行；同一任務內可以派出子 agent。【決定】

- 主 agent 多一個內建工具：
  ```
  spawn_subagent(task: str, loop: "auto"|"react"|"plan_execute"|"graph:<id>" = "auto",
                 tools: list[str] | None = None) -> {child_run_id}
  wait_subagents(child_run_ids: list[str]) -> list[{id, status, summary}]
  ```
- **子 agent 可以自己選 loop**（`auto` 時同樣經過 Router）。【決定】
- 限制：
  - 只有一層：子 agent 的工具清單中**沒有** `spawn_subagent`。【提案，已同意】
  - 工具必須是主 agent 工具的子集。
  - 每個主 run 同時最多 3 個子 run【提案】（可設定）。
  - 子 agent 只回傳摘要（`handoff_summary`，≤ 1,000 tokens）給主 agent，不回傳完整對話。
- **用量算在主任務上限內。**【提案，已同意】子 agent 另有自己的步數上限（預設為主 run 剩餘額度）。
- **核准冒泡**：子 agent 需要核准時，請求以主 run 的事件推給 L1；只有該子 agent 停住等候，其他照常。【提案，已同意】
- **修改 prompt 只作用在主 agent**：正在跑的子 agent 先做完目前 step 並暫停，由主 agent 在新指示下決定繼續、放棄或重派。【提案，已同意】

## 9. Tool Gateway

### 9.1 工具來源
| 來源 | 連線 | 核准 |
|---|---|---|
| L3 MCP server | Streamable HTTP 或 stdio | **自動**；唯一例外是 `code_edit` 在 `dry_run=false` 時會修改 repo 檔案，**需要使用者核准**（`approval_required_tools`，見 17） |
| 外部 MCP server（設定檔列出） | Streamable HTTP 或 stdio | **一律要使用者核准**【決定】 |
| L2 內建（`spawn_subagent`、`wait_subagents`） | — | 自動 |

- 工具名稱一律加上 server 前綴，避免撞名：`l3.search`、`github.create_issue`。
- **L3 的 `memory_write` 不開放給 agent。** 記憶寫入全部由 L2 自動處理（第 10 節）。agent 以 `search(modules=["memory"])` 與 `memory_context` 讀取記憶。L3 把 `memory_write`、`memory_list` 放在 state 端點，agent 用的 `/mcp` 端點本來就看不到。
- stdio 型 MCP server 的啟動指令可依作業系統分開設定（`command_windows` / `command_macos`），以符合 G6。

### 9.2 核准流程
1. agent 呼叫外部工具 → run 進入 `awaiting_approval`，發 `approval.requested`（含工具名稱、完整參數、發起的 run）。
2. 使用者透過 `POST /runs/{id}/approvals/{approval_id}` 回覆 `approve` / `reject`（可附理由）。請求已作廢或已處理過時回 `409 {reason: "void" | "already_resolved"}`；找不到 `approval_id` 回 `404`。【決定】
3. 拒絕時，工具不執行，回給 agent 一則工具結果：「使用者拒絕：{理由}」，由 agent 自行改變做法。
4. 等待核准期間不計入時間上限【提案】；使用者在等待時按停止 → 該核准作廢，發 `approval.resolved(decision=void, by=system)`，run 暫停。【決定】之後繼續時，agent 若仍要呼叫該工具，會產生新的核准請求。

### 9.3 結果處理
- 單次工具結果超過 `tool_result_max_tokens`（預設 4,000）時截斷，並在結尾附註已截斷。
- MCP server 斷線：回傳錯誤結果給 agent，並發 `tool.error` 事件；Gateway 背景重連（指數退避），不讓 run 直接失敗。

## 10. 記憶（全部透過 MCP，自動處理）

全部由 L2 自動處理，且只透過 L3 的 MCP 工具。【決定】

| 時機 | L2 的動作 |
|---|---|
| run 開始（session 的第一個 run） | 呼叫 `memory_context(session_id, user_id, project)`，結果放進 system prompt |
| 使用者送出任務、修改 prompt、繼續時附修改 | `memory_write(scope="session:{id}", kind="event", content=使用者指示, metadata={source: "user", run_id, message_kind, ts})`（見 10.1） |
| 每個 step 結束 | `memory_write(kind="event")`，內容為決策或工具結果的摘要（≤ 200 tokens，【提案】以規則產生，不額外呼叫 LLM） |
| run 結束 | `memory_write(kind="event")`，內容為最終結果摘要 |

- 長期事實的萃取與整併由 L3 負責（依 第 3 部 7.3 的觸發條件），L2 不做。
- 記憶寫入為**非同步、盡力而為**：失敗只記錄 log 並發 `memory.error` 事件，不阻擋 run。
- 寫入走背景佇列，不佔用 step 時間，也不計入步數。

### 10.1 使用者指示的記錄與讀回【決定：放在 L3 的記憶】

L1 重新打開舊 session 時，需要看到使用者當初下過的指示。這些指示**只記錄在 L3 的記憶**，不另外寫入 state 事件。

- 寫入時機：建立任務（`message_kind=task`）、修改指示（`edit`）、`resume` 附 `edit_prompt`（`resume`）。
- 寫入內容：`memory_write(scope="session:{id}", kind="event", content=指示原文, metadata={source: "user", run_id, message_kind, ts})`。指示原文完整保存，不摘要。
- **重試。【提案】** 一般記憶寫入失敗只記錄；使用者指示因為要給 L1 顯示，失敗時在背景重試 3 次（指數退避），仍失敗發 `memory.error`（`data.user_message_lost=true`）。重試不阻擋 run。
- **讀回：** `GET /sessions/{id}/messages` → L2 呼叫 L3 的 `memory_list`（第 3 部 7.3），篩選 `metadata.source=user`，依 `ts` 排序，回傳 `[{run_id, message_kind, text, ts}]`。
- 寫入還在佇列中的指示，L2 也會從記憶體併入回傳結果（依 `run_id` + `ts` 去重），避免剛送出的指示暫時看不到。【提案】
- L3 不可用時，`GET /sessions/{id}/messages` 回 `503`。
- 保留：L3 與 L4 保證 `metadata.source=user` 的事件不被整併或清除（第 3 部 7.3、第 4 部 4.6）。

## 11. Context 管理

舊內容壓成摘要，保留最近幾輪。【決定】

- 每次 LLM 呼叫前估算 token。超過模型 context 上限的 70%【提案】時：
  1. 保留 system prompt、目前計畫、最近 6 輪【提案】訊息。
  2. 更舊的訊息與工具結果交給 summarizer LLM，併入 `AgentState.summary`。
  3. 從 `messages` 移除已摘要的訊息。原文仍保存在舊的 checkpoint 中，不會遺失。
- 壓縮本身算一個 step（會計入 token 用量），並發 `context.compacted` 事件。
- summarizer 預設使用與 loop 相同的模型（可另外設定）。

## 12. 上限（Budget Guard）

步數、token、時間三種上限都有，由使用者自己設定。【決定】

| 上限 | 計算範圍 | 預設（設定檔）【提案】 |
|---|---|---|
| `max_steps` | 主 run + 所有子 run 的 step 數 | 100 |
| `max_tokens` | 主 run + 所有子 run 的輸入 + 輸出 token | 2,000,000 |
| `max_minutes` | 實際執行時間（不含等待核准與暫停） | 30 |

- 使用者在建立 run 時可覆寫，也可以在暫停時修改後再繼續。
- 檢查點在 `before_step`。超過時 run 暫停（`pause_reason=limit_*`），發 `limit.reached` 事件，由使用者決定要提高上限繼續，或放棄。
- 用量即時推送（`usage.updated`），L1 可顯示「已用 / 上限」。

## 13. L1 介面：REST + SSE

指令走 REST，事件用 SSE 推送。【決定】

### 13.1 REST 端點

| 方法 | 路徑 | 說明 |
|---|---|---|
| POST | `/sessions` | 建立 session（標題由 L2 自動產生，見 13.1.1） |
| GET | `/sessions` | 列出 session，每筆附狀態摘要（見 13.1.1） |
| GET | `/sessions/{id}` | 取得 session 與其所有 run |
| PATCH | `/sessions/{id}` | 改標題：`{title}` |
| GET | `/sessions/{id}/messages` | 使用者在這個 session 下過的所有指示（從 L3 記憶讀回，見 10.1） |
| POST | `/sessions/{id}/runs` | 建立 run：`{prompt, loop?, limits?, graph_args?}` |
| GET | `/runs/{id}` | run 狀態、進度、用量、子 run |
| POST | `/runs/{id}/stop` | 停止（變成暫停；`queued` 直接變 `paused`） |
| POST | `/runs/{id}/resume` | 繼續：`{edit_prompt?, loop?, limits?}` |
| POST | `/runs/{id}/edit` | 執行中修改 prompt：等目前 step 結束後套用並繼續 |
| POST | `/runs/{id}/abort` | 放棄（只能對 paused） |
| POST | `/runs/{id}/approvals/{approval_id}` | `{decision: approve|reject, reason?}`；作廢或已處理回 `409`（見 9.2） |
| GET | `/runs/{id}/events` | **SSE 串流**（見 13.2） |
| GET | `/events` | **全域 SSE 串流**：所有 session 的狀態變化（見 13.2.1） |
| GET | `/loops` | 可用的 loop 與 Graph 清單；Graph 附 `args_schema`、`args_defaults`（見 7.3） |
| GET | `/health` | L2 狀態、各 MCP server 連線狀態 |

### 13.1.1 Session 標題與摘要
- **標題由 LLM 產生，使用者可改名。【決定】** session 的第一個 run 建立後，L2 在背景用 `llm.router` 的模型產生標題（≤ 20 字，語言跟隨使用者指示）。【提案】失敗時以第一則指示的前 30 字代替。
- 產生標題不計入 run 的上限。【提案】
- 標題存在 session 的 `meta`：`{title, title_source: "llm" | "fallback" | "user"}`。使用者以 `PATCH` 改名後 `title_source=user`，之後不再自動覆寫。
- 標題產生或修改後，發 `session.updated` 事件（13.2.1）。
- `GET /sessions` 每筆回傳：

```json
{
  "session_id": "...",
  "title": "...",
  "title_source": "llm",
  "created_at": "...",
  "updated_at": "...",
  "latest_run": {"run_id": "...", "status": "paused", "pause_reason": "user_stop", "loop": "react"},
  "pending_approvals": 2
}
```

- `latest_run` 沒有 run 時為 `null`；`pending_approvals` 含子 run 的待核准數量。依 `updated_at` 由新到舊排序。

### 13.2 SSE 事件

- 每個事件：`{seq, run_id, type, ts, data}`；`seq` 為 SSE 的 `id`。
- 斷線重連時，L1 送 `Last-Event-ID`，L2 從 StateStore 補送之後的事件。
- 子 run 的事件也出現在主 run 的串流中（`run_id` 為子 run 的 id）。

| type | data |
|---|---|
| `run.status` | 新狀態、`pause_reason` |
| `loop.selected` | loop 名稱、Router 理由 |
| `progress` | `{mode: "plan"|"activity", current, total?, label}` |
| `plan.updated` | 完整計畫 |
| `llm.token` | `{step_id, text, final}`：**最終回答**的串流片段。`final=false` 為即時片段；`final=true` 為該 step 的完整文字（見 15.4）【決定】 |
| `llm.thinking` | `{step_id, text, final}`：**思考過程**，格式同 `llm.token`。模型沒有提供思考過程時不會出現【決定】 |
| `session.updated` | session 的標題或狀態摘要改變（格式同 13.1.1 的一筆） |
| `tool.started` / `tool.finished` / `tool.error` | 工具名稱、參數摘要、結果摘要 |
| `approval.requested` | `{approval_id, run_id, tool, server, args}`：`run_id` 為發起的 run（可能是子 run），`tool` 為加上 server 前綴的全名，`args` 為**完整參數**，不截斷 |
| `approval.resolved` | `{approval_id, run_id, decision: approve|reject|void, reason?, by: user|system}`：`void` 表示請求已作廢（見 9.2） |
| `subagent.spawned` / `subagent.finished` | 子 run id、任務、loop、摘要 |
| `usage.updated` | 步數、token、時間的已用量與上限 |
| `limit.reached` | 哪一種上限 |
| `context.compacted` | 壓縮前後 token 數 |
| `evaluation` | 內建 Graph 的檢查結果：成功條件或評分標準、每輪分數或通過與否、critique 摘要 |
| `memory.error` | 記憶寫入失敗 |
| `run.result` | 最終回答 |

### 13.2.1 全域 SSE：`GET /events`【決定】
- 用途：讓 L1 的 session 清單即時更新，不必等輪詢。L1 仍可以用 `GET /sessions` 輪詢作為備援。
- 只推送 `session.updated`。觸發時機：任一 run 的狀態改變、待核准數量改變、標題改變、新建 session。
- 連線建立時，L2 先對每個 session 推送一次 `session.updated` 作為快照，之後只推送變化。【提案】
- 這個串流**不保存、不補送**：沒有 `seq`，也不支援 `Last-Event-ID`；重連後由快照取得最新狀態。【提案】

### 13.3 中途修改 prompt 的處理【決定】
1. `POST /runs/{id}/edit` → run 進入 `pausing`（`pause_reason=edit_pending`）。
2. 目前 step 做完後，Surface 在 checkpoint 上加入一則使用者訊息：「[使用者修改指示] {新內容}」。
3. 若修改的是最初的任務，另外更新 system prompt 中的任務描述，並把已完成的步驟保留在歷史中。
4. Plan-and-Execute 會強制先經過 `replanner`。
5. 自動繼續執行（不需要再按 resume）。

### 13.4 切換 loop
- 只能在 `paused` 時透過 `resume` 帶 `loop` 參數切換。
- 舊 loop 呼叫 `handoff_summary()` 產生交接摘要，新 loop 以「原始任務 + 交接摘要 + 最近訊息」開始新的 LangGraph thread；同一個 run id，`loop_history` 記錄切換紀錄。【提案】
- run 還沒完成任何 step 時（例如在 `queued` 或 Router 選完後立刻停止），不產生交接摘要，新 loop 直接從原始任務開始。【提案】

## 14. LLM Provider

可切換，預設雲端。【決定】

- 介面為 OpenAI 相容的 Chat Completions，必須支援 **tool calling** 與串流。
- 用途分開設定：`loop`（主要推理）、`router`（也用來產生 session 標題）、`summarizer`、`subagent`、`evaluator`。未設定的沿用 `loop`。
- 改成本地 Ollama 只需改設定檔的 `base_url` 與 `model`。文件需註明：7–14B 本地模型做多步工具呼叫時可靠度較低。
- API key 以環境變數注入。
- LLM 呼叫失敗：重試 3 次（指數退避），仍失敗則 run 暫停（`pause_reason=llm_error`），不直接 failed，讓使用者可以換模型後繼續。【提案】

## 15. 狀態存放：StateStore 介面與對 L3 的需求

L2 只連接 L1 與 L3，因此 L2 的執行狀態**透過 L3 提供的 state MCP 工具**存取。【決定】L2 內部只依賴 `StateStore` 介面，正式實作是 `L3McpStateStore`；L3 背後如何保存（實際上存進 L4），L2 不需要知道。

### 15.1 StateStore 介面（L2 內部）

```python
class StateStore(Protocol):
    # session / run
    async def create_session(self, meta) -> str: ...
    async def get_session(self, session_id) -> SessionRecord | None: ...
    async def list_sessions(self) -> list[SessionRecord]: ...
    async def update_session(self, session_id, meta) -> None: ...
    async def create_run(self, run: RunRecord) -> str: ...
    async def get_run(self, run_id) -> RunRecord | None: ...
    async def list_runs(self, *, session_id=None, status=None) -> list[RunRecord]: ...
    # 每個 step boundary 一次：run 狀態 + 事件 + checkpoint 一起寫入
    async def commit(self, run_id, *, run_fields=None, events=(), checkpoint=None, writes=()) -> list[int]: ...
    async def read_events(self, run_id, after_seq) -> list[Event]: ...
    # LangGraph checkpoint（由 StateStore 包成 BaseCheckpointSaver）
    def checkpointer(self) -> BaseCheckpointSaver: ...
```

實作有兩個：

| 實作 | 用途 |
|---|---|
| `L3McpStateStore` | 正式使用，呼叫 L3 的 state 工具 |
| `InMemoryStateStore` | 開發與測試用；L3 還沒提供 state 工具前也用它，重啟後狀態會消失 |

### 15.2 使用的 L3 state 工具

L3 的 **`state` 模組**提供以下工具（完整規格見第 3 部 7.6）。這個模組只負責保存 L2 的狀態，**不做索引、不參與檢索**。

| 工具 | 說明 |
|---|---|
| `state_session_create(meta)` | 建立 session，回傳 `session_id` |
| `state_session_get(session_id)` | 取得 session |
| `state_session_list()` | 列出所有 session |
| `state_session_update(session_id, meta)` | 更新 session 的 `meta`（標題等） |
| `state_run_create(run)` | 建立 run 記錄，回傳 `run_id` |
| `state_run_get(run_id)` | 取得 run 記錄 |
| `state_run_list(session_id?, status?)` | 列出 run（重啟復原時用 `status` 篩選） |
| `state_commit(run_id, run_fields?, events[], checkpoint?, writes[])` | **單一交易**內：更新 run 欄位、附加事件（回傳各事件的 `seq`）、存 checkpoint 與 pending writes |
| `state_events_read(run_id, after_seq, limit)` | 讀取 `after_seq` 之後的事件，供 SSE 補送 |
| `state_checkpoint_get(thread_id, checkpoint_id?)` | 取得指定或最新的 checkpoint 與其 pending writes |
| `state_checkpoint_list(thread_id, before?, limit)` | 列出 checkpoint 歷史 |
| `state_thread_delete(thread_id)` | 放棄 run 時清除其 checkpoint（事件與 run 記錄保留） |

資料內容：

| 資料 | 欄位 |
|---|---|
| session | `session_id, meta（title, title_source）, created_at, updated_at` |
| run | `run_id, session_id, parent_run_id, loop, loop_history, status, pause_reason, pending_approvals, limits, usage, graph_args, created_at, updated_at` |
| 事件 | `(run_id, seq)` 唯一且遞增，`type, ts, data` |
| checkpoint | `thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, blob, metadata`；pending writes 依 LangGraph `BaseCheckpointSaver` 的格式 |

### 15.3 使用 state 工具的規則
- **對 agent 隱藏。** state 工具只給 L2 程式使用，不能出現在 agent 的工具清單中。L3 以獨立的 `/state-mcp` 端點提供（第 3 部 4.3），agent 用的 `/mcp` 端點看不到它們，L3 對 agent 的工具數因此維持 ≤ 10 個（第 3 部 G3）。L2 端也會在 Tool Gateway 把 state 工具列為隱藏，作為第二道保護。
- **checkpoint 以不透明的 blob 傳遞。** L2 用 LangGraph 的 serializer 序列化後以 base64 傳送；L3 只負責保存，不解析內容。
- **大小上限。** 單一 checkpoint 預設上限 4 MB【提案】。超過時 L2 先觸發 context 壓縮（第 11 節）再寫入；仍超過則 run 暫停並記錄錯誤。
- **冪等。** `state_commit` 帶 `commit_id`，L3 收到重複的 `commit_id` 時直接回傳原結果，讓 L2 可以安全重試。

### 15.4 效能考量
每個 step boundary 都要寫一次 checkpoint，因此：
- 每個 step boundary 只呼叫**一次** `state_commit`，把 run 狀態、事件與 checkpoint 合併送出，不拆成多次呼叫。
- `llm.token`、`llm.thinking` 的即時片段（`final=false`）**不寫入** state，只即時推給 SSE；step 結束時各寫入一筆 `final=true` 的彙整事件（該 step 的完整文字）。重連時補送的是彙整後的事件，L1 以 `step_id` 取代未完成的串流文字。【提案】
- L2 在記憶體中保留每個 run 最近 500 筆事件，SSE 重連時優先從記憶體補送，不夠才呼叫 `state_events_read`。【提案】
- 目標：`state_commit` 在本機 p95 < 100 ms【提案】，以免拖慢每個 step。
- **checkpointer 暫存寫入**：LangGraph 在節點執行中會呼叫 saver 的 `put_writes`，在 superstep 結束時呼叫 `put`。`StateStore.checkpointer()` 回傳的 saver 不直接呼叫 L3，而是先把這些寫入暫存在記憶體，由 `after_step` 的 `state_commit` 一次送出；`get_tuple` / `list` 先查暫存、再查 L3。這樣才能做到「每個 step 只呼叫一次 `state_commit`」。

### 15.5 L3 不可用時
- `state_commit` 失敗：重試 3 次（指數退避，帶相同 `commit_id`）。仍失敗時，run 暫停（`pause_reason=state_unavailable`），未寫入的 commit 保留在記憶體佇列，L3 恢復後依序補寫，再讓使用者繼續。
- L2 啟動時連不到 L3：L2 仍可啟動，但不接受新的 run（回 `503`），`GET /health` 回報 state 不可用；連上 L3 後才執行重啟復原（第 16 節）。
- 對話與記憶事件仍走 L3 的 `memory_write`（第 10 節），與 state 工具分開。

## 16. 並行與執行模型

多個 session 可以同時跑，任務內可以開子 agent。【決定】

- 全部以 asyncio 執行，單一程序。
- 同一 session 同時只能有一個作用中的 run；再建立時回 `409 Conflict`。
- 全系統同時執行的 run（含子 run）上限 `max_concurrent_runs`（預設 8【提案】），超過時排隊（`queued`）。
- **停止的實作**：Run Manager 設定該 run（與其子 run）的停止旗標；`before_step` 看到旗標就丟出 `PauseRequested`，由 Surface 轉成 LangGraph interrupt。正在進行的 LLM 串流或工具呼叫會做完（step 邊界語意）。
- **重啟復原**：L2 啟動並連上 L3 的 state 端點後，以 `state_run_list` 找出所有 `running` / `pausing` / `awaiting_approval` 的 run，改成 `paused`（`pause_reason=server_restart`），使用者可以繼續。

## 17. 設定檔 `l2.yaml`

```yaml
server: {host: 127.0.0.1, port: 8700}
llm:
  loop:       {base_url: https://api.example.com/v1, model: <雲端模型>, api_key_env: LLM_API_KEY}
  router:     {model: <較小的模型>}
  summarizer: {}            # 空 = 沿用 loop
  subagent:   {}
  evaluator:  {}            # Evaluator-Optimizer 的評審模型，建議與 loop 不同
mcp_servers:
  l3:
    transport: streamable_http
    url: http://127.0.0.1:8600/mcp
    trusted: true            # 自動執行，不需核准
    hidden_tools: [memory_write, memory_list, "state_*"]   # state 工具即使出現在知識端點也一律隱藏
    approval_required_tools: [code_edit]   # L3 中唯一會修改外部來源的工具；dry_run=true 時免核准
  github:
    transport: stdio
    command_macos: ["npx", "-y", "@modelcontextprotocol/server-github"]
    command_windows: ["npx.cmd", "-y", "@modelcontextprotocol/server-github"]
    env: {GITHUB_TOKEN: ${GITHUB_TOKEN}}
    # 外部 server 一律需要核准，不可設 trusted
limits_default: {max_steps: 100, max_tokens: 2000000, max_minutes: 30}
subagents: {max_concurrent_per_run: 3}
runtime: {max_concurrent_runs: 8}
context: {compact_threshold: 0.7, keep_recent_turns: 6}
tools: {result_max_tokens: 4000}
memory: {user_id: me, project: default}
tracing: {langsmith: true, project: personal-agent}
state_store:
  type: l3_mcp               # l3_mcp | memory（開發、測試用）
  url: http://127.0.0.1:8600/state-mcp   # L3 的 state 端點，對 agent 隱藏
  max_checkpoint_mb: 4
  event_cache_per_run: 500
graphs_dir: ./graphs
graphs:                      # 內建 Graph 的預設參數，可被 graph_args 覆寫
  reflexion:           {max_attempts: 3}
  evaluator_optimizer: {max_rounds: 3, pass_min_score: 4, generate_max_tool_calls: 10}
  deep_research:       {max_subquestions: 6, max_rounds_per_question: 3, parallel: 3}
```

## 18. 可觀測性
- **LangSmith tracing 預設開啟**。【決定】每個 run 對應一個 trace，子 run 為子 trace；metadata 帶 `run_id`、`session_id`、`loop`。
- 結構化 JSON log：run 狀態變化、每個 step 的耗時、token、工具名稱。
- `GET /health` 回報每個 MCP server 的連線狀態。

## 19. 錯誤處理

| 狀況 | 處理 |
|---|---|
| 工具回傳錯誤 | 當作工具結果交回 agent，由 agent 決定下一步 |
| MCP server 斷線 | 工具回錯誤給 agent；Gateway 背景重連 |
| LLM 呼叫失敗 | 重試 3 次，仍失敗 → 暫停（`llm_error`） |
| LLM 輸出格式錯誤（tool call 解析失敗） | 回饋錯誤給 LLM 重試，同一 step 最多 2 次，之後暫停 |
| Graph 節點拋出例外 | run → `failed`，事件附錯誤訊息與節點名稱 |
| 記憶寫入失敗 | 只記錄，不影響 run |
| 使用者指示寫入記憶失敗 | 背景重試 3 次，仍失敗發 `memory.error`（`user_message_lost=true`），不影響 run（10.1） |
| L3 state 工具失敗 | 重試 3 次後暫停（`state_unavailable`），未寫入的 commit 留在記憶體佇列，L3 恢復後補寫（第 15.5 節） |
| L3 整個不可用 | 知識工具回錯誤給 agent；state 寫入同上；不接受新 run |

## 20. 驗收標準

1. 三種 loop 都能完成一個需要呼叫 L3 工具的任務，且都透過同一個 Surface 啟動。
2. **停止**：在 LLM 串流中、工具執行中、等待核准中按停止，都會在目前 step 結束後進入 `paused`，之後不再有任何工具呼叫。
3. **繼續**：從 `paused` 繼續後，已完成的步驟不重做。
4. **修改 prompt**：執行中修改後，下一次 LLM 呼叫的輸入包含新指示；Plan-and-Execute 會重新規劃。
5. **切換 loop**：ReAct 暫停後改用 Plan-and-Execute 繼續，可以完成任務。
6. **核准**：外部工具未經核准一律不執行；拒絕後 agent 收到拒絕結果。子 agent 的核准請求出現在主 run 的事件流中。
7. **子 agent**：可以平行執行並選擇不同 loop；子 agent 無法再派子 agent；子 agent 用量計入主 run。
8. **上限**：三種上限分別觸發時都會暫停；提高上限後可以繼續。
9. **進度**：Plan-and-Execute 回報 i/n；ReAct 回報輪數與目前動作。
10. **SSE 重連**：中斷連線後以 `Last-Event-ID` 重連，事件不重複、不遺漏。
11. **重啟復原**：執行中 kill L2，重啟後該 run 為 `paused(server_restart)`，繼續後可以完成。
12. **記憶**：一次 run 後，L3 收到使用者指示與 step 摘要的 `memory_write(kind=event)`；L3 停機時 run 仍能完成。
13. **Context 壓縮**：長任務超過門檻時會壓縮，且之後仍能完成。
14. **跨平台**：在 Windows 與 macOS 上都通過 1–13、16–31。
15. **Tracing**：每個 run 在 LangSmith 都有對應 trace，子 run 為子節點。
16. **Reflexion**：給一個第一次刻意會失敗的任務（例如成功條件需要第二次查詢才能滿足），第二次嘗試的 prompt 包含反思並成功；重做時不會自動重放已執行的外部工具。
17. **Evaluator-Optimizer**：每輪推送 `evaluation` 分數；達上限時回傳總分最高的版本；`graph_args.rubric` 可覆寫自動產生的標準。
18. **Deep Research**：報告中每個 URI 都在已讀清單中；作為主 run 時子問題平行執行，作為子 run 時依序執行；在 scope 後修改子問題可以生效。
19. **內建 Graph 的中斷**：三個 Graph 在任一節點按停止都能暫停並繼續，行為與 ReAct 相同。
20. **只連 L1 與 L3**：L2 的設定與程式碼中沒有任何資料庫連線；所有狀態都經過 state MCP 工具。
21. **state 工具隱藏**：agent 的工具清單中看不到任何 `state_*` 工具。
22. **L3 中斷**：執行中停掉 L3，run 進入 `paused(state_unavailable)`；L3 恢復後補寫成功，run 可以繼續且步驟不重做。
23. **冪等**：同一個 `commit_id` 重送兩次，事件不重複。
24. **思考與回答分開**：有思考過程的模型會同時推送 `llm.thinking` 與 `llm.token`；斷線重連後兩者各補送一筆 `final=true` 的完整文字，不重複。
25. **使用者指示**：建立任務、修改指示、繼續時附的修改，都出現在 `GET /sessions/{id}/messages`，順序正確；L2 重啟後仍讀得到。
26. **Graph 參數**：`GET /loops` 對三個內建 Graph 都回傳 `args_schema` 與 `args_defaults`；不合法的 `graph_args` 回 `422`。
27. **Session 標題**：第一個 run 後自動產生標題並推送 `session.updated`；`PATCH` 改名後不再被自動覆寫；LLM 失敗時以指示前 30 字代替。
28. **Session 清單**：`GET /sessions` 的狀態與待核准數（含子 run）正確；`GET /events` 連線時先收到所有 session 的快照，之後 run 狀態改變時即時收到更新。
29. **核准作廢**：等待核准時按停止，收到 `approval.resolved(decision=void)`；之後再送該核准回 `409`。
30. **queued 停止**：`queued` 的 run 按停止直接變 `paused(user_stop)`；以 `resume` 帶新 loop 繼續時不產生交接摘要，可以完成。
31. **code_edit 核准**：agent 呼叫 `l3.code_edit`（`dry_run=false`）時出現 `approval.requested`；拒絕後 repo 檔案不變；`dry_run=true` 不需要核准。

## 21. 專案結構【提案】

```
agent-loop/
├─ l2.yaml
├─ src/agentloop/
│  ├─ api/          # FastAPI 路由、SSE
│  ├─ runtime/      # Run Manager、Budget Guard、Event Bus、重啟復原
│  ├─ surface/      # LoopProvider、StepHooks、@step、AgentState
│  ├─ loops/
│  │  ├─ react.py
│  │  ├─ plan_execute.py
│  │  └─ graph_registry.py
│  ├─ router.py
│  ├─ subagents.py
│  ├─ tools/        # Tool Gateway、MCP clients、核准
│  ├─ memory.py     # Memory Bridge
│  ├─ context.py    # Context Manager
│  ├─ llm.py        # LLM Provider
│  └─ store/        # StateStore 介面、l3_mcp / memory 實作
├─ graphs/
│  ├─ builtin/      # reflexion.py、evaluator_optimizer.py、deep_research.py
│  └─ ...           # 使用者自訂的 Graph
└─ tests/
```

## 22. 建議實作順序【提案】
1. StateStore（先用 InMemoryStateStore）+ LLM Provider + Tool Gateway（只接 L3，或先用假的 MCP server）
2. Surface + ReAct + Run Manager + REST/SSE：先打通「建立 → 串流 → 停止 → 繼續」
3. Budget Guard + 修改 prompt + 重啟復原
4. Plan-and-Execute（含進度）
5. 外部 MCP server + 核准流程
6. Graph registry + Router + 切換 loop
7. 內建 Graph：Reflexion → Evaluator-Optimizer（兩者都不需要子 agent）
8. 子 agent
9. 內建 Graph：Deep Research（需要子 agent 才能平行）
10. Memory Bridge + Context Manager
11. 換成 L3McpStateStore（L3 的 state 模組完成後；見第 5 部 5.3）

## 23. 留給實作者決定
- Router 與 Plan-and-Execute 的 prompt 細節。
- 內建 Graph 中 self_check、evaluate、gap_check 的 prompt 與 JSON schema 細節。
- token 估算方式（各模型的 tokenizer 不同）。
- step 摘要的規則（給記憶用）。
- 事件的保留期限與清除策略。
- 測試框架與 CI；Windows / macOS 的 CI runner 設定。

## 附錄 A：流程圖
以下為 Mermaid 原始碼，可在 GitHub、VS Code（Mermaid 外掛）或 mermaid.live 直接顯示。A.1–A.4 是 L2 整體，A.5–A.10 是各個 loop。

### A.1 L2 整體流程：一個 run 從建立到結束

```mermaid
flowchart TD
  A["L1：POST /sessions/{id}/runs"] --> B{"這個 session 已有作用中的 run？"}
  B -- 是 --> B1["回 409 Conflict<br/>（衝突：上一個任務還沒結束）"]
  B -- 否 --> C{"L3 的 state 端點可用？"}
  C -- 否 --> C1["回 503 Service Unavailable<br/>（服務暫時無法使用）"]
  C -- 是 --> D["state_run_create<br/>狀態 queued"]
  D --> E{"全系統並行數已滿？"}
  E -- 是 --> E1["排隊等待"] --> E
  E -- 否 --> F{"session 的第一個 run？"}
  F -- 是 --> F1["L3 memory_context<br/>放進 system prompt"] --> G
  F -- 否 --> G["memory_write：記錄使用者指示"]
  G --> H{"loop = auto？"}
  H -- 是 --> H1["Router：一次輕量 LLM 呼叫<br/>失敗就用 ReAct"] --> I
  H -- 否 --> I["SSE：loop.selected"]
  I --> J["Surface 建立 LangGraph 圖<br/>狀態 running"]
  J --> K["執行下一個 step<br/>見「Step 流程」"]
  K --> L{"step 結束後"}
  L -- 還有下一步 --> K
  L -- 要求暫停 --> M["狀態 paused<br/>見「中途介入流程」"]
  L -- 圖執行完畢 --> N["SSE：run.result<br/>memory_write：結果摘要"]
  N --> O["state_commit<br/>狀態 completed"]
  L -- 節點拋出例外 --> P["狀態 failed<br/>SSE 附錯誤訊息"]
```

### A.2 Step 流程：每個 LLM 呼叫或工具呼叫都走這一套

```mermaid
flowchart TD
  S["進入 step"] --> BS["before_step"]
  BS --> C1{"有停止旗標？"}
  C1 -- 有 --> PZ["PauseRequested<br/>狀態 paused"]
  C1 -- 沒有 --> C2{"超過步數、token 或時間上限？"}
  C2 -- 是 --> PZ2["paused：limit_*<br/>SSE：limit.reached"]
  C2 -- 否 --> C3{"context 超過上限的 70%？"}
  C3 -- 是 --> CP["舊內容壓成摘要<br/>SSE：context.compacted"] --> T
  C3 -- 否 --> T{"step 類型"}
  T -- LLM 呼叫 --> LLM["呼叫 LLM，串流輸出<br/>SSE：llm.token"]
  LLM --> LE{"成功？"}
  LE -- 重試 3 次仍失敗 --> PL["paused：llm_error"]
  LE -- 成功 --> AS
  T -- 工具呼叫 --> TG{"工具來源"}
  TG -- L3 知識工具 --> X1["直接執行"]
  TG -- 外部 MCP 工具 --> AP["awaiting_approval<br/>SSE：approval.requested"]
  AP --> AD{"使用者決定"}
  AD -- 核准 --> X2["執行"]
  AD -- 拒絕 --> X3["回傳「使用者拒絕」給 agent"]
  AD -- 按停止 --> PZ
  TG -- spawn_subagent --> SA["建立子 run<br/>見「子 agent 流程」"]
  X1 --> TR
  X2 --> TR
  X3 --> TR
  SA --> TR["結果超過 4,000 tokens 就截斷<br/>SSE：tool.finished"]
  TR --> AS["after_step"]
  AS --> U["累計用量<br/>SSE：usage.updated、progress"]
  U --> MW["背景佇列：memory_write 步驟摘要"]
  U --> SC["state_commit<br/>run 狀態＋事件＋checkpoint"]
  SC --> SE{"成功？"}
  SE -- 是 --> NX["回到 loop，進入下一步"]
  SE -- 重試 3 次仍失敗 --> PS["paused：state_unavailable<br/>commit 留在記憶體佇列"]
```

### A.3 中途介入流程：停止、修改、繼續、切換 loop、放棄

```mermaid
flowchart TD
  R["run 執行中"] --> A{"L1 的指令"}
  A -- "POST /stop" --> S1["設定停止旗標<br/>主 run 與所有子 run"]
  A -- "POST /edit" --> E1["狀態 pausing<br/>pause_reason = edit_pending"]
  S1 --> W["等目前的 step 做完"]
  E1 --> W
  W --> P["狀態 paused<br/>state_commit"]
  P --> K{"暫停原因"}
  K -- edit_pending --> E2["在 checkpoint 加入<br/>「使用者修改指示」"]
  E2 --> E3{"是 Plan-and-Execute？"}
  E3 -- 是 --> E4["先經過 replanner"] --> RUN
  E3 -- 否 --> RUN["自動繼續執行"]
  K -- "停止、上限、重啟、錯誤" --> U{"使用者接著做什麼"}
  U -- "POST /resume" --> RS{"有帶新的 loop？"}
  RS -- 否 --> RC["從 checkpoint 繼續<br/>可附修改或新上限"] --> RUN
  RS -- 是 --> SW["舊 loop 產生交接摘要<br/>新 loop 開新的 thread"] --> RUN
  U -- "POST /abort" --> AB["狀態 aborted<br/>state_thread_delete"]
```

### A.4 子 agent 流程

```mermaid
flowchart TD
  M["主 agent 呼叫 spawn_subagent"] --> C{"作用中的子 run 已達 3 個？"}
  C -- 是 --> C1["回錯誤給主 agent"]
  C -- 否 --> D["建立子 run<br/>工具是主 agent 的子集<br/>不含 spawn_subagent"]
  D --> E{"loop = auto？"}
  E -- 是 --> E1["Router 選 loop"] --> F
  E -- 否 --> F["子 run 執行<br/>用量算進主 run 的上限"]
  F --> G{"需要核准？"}
  G -- 是 --> G1["核准請求冒泡到主 run 的 SSE<br/>只有這個子 run 等待"] --> F
  G -- 否 --> H["子 run 完成"]
  H --> I["handoff_summary<br/>最多 1,000 tokens"]
  M --> W["主 agent 繼續做別的事"]
  W --> W1["呼叫 wait_subagents"]
  I --> W2["回傳各子 run 的狀態與摘要"]
  W1 --> W2
  W2 --> X["主 agent 繼續推理"]
```

### A.5 ReAct

```mermaid
flowchart TD
  S(["開始"]) --> A["agent 節點<br/>LLM 加上工具清單"]
  A --> D{"LLM 要求呼叫工具？"}
  D -- 是 --> T["tools 節點<br/>經 Tool Gateway 執行"]
  T --> A
  D -- 否 --> F(["回傳最終回答"])
```

### A.6 Plan-and-Execute

```mermaid
flowchart TD
  S(["開始"]) --> P["planner<br/>產生計畫，每步有 title 與 goal"]
  P --> PE["SSE：plan.updated"]
  PE --> X["executor<br/>用 ReAct 子圖完成目前這一步"]
  X --> R["replanner<br/>依結果決定下一步"]
  R --> D{"決定"}
  D -- 繼續下一步 --> X
  D -- 修改剩下的計畫 --> PE2["更新計畫<br/>SSE：plan.updated"] --> X
  D -- 完成 --> F(["回傳最終回答"])
```

### A.7 Graph：註冊與執行

```mermaid
flowchart TD
  subgraph REG["L2 啟動時"]
    A["掃描 graphs/ 目錄"] --> B["讀取 @register_graph"]
    B --> C{"每個節點都用了 @step？"}
    C -- 否 --> C1["拒絕註冊，記錄錯誤"]
    C -- 是 --> D["加入 Router 的候選清單<br/>description、when_to_use"]
  end
  subgraph RUN["執行時"]
    E["Router 選中，或使用者指定 graph:id"] --> F["build(ctx) 建立圖<br/>套用 graph_args"]
    F --> G["依圖中的邊執行節點<br/>每個節點都是一個 step"]
    G --> H{"有自訂 progress 或 total_steps？"}
    H -- 是 --> H1["進度顯示 i / n"]
    H -- 否 --> H2["進度顯示目前節點名稱"]
  end
  D -.-> E
```

### A.8 內建 Graph：Reflexion

```mermaid
flowchart TD
  S(["開始"]) --> CR{"任務有寫成功條件？"}
  CR -- 否 --> CR1["LLM 推出 1 到 3 條成功條件<br/>SSE：evaluation"] --> A
  CR -- 是 --> A["attempt<br/>ReAct 子圖，附上之前所有反思<br/>已執行的外部工具不重放"]
  A --> C["self_check<br/>輸出 pass 與 critique"]
  C --> D{"結果"}
  D -- 通過 --> F(["回傳結果"])
  D -- "不通過或 JSON 解析失敗" --> M{"已達 max_attempts？"}
  M -- 否 --> R["reflect<br/>寫成具體反思，最多 150 tokens"] --> A
  M -- 是 --> F2(["回傳最後一次結果<br/>並註明未通過的原因"])
```

### A.9 內建 Graph：Evaluator-Optimizer

```mermaid
flowchart TD
  S(["開始"]) --> RB{"graph_args 有給 rubric？"}
  RB -- 否 --> RB1["LLM 產生 3 到 5 條評分標準<br/>SSE：evaluation"] --> G
  RB -- 是 --> G["generate<br/>產生初稿，最多 10 次工具呼叫"]
  G --> E["evaluate<br/>評審模型逐條打 1 到 5 分"]
  E --> ES["SSE：evaluation 本輪分數"]
  ES --> D{"每一條都 ≥ 4 分？"}
  D -- 是 --> F(["回傳這一版"])
  D -- "否或 JSON 解析失敗" --> M{"已達 max_rounds？"}
  M -- 否 --> V["revise<br/>依回饋修改上一版"] --> E
  M -- 是 --> F2(["回傳總分最高的版本<br/>附最終分數"])
```

### A.10 內建 Graph：Deep Research

```mermaid
flowchart TD
  S(["開始"]) --> SC["scope<br/>拆成 2 到 6 個子問題<br/>SSE：plan.updated"]
  SC --> P{"這個 run 是主 run？"}
  P -- 是 --> PA["每個子問題交給子 agent<br/>最多 3 個平行"]
  P -- 否 --> SQ["依序處理子問題"]
  PA --> Q
  SQ --> Q
  subgraph Q["每個子問題"]
    SR["search<br/>docs、code、db schema、memory"] --> RD["read<br/>讀最相關的項目<br/>已讀過的 URI 跳過"]
    RD --> GC["gap_check<br/>判斷證據夠不夠"]
    GC --> GD{"結果"}
    GD -- "還缺資料，且未達 3 輪" --> SR
    GD -- "已足夠或達上限" --> QD["這個子問題完成"]
  end
  Q --> SY["synthesize<br/>寫成報告，每個論點附 L3 URI"]
  SY --> CK["引用檢查<br/>沒讀過的 URI 移除並標記"]
  CK --> F(["回傳報告"])
```

---

# 第 3 部　L3 Agent Knowledge（MCP server）

- 範圍：L3 的 MCP server（L3 Gateway）、索引 worker 與 CLI；不含 agent harness、前端 UI、儲存的實作（見第 4 部）。

## 1. 目的與背景

做一個給 agent harness（如 Claude Code、自建 agent）使用的 MCP server，讓 agent 能用少量、一致的工具取得四類 context：

1. **DB**：讀取分散在多種資料庫的資料
2. **Code**：快速索引並查詢大型 codebase（符號、呼叫關係），並能以 AST 精準修改程式碼（以符號為單位，可預覽、可復原）
3. **Memory**：agent 的長短期記憶。另有 **state 模組**保存 L2 的 session、run、事件與 LangGraph checkpoint（可恢復、可回溯），見 7.6
4. **Docs**：讀取多種格式的文件

情境假設：部署在大公司，有大型 codebase、大量多格式文件、資料散在不同種類資料庫。**【決定】**
目前為練習性質的專題。**【決定】**

### 1.1 核心設計理念

四個模組本質上都是「把東西索引好，讓 agent 由粗到細取用」。因此系統的核心價值是一個**共用的檢索核心**（分層摘要 + 混合檢索），四個模組只是不同來源的轉接器。

## 2. 目標 / 非目標 / 反目標

### 目標
- G1 模組化：四個模組可在設定檔中獨立開關，新增模組不需改核心。
- G2 漸進揭露：所有模組遵循「先瀏覽/搜尋（便宜、短）→ 再取細節（貴、長）」。
- G3 工具精簡：agent 看到的工具 ≤ 10 個；L2 的狀態工具與管理工具放在不同端點（見 4.3）。
- G6 單一入口：L3 對外只有一個 Gateway，所有工具、URI 路由、跨模組檢索與共通規則（預算、log、錯誤格式、逾時）都經過它。**【決定】**
- G4 增量索引：codebase 與文件變動時只重新處理變動部分。
- G5 索引與服務分離：索引 worker 為獨立程序，未來可替換成 Go/Rust 實作而不改 server。**【決定】**

### 非目標（這一版不做）
- 權限控管、多租戶、OAuth 驗證。**【決定】**
- 寫入外部資料庫、修改文件（對這兩類外部來源唯讀）。註：「把新的 repo／文件加入索引」不算修改來源，屬於範圍內（見 7.2、7.4）。
- 程式碼是唯一可寫入的外部來源：**只限**設定為 `editable: true` 的 repo、只能透過 `code_edit` 以符號為單位修改（見 7.2）。**【決定】** 不做 git commit / push / 開分支，修改留在 working tree 給人以 `git diff` 檢查。`dry_run=false` 的 `code_edit` 須由 L2 先向使用者取得核准（第 2 部 9.1）。
- 新建檔案、搬移檔案、以文字行號修改（agent 若需要，用 harness 自己的檔案工具）。
- Web 管理介面。註：4.4 的 REST adapter 只是把同一組工具以 JSON over HTTP 開出來（預設關閉），不是管理介面。
- 跨 repo 的編譯器等級精準引用（如 SCIP/LSP）。

### 反目標（即使能動也算失敗）
- 工具數量膨脹到 agent 選錯工具。
- 單次工具回傳塞爆 context（無上限的大回傳）。
- agent 能執行任意寫入型 SQL。
- `code_edit` 寫出語法錯誤的檔案、在檔案已被別人改過時覆蓋掉別人的修改、或改完無法復原。
- 四個模組各自一套儲存與檢索邏輯，變成四個不相干的系統。

## 3. 考慮過的做法

| 做法 | 內容 | 取捨 |
|---|---|---|
| A 聚合閘道 | 直接跑 Toolbox / Serena / Graphiti / OpenViking，自寫 gateway 轉發 | 最快可用、功能最強；但四套技術棧、維運重、工具難控、自己的成果只有 gateway |
| **B 統一核心 + 模組外掛** | 自寫框架與共用檢索核心；解析用現成**函式庫** | 架構一致、能練到核心設計；工作量大、單模組深度不如成熟專案 |
| C B + 可替換後端 | 每模組再抽一層 Backend 介面，可接現成服務 | 最彈性；練習階段過度設計 |

**採用 B**。**【決定】** 理由：練習階段能碰到每個核心問題；共用檢索核心是本系統最有價值的設計點。C 的可替換性留待日後在模組介面上擴充。

語言：**Python**。**【決定】** 理由：Docling、tree-sitter、embedding/rerank 生態最完整；瓶頸多在 LLM/DB 而非語言。CPU 密集的索引工作放在獨立 worker，日後可換語言（G5）。

## 4. 系統架構

本 MCP server 即整體四層架構中的 **L3（Agent Knowledge）**。所有內部資料都存在 L4，並且只透過 **L4 Storage Gateway**（HTTP，`127.0.0.1:8650`）存取：L3 程式只使用 `StorageClient`（第 4 部 5.7），不開啟 SQLite、不碰 `storage/`。**【決定】**

```
┌──────────────┐  MCP (Streamable HTTP / stdio)
│ L2 Agent Loop│ ───────────────────────────────┐
└──────────────┘                                ▼
              ┌──────────────── L3 ─────────────────────────┐
              │ L3 Gateway（MCP server，FastMCP）           │
              │  ├ Module: db ──────────┐ 唯讀直連           │
              │  ├ Module: code         │                    │
              │  ├ Module: memory       │                    │
              │  ├ Module: docs         │                    │
              │  └ Module: state        │                    │
              │  Core: Retrieval / URI / Budget / Registry   │
              │                                              │
              │ Indexer Worker（獨立程序）                    │
              │  解析 → 切塊 → embedding → 摘要               │
              └───────┬─────────────────┼───────────────────┘
                      │ StorageClient   │
                      │ HTTP /v1        │
              ┌───────▼──── L4 ─────────┼──────┐            ▼
              │ L4 Storage Gateway      │      │    公司外部資料庫
              │ SQLite(WAL)+FTS5+vec    │      │    PG/MySQL/Mongo/ES/Neo4j
              │ Files / JSON / 快取     │      │
              └─────────────────────────┘      │

  外部 Git repos / 文件資料夾：worker 就地讀取，只在 L4 登記路徑（不複製）
  editable repo：server 的 code 模組可經 code_edit 就地寫回（修改紀錄存 L4 code_edits）
```

### 4.1 元件

| 元件 | 職責 |
|---|---|
| MCP Server | 載入模組、註冊工具、處理請求；透過 L4 讀取索引；DB 模組另以唯讀帳號直連外部資料庫；code 模組可修改 editable repo 的檔案（`code_edit`） |
| Core | 模組註冊、統一 URI、分層內容（L0/L1/L2）、混合檢索排序（RRF + rerank）、回傳預算、provider 抽象 |
| Indexer Worker | 透過 L4 的 jobs 介面領取工作，解析來源、產生 embedding 與摘要，透過 L4 寫回 |
| L4 Storage Gateway | 獨立程序（第 4 部）。SQLite + FTS5（全文）+ sqlite-vec（向量）、檔案登記、JSON；以 HTTP 提供 items / chunks / edges / memory / jobs / state 等方法 |

**分工原則**：L4 只提供**原始檢索**（`search_fts`、`search_vector`）與資料存取；**排序策略（RRF、rerank）、摘要、URI 語意都屬於 L3**。L3 不直接寫 SQL、不直接操作 SQLite 虛擬表。

**外部資料庫不經過 L4**：DB 模組查詢的是公司的業務資料庫，由 DB adapter 直連；L4 只存這些資料庫的「結構索引」（collection 的 item 與 chunk）。

### 4.2 Server 與 Worker 的介面（G5）
兩者只透過 L4 Storage Gateway 溝通，彼此不直接連線：
- Server 需要觸發索引時呼叫 `enqueue_job`（例如 lazy 摘要）。
- Worker 以 `claim_job` 領取，處理後寫回並 `complete_job` / `fail_job`。一個檔案的索引結果（item、chunks、edges、AST、檔案狀態）以一次 `batch` 寫入，確保在同一個交易內（第 4 部 5.4）。
- 契約 = L4 Storage Gateway 的 HTTP API（第 4 部第 5 節）。換語言實作 worker 時只要實作這份 API 的用戶端，不需要知道 SQLite schema 與交易規則。
- server 與 worker 都不需要存取 `storage/`，可以在不同容器執行；只需要連得到 L4 Gateway，而且看得到與 L4 相同路徑的 repo 與文件。
- **L4 暫時不可用時**：server 照常啟動與回應，需要 L4 的工具回 `SOURCE_UNAVAILABLE`；worker 停止領工作，每 5 秒重試一次，L4 恢復後自動繼續。L3 不需要重啟。

### 4.3 L3 Gateway【決定：要有統一 Gateway；內部設計為提案】

Gateway 是 L3 對 L2 的**唯一入口**。各模組不直接對外，而是把工具（ToolSpec）交給 Gateway 註冊進應用層的 ToolRegistry，再由 MCP／CLI／REST adapter 開出去（見 4.4）。

**三個端點**：Gateway 在同一個程序、同一個 port（預設 `127.0.0.1:8600`）開三個 MCP 端點，以端點決定工具清單：

| 端點 | profile | 給誰 | 工具數 |
|---|---|---|---|
| `/mcp` | agent | L2 Tool Gateway，轉給 agent | 9 |
| `/state-mcp` | state | L2 程式本身（StateStore、Memory Bridge），agent 看不到 | 14 |
| `/admin-mcp` | admin | 管理者（例如 MCP Inspector） | 27 |

stdio 模式一次只開一個 profile，以啟動參數 `--profile` 指定（預設 agent）。完整工具清單見 7.5。

```
L2 Agent Loop
     │  MCP（Streamable HTTP / stdio）
     ▼
┌──────────────────────── L3 Gateway ────────────────────────┐
│ ① Middleware：log、逾時、回傳預算、錯誤正規化、並發上限   │
│ ② Profile 過濾：依 client profile 決定看得到哪些工具      │
│ ③ 統一工具：search / read / browse / index_*              │
│ ④ URI Router：依 scheme 分派 code:// doc:// db:// mem://   │
│ ⑤ Fan-out + 合併：跨模組檢索 → RRF → rerank               │
└──────┬───────────┬───────────┬───────────┬─────────────────┘
       ▼           ▼           ▼           ▼
   db 模組     code 模組   memory 模組  docs 模組
   (handler +  (handler +  (handler +   (handler +
    專屬工具)   專屬工具)   專屬工具)    專屬工具)
```

#### 職責

| # | 職責 | 說明 |
|---|---|---|
| 1 | 模組註冊與生命週期 | 讀 `server.yaml`，載入啟用的模組，呼叫其 `startup()` / `shutdown()`；模組啟動失敗時只停用該模組並記錄，不影響 Gateway |
| 2 | URI Router | `read(uri)`、`browse(uri)` 依 scheme 分派到對應模組 handler；未知 scheme 回傳明確錯誤 |
| 3 | 跨模組檢索 | `search` 同時呼叫多個模組的 search handler（平行），各取前 N 筆，以 RRF 合併後統一 rerank |
| 4 | 工具曝光控制（profile） | 依連線的端點（`/mcp`、`/state-mcp`、`/admin-mcp`；stdio 以 `--profile`）決定工具清單。**這不是權限控管**，只是避免 agent 看到太多工具；本版不驗證身分 |
| 5 | 共通 middleware | 每次工具呼叫：產生 request id、計時、套用逾時（預設 30 秒）、強制 `max_tokens` 截斷與 `next_cursor`、統一錯誤格式、結構化 log。實作在應用層，所有傳輸 adapter 共用（見 4.4） |
| 6 | 健康狀態 | `index_status` 彙整各模組狀態、L4 連線狀態與 job 統計、外部 DB 連線狀況 |

#### 統一工具（Gateway 自己提供）

| 工具 | 說明 |
|---|---|
| `search(query, modules?, scope?, mode="hybrid"\|"exact", filters?, limit=10)` | 跨模組檢索。`modules` 不給時搜尋所有啟用模組；`scope` 為 URI 前綴；`mode="exact"` 做字串/正規式比對（只有 code、docs 支援）；`filters` 傳給模組（如 memory 的 `include_history`、code 的 `kind`）。回傳 URI + 模組 + L0 + 分數 + 命中片段 |
| `read(uri, level="l1"\|"l2", cursor?)` | 讀任一物件：code 符號原始碼、文件 section 全文、DB collection 的欄位與查詢語法、記憶事實。L2 可分段續取 |
| `browse(uri?)` | 列出某節點的子項（URI + L0）；不帶 uri 時列出各模組的根（repo、文件集合、DB source、記憶 scope） |

模組專屬工具只保留**無法用 search/read/browse 表達的能力**（查 DB、查關係圖、寫記憶、新增來源）。

#### 子 server 部署方式
- 預設：模組與 Gateway 同一程序（in-process mount），最簡單。
- 選配：某模組獨立成程序，Gateway 以 MCP proxy 方式掛載。對 agent 而言工具不變。用途：例如 code 模組改用 Go 實作時（呼應 G5）。

### 4.4 應用層與傳輸 adapter【決定：要有與傳輸方式無關的應用層；內部設計為提案】

**目的**：讓 L3 的工具不只能用 MCP 呼叫，也能快速接上 CLI、REST 或日後其他介面，而且**不必重寫** middleware、profile 過濾與錯誤格式。MCP 仍是 L2 使用的唯一介面（第 2 部：L2 ↔ L3 只走 MCP），CLI 與 REST 是給開發、測試、管理與腳本用的。

**分層**

```
  MCP adapter        CLI adapter         REST adapter（選配，預設關）
  (FastMCP，3 端點)   (python -m ctxserver.cli)  (FastAPI，/api/{profile})
        │                  │                    │
        └──────────────────┼────────────────────┘
                           ▼  invoke(name, args, ctx)
┌──────────────────────── 應用層（app/）─────────────────────────┐
│ ToolRegistry：所有工具的 ToolSpec（名稱、說明、參數模型、handler） │
│ Pipeline：request id → profile 檢查 → 參數驗證 → 並發上限 → 逾時 │
│           → handler → 回傳預算截斷 → 錯誤正規化 → 結構化 log      │
└───────────────────────────┬──────────────────────────────────┘
                            ▼
        Gateway 統一工具（search/read/browse/index_*）
        ＋ 各模組 handler 與專屬工具（db/code/memory/docs/state）
```

**依賴規則【提案】**（以 import-linter 之類的工具在 CI 檢查）
- `modules/`、`core/`、`app/` 不可 import `fastmcp`、`fastapi`、CLI 框架。
- `adapters/` 只能呼叫應用層的 `registry` 與 `invoke`，不可直接 import 模組或 L4。
- adapter 內不放業務邏輯：只做「傳輸格式 ↔ `invoke`」轉換、決定 profile、把錯誤轉成該傳輸的格式。

#### ToolSpec 與 ToolRegistry【提案】

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str                       # "db_query"；全系統唯一
    description: str                # 給 LLM 與 CLI --help 用
    params: type[BaseModel]         # Pydantic 模型；JSON Schema 由它產生，各 adapter 共用
    handler: Callable[[BaseModel, CallContext], Awaitable[Any]]
    module: str                     # "gateway" | "db" | "code" | ...
    mutates: bool = False           # 會改變狀態（code_edit、state_commit、source_remove…）；adapter 可據此提示
    timeout_seconds: float | None = None   # 不給用 gateway.tool_timeout_seconds

@dataclass
class CallContext:
    request_id: str
    profile: str                    # agent | state | admin
    transport: str                  # mcp-http | mcp-stdio | cli | rest
    max_tokens: int
    deadline: float                 # monotonic 時間

class ToolRegistry:
    def register(self, spec: ToolSpec) -> None: ...      # 名稱重複時啟動失敗
    def list(self, profile: str) -> list[ToolSpec]: ...  # 依 server.yaml 的 profiles 過濾
    async def invoke(self, name: str, args: dict, ctx: CallContext) -> ToolResult: ...
```

- Gateway 啟動時：先建立 registry、註冊 Gateway 統一工具，再對每個啟用且 `startup()` 成功的模組呼叫 `tools()`（見 7.0）並註冊。模組停用或啟動失敗時，它的工具不進 registry。
- `invoke` 一律回傳 `ToolResult = {ok: true, result, request_id}` 或 `{ok: false, error: {code, message, hint}, request_id}`；handler 以 `ToolError(code, message, hint)` 表達預期內錯誤，其他例外由 pipeline 轉成 `INTERNAL`。
- profile 外的工具一律回 `NOT_FOUND`（與不存在的工具相同，不透露工具是否存在）。profile 仍**不是**權限控管。
- 以 MCP proxy 掛載的外部模組（4.3「子 server 部署方式」）：Gateway 讀取對方的 `tools/list`，為每個工具產生一個 handler 是「轉呼叫遠端 MCP」的 ToolSpec，其餘流程相同。

#### MCP adapter（必有）
- 為每個 profile 建一個 FastMCP 實例，對 `registry.list(profile)` 的每個工具註冊一個薄包裝：用 `params` 的 JSON Schema 當 inputSchema，呼叫 `invoke`，把 `ToolResult` 轉成 MCP 結果（錯誤時 `isError: true`，內容為 `{code, message, hint}`）。
- 三個端點、stdio 的 `--profile` 行為與 4.3 相同；對 L2 而言沒有任何改變。

#### CLI adapter（必有）
給開發者與管理者用，不必再開 MCP Inspector。只有兩個通用指令，不為每個工具手寫子命令：

```bash
python -m ctxserver.cli tools [--profile admin]                       # 列出工具與參數
python -m ctxserver.cli call index_status --profile admin
python -m ctxserver.cli call search --arg query=發票稅率 --arg 'modules=["code","docs"]'
python -m ctxserver.cli call db_query --json '{"source": "erp_pg", "query": "select 1"}'
```

- 兩種模式：
  - **remote（預設）**：以 MCP client 連到執行中的 Gateway（`http://127.0.0.1:8600/{endpoint}`，端點依 `--profile` 對應）。不重複載入 embedding 模型與模組。
  - **`--local`**：在 CLI 程序內直接建立 registry 並 `invoke`，不需要 server 在跑。用於開發、測試與 server 起不來時的除錯；會載入模組與 provider，啟動較慢。資料一樣經 L4 Storage Gateway 存取，L4 沒有啟動時無法使用。
- `--arg k=v`：值先嘗試以 JSON 解析，失敗就當字串；與 `--json` 擇一。參數一律以 `params` 模型驗證，錯誤回 `INVALID_ARGUMENT`。
- 輸出：stdout 為 `ToolResult` 的 JSON（`--pretty` 縮排）；錯誤時 JSON 寫到 stderr。
- 結束碼：`0` 成功、`1` 工具錯誤、`2` 用法錯誤、`3` 連不上 Gateway（remote 模式）。
- 預設 profile 為 `admin`（CLI 的使用者是開發者／管理者）；`mutates=true` 的工具在互動終端機上先要求確認，`--yes` 略過。

#### REST adapter（選配，預設關閉）
給不會說 MCP 的腳本或其他服務使用。以 FastAPI 掛在同一個程序、同一個 port 的 `/api` 底下。

| 方法與路徑 | 說明 |
|---|---|
| `GET /api/{profile}/tools` | 該 profile 的工具清單（名稱、說明、參數 JSON Schema） |
| `POST /api/{profile}/tools/{name}` | body 為參數 JSON，回傳 `ToolResult`；header `X-Request-Id` 可帶入 request id |
| `GET /api/health` | Gateway 存活與各模組啟用狀態（不經過 profile） |

- `{profile}` 對應 MCP 的三個端點（`agent`、`state`、`admin`）。
- 錯誤碼對 HTTP 狀態【提案】：

| 錯誤碼 | HTTP |
|---|---|
| `INVALID_ARGUMENT` | 400 |
| `READONLY_VIOLATION`、`PATH_NOT_ALLOWED` | 403 |
| `NOT_FOUND` | 404 |
| `CONFLICT` | 409 |
| `SYNTAX_ERROR` | 422 |
| `SOURCE_UNAVAILABLE`、`MODULE_DISABLED` | 503 |
| `TIMEOUT` | 504 |
| `INTERNAL` | 500 |

- 只聽 `127.0.0.1`，不做驗證（與非目標一致）。若日後要對外開放，須先補上驗證，這不在本版範圍。
- 本版所有工具都是一次請求一次回應（長結果用 `next_cursor` 分頁），REST 不需要 SSE。

#### 新增一種介面的步驟
1. 在 `adapters/` 新增一個檔案，只依賴 `registry` 與 `invoke`。
2. 把錯誤碼對應到該介面的錯誤表示法。
3. 在 `server.yaml` 的 `gateway.adapters` 加開關。
4. 加入第 11 節的「adapter 一致性」測試。

## 5. 核心概念

### 5.1 統一 URI
每個可被取用的東西都有一個 URI，所有工具的輸入與輸出都用它串接：

| 模組 | 格式 | 範例 |
|---|---|---|
| db | `db://{source}/{schema}/{table}` | `db://erp_pg/public/orders` |
| code | `code://{repo}/{path}[#{symbol}]` | `code://billing/src/invoice.py#Invoice.total` |
| memory | `mem://{scope}/{id}` | `mem://project:billing/f_0192` |
| docs | `doc://{collection}/{path}[#p{page}]` | `doc://hr-policy/leave/2026.pdf#p3` |

### 5.2 分層內容 L0 / L1 / L2（借鑑 OpenViking）
| 層 | 內容 | 長度目標 | 產生方式 |
|---|---|---|---|
| L0 摘要 | 一句話說明是什麼 | ≤ 50 tokens | LLM（索引時） |
| L1 概覽 | 結構、重點、子項目清單 | ≤ 500 tokens | LLM 或規則（索引時） |
| L2 全文 | 原始內容（可分段取） | 不限，依 range 取 | 原文 |

目錄型節點（資料夾、repo、DB schema）的 L1 由子節點 L0 彙整而成，形成可往下鑽的樹。

**控制 LLM 成本【提案】**：大型 codebase 的符號數可達數十萬，不對每個符號呼叫 LLM。
- 符號（函式、類別）的 L0：以規則產生（簽名 + docstring 第一行）。
- 檔案、目錄、文件、section 的 L0/L1：才使用 LLM。
- L0/L1 以 content_hash 快取，內容沒變就不重算。

**L2 存放【提案】**：code 的 L2 直接讀 repo 原始檔（L4 `items.file_id` + `span`）；docs 解析後的 Markdown 以 L4 `save_content` 存入 `contents` 表，因為原始 PDF 等格式無法直接分段回傳。

### 5.3 混合檢索
`score = RRF(BM25 排名, 向量排名)`，取前 N 筆後可選用 cross-encoder rerank。
- BM25：L4 `search_fts`（SQLite FTS5；中文由 L4 以 jieba 斷詞）。
- 向量：L4 `search_vector`（sqlite-vec，暴力 KNN）。
- L3 Core 對兩路各取前 50 筆，以 RRF 合併，再視設定 rerank，最後依 item 去重。
- 篩選：所有檢索支援 `scope`（URI 前綴）篩選，例如只搜某個 repo。
- 規模界線：依 L4 規格，練習階段以 ≤ 300,000 個 chunk 為目標。

### 5.4 回傳預算
- 每個工具有 `max_tokens` 參數（預設 2,000，上限 8,000）。
- 超出時截斷，並回傳 `next_cursor` 讓 agent 續取。
- 搜尋結果預設只回 URI + L0 + 分數，agent 要細節再呼叫讀取工具。

### 5.5 Provider 抽象（全部本地執行）
所有模型都在本地執行，不呼叫雲端 API。**【決定】**

- `LLMProvider`：用於 L0/L1 摘要、記憶事實抽取。透過 **Ollama**（OpenAI 相容 API）呼叫本地模型。**【提案】** 預設 7–14B 級的指令模型（例如 Qwen 系列，需支援中文與 JSON 輸出），實際模型名稱寫在設定檔。介面保留 OpenAI 相容格式，日後要換雲端只改設定。
- `EmbeddingProvider`：**【提案】** 本地 `bge-m3`（多語、支援中文，1024 維），用 sentence-transformers 載入。
- `Reranker`：**【提案】** 本地 `bge-reranker-v2-m3`，可關閉。

**硬體假設【提案】**：一張 ≥ 12GB VRAM 的 GPU。沒有 GPU 時可降級為「摘要模式 = off」（見 5.6），只用規則摘要 + embedding 在 CPU 上跑。

### 5.6 本地 LLM 的吞吐控制
本地 LLM 一次只能處理少量請求，大 codebase 初次索引若每個檔案都摘要會非常慢。因此：
- **分優先級的工作佇列**：解析、切塊、embedding 先完成（索引立即可搜尋）；LLM 摘要是低優先級 job，背景慢慢補。L0/L1 尚未產生時，以規則摘要暫代（檔案 = 路徑 + 頂層符號清單；文件 = 標題 + 前 200 字）。
- **摘要模式**（設定檔 `summarize: full | lazy | off`）：
  - `full`：背景為所有檔案/文件產生 LLM 摘要。
  - `lazy`（**預設【提案】**）：只為目錄、文件、section 這類「導航節點」預先摘要；個別程式檔在第一次被讀取時才排入摘要 job。
  - `off`：只用規則摘要。
- **並發上限**：worker 對 Ollama 的同時請求數可設定（預設 2）。

## 6. 資料模型

所有資料表由 L4 定義與維護，見 第 4 部第 3.3 節。L3 各模組使用的表：

| L4 表 | 用途 | 使用模組 |
|---|---|---|
| `items` | 所有可取用物件（URI、L0、L1、樹狀結構） | 全部 |
| `contents` | 文件解析後的全文（L2） | docs |
| `chunks` + `chunks_fts` + `chunks_vec` | 檢索單位與全文/向量索引 | 全部 |
| `edges` | 呼叫圖、文件結構、FK、記憶取代關係 | code、docs、db、memory |
| `file_registry` | 外部 repo/文件的登記、雜湊、索引狀態（增量索引） | code、docs |
| `messages` | 短期記憶事件 | memory |
| `memory_facts` | 長期記憶事實（含時效） | memory |
| `jobs` | server 與 worker 之間的工作佇列 | 全部 |
| `conversations`、`runs`、`run_events`、`state_commits`、`checkpoints`、`checkpoint_writes` | L2 的 session、run、事件、checkpoint | state |
| `code_edits` | 程式碼修改紀錄（undo） | code |
| `file_asts` | 每個程式檔的 AST（必用） | code |

## 7. 模組規格

### 7.0 Module 介面

```python
class Module(Protocol):
    name: str                                   # "code"
    uri_scheme: str                             # "code"
    # 生命週期
    def startup(self, core: Core) -> None: ...
    def shutdown(self) -> None: ...
    # 給 Gateway 統一工具使用的 handler
    def search(self, req: SearchRequest) -> list[Hit]: ...   # 單一模組內檢索（Gateway 負責跨模組合併）
    def read(self, uri: str, level: str, cursor: str | None) -> ReadResult: ...
    def browse(self, uri: str | None) -> list[ItemSummary]: ...
    # 模組專屬工具：回傳與傳輸方式無關的 ToolSpec，由 Gateway 註冊進 ToolRegistry（見 4.4）
    def tools(self) -> list[ToolSpec]: ...
    # 索引（由 worker 呼叫）
    def index_jobs(self, config) -> list[Job]: ...
    def handle_job(self, job: Job, core: Core) -> None: ...
```

模組不直接對 L2 註冊任何東西，也不 import 任何傳輸框架（FastMCP、FastAPI、CLI 框架）；所有對外曝光都由 Gateway 與 4.4 的 adapter 決定。

模組在 `server.yaml` 中宣告與設定：

```yaml
storage: {url: http://127.0.0.1:8650/v1, timeout_seconds: 10, embedding_dim: 1024}   # L4 Storage Gateway；embedding_dim 啟動時與 L4 比對
gateway:
  transport: [http, stdio]              # MCP 的傳輸方式
  adapters:                             # 4.4；MCP adapter 一定啟用
    cli: {default_profile: admin, mode: remote}   # remote | local
    rest: {enabled: false, prefix: /api}
  tool_timeout_seconds: 30
  default_max_tokens: 2000
  allowed_roots: [/repos, /data/docs]   # 新增來源時，路徑必須在這些目錄底下
  listen: {host: 127.0.0.1, port: 8600}
  endpoints: {/mcp: agent, /state-mcp: state, /admin-mcp: admin}   # 
  profiles:
    agent:  [search, read, browse, db_query, code_symbol, code_overview, code_edit, memory_context, index_status]
    state:  [state_session_create, state_session_get, state_session_list, state_session_update,
             state_run_create, state_run_get, state_run_list, state_commit, state_events_read,
             state_checkpoint_get, state_checkpoint_list, state_thread_delete, memory_write, memory_list]
    admin:  ["*"]                       # 含 code_add_repo、docs_add、source_remove、index_refresh
  default_profile: agent                # stdio 未指定 --profile 時
providers:
  llm: {type: openai_compatible, base_url: http://ollama:11434/v1, model: qwen-instruct, max_concurrency: 2}
  embedding: {type: local, model: BAAI/bge-m3}
  reranker: {type: local, model: BAAI/bge-reranker-v2-m3, enabled: true}
summarize: lazy   # full | lazy | off
modules:
  db:
    enabled: true
    sources:
      - {name: erp_pg, type: postgresql, url: postgresql://..., schemas: [public]}
      - {name: crm_mysql, type: mysql, url: mysql://...}
      - {name: events_mongo, type: mongodb, url: mongodb://..., database: events}
      - {name: logs_es, type: elasticsearch, url: http://..., index_patterns: ["app-logs-*"]}
      - {name: cache_redis, type: redis, url: redis://..., key_patterns: ["session:*"]}
      - {name: kg_neo4j, type: neo4j, url: bolt://...}
  code:
    enabled: true
    repos:
      - {name: billing, path: /repos/billing, languages: [python, typescript], editable: true}   # editable 預設 false
  memory:
    enabled: true
  state:                                # 保存 L2 狀態，不做索引
    enabled: true
    max_checkpoint_mb: 10
  docs:
    enabled: true
    collections:
      - {name: hr-policy, path: /data/docs/hr}
```

### 7.1 DB 模組

必須支援多種類型的資料庫，不只關聯式。**【決定】**

**支援來源【提案】**（依資料模型分類，第一版實作前四類，後兩類列為擴充驗證）：

| 類別 | 資料庫 | 原生查詢語言 | 驅動 |
|---|---|---|---|
| 關聯式 | PostgreSQL、MySQL、SQL Server、SQLite | SQL | SQLAlchemy |
| 文件型 | MongoDB | find / aggregate（JSON） | pymongo |
| 搜尋引擎 | Elasticsearch / OpenSearch | Query DSL（JSON） | elasticsearch-py |
| 圖資料庫 | Neo4j | Cypher | neo4j driver |
| 鍵值（擴充） | Redis | 受限指令（GET、HGETALL、SCAN 等） | redis-py |
| 欄式／分析（擴充） | ClickHouse | SQL | clickhouse-connect |

#### DBAdapter 介面
每種資料庫實作一個 adapter，DB 模組本身不認識任何特定資料庫：

```python
class DBAdapter(Protocol):
    dialect: str                         # "sql:postgresql" / "mongodb" / "es" / "cypher" / "redis"
    def introspect(self) -> list[Collection]: ...   # 取得結構（表/collection/index/label/key pattern）
    def sample(self, collection, n) -> list[dict]: ...
    def validate_readonly(self, query) -> None: ... # 不合格丟出錯誤
    def execute(self, query, max_rows, timeout) -> QueryResult: ...
    def query_guide(self) -> str: ...    # 給 agent 看的查詢語法說明與範例
```

#### 統一的「集合（Collection）」概念
不同資料庫的結構對應成同一種 item：

| 資料庫 | Collection 對應 | 結構如何取得 |
|---|---|---|
| 關聯式 | 表 / view | 系統 catalog（欄位、型別、PK/FK、註解） |
| MongoDB | collection | **抽樣推斷**：取樣 N 筆文件（預設 200），統計欄位路徑、型別與出現率 |
| Elasticsearch | index（或 index pattern） | mapping |
| Neo4j | node label / relationship type | `db.schema.visualization()` 與屬性抽樣 |
| Redis | key pattern（設定檔指定） | 抽樣 key 的型別與結構 |

每個 collection 成為一個 item（`db://{source}/{namespace}/{collection}`），L1 = 欄位/屬性清單 + 型別 + 範例資料。關聯式的 FK、Neo4j 的關係型別寫入 `edges(rel=references)`。範例列數由每個 source 的 `sample_rows: 0–5` 設定（預設 3；含敏感資料的來源可設 0）。**【提案】** 資料本身**不索引**，查詢時即時取得。

#### 查詢方式：使用各資料庫的原生語言【提案】
`db_query` 接收**該 source 的原生查詢語言**，而不是自創一套統一查詢語言。理由：LLM 對 SQL、MongoDB 查詢、ES DSL、Cypher 都已熟悉；自創語言表達力不足，agent 也得重新學。為了讓 agent 知道該寫哪種語法，`read(db://...)` 的回傳包含 `dialect` 與該 adapter 的 `query_guide()`（語法提示與 1–2 個範例）。

**透過 Gateway 統一工具提供的能力**
- 找相關的表/collection：`search(query, modules=["db"])`，回傳附 `dialect`
- 看結構與查詢語法：`read("db://{source}/{namespace}/{collection}")`
- 列出所有來源與 collection：`browse("db://")`、`browse("db://{source}")`

**專屬工具**

| 工具 | 說明 |
|---|---|
| `db_query(source, query, max_rows=100)` | 以該 source 的原生語言執行唯讀查詢；`query` 為字串（SQL/Cypher）或 JSON 物件（MongoDB、ES、Redis） |

DB 來源只能在 `server.yaml` 設定（含連線密碼，以環境變數注入），**不提供以工具新增 DB 來源**。

所有類型的結果都正規化成同一格式：`{columns?, rows: [dict], row_count, truncated, next_cursor?}`。巢狀文件保留 JSON 結構，超出 `max_tokens` 時截斷。

#### 唯讀保證（每種 adapter 都要做到三層）
1. **帳號層**：設定檔要求使用唯讀帳號或角色（文件明確說明）。
2. **驗證層**（`validate_readonly`）：

   | 類別 | 規則 |
   |---|---|
   | SQL | 以 `sqlglot` 解析，只允許單一 SELECT / WITH（不含寫入子句） |
   | MongoDB | 只允許 `find`、`aggregate`、`count`、`distinct`；aggregate 禁止 `$out`、`$merge` |
   | Elasticsearch | 只允許 `_search`、`_count`；禁止 script 型查詢 |
   | Cypher | 以 `EXPLAIN` 取得查詢類型，只接受唯讀（`r`）；另拒絕 `CALL dbms.*`、`LOAD CSV` |
   | Redis | 指令白名單（GET、MGET、HGET、HGETALL、LRANGE、SMEMBERS、ZRANGE、TYPE、TTL、SCAN） |

3. **執行層**：唯讀交易或唯讀 session（若資料庫支援），加上 timeout（預設 10 秒）與筆數上限。

一個 source 連線失敗時，只有該 source 不可用，不影響其他 source 與其他模組。

### 7.2 Code 模組

**支援語言【提案】**：Python、TypeScript/JavaScript、Java、Go（tree-sitter）。

**索引流程**：
1. 掃描 repo，以 `git ls-files` 列檔、尊重 `.gitignore`。
2. 以 content_hash 比對，只處理變動檔案（G4）。觸發方式：定時比對 git HEAD；也可由 git hook 呼叫寫入 job。
3. tree-sitter 解析檔案，**把 AST 存入 L4 `file_asts`**（必用，格式見下方「AST 的儲存方式」）；抽出符號（模組、類別、函式、方法）成為 item，每個符號的原始碼為 chunk。content_hash 與 `file_asts` 相同的檔案不重新解析。
4. 抽出關係寫入 edges：`imports`、`inherits`、`calls`（以名稱解析，盡力而為，已知會漏動態呼叫）。
5. 檔案 L0/L1：LLM 摘要；目錄與 repo 的 L1 由子項彙整。
6. 計算符號重要度（edges 上的 PageRank，借鑑 Aider repo map），存於 `meta.rank`。

**透過 Gateway 統一工具提供的能力**
- 搜尋符號與程式碼：`search(query, modules=["code"], filters={kind})`；`mode="exact"` 以 ripgrep 對已登記的 repo 做字串/正規式比對
- 讀符號原始碼或檔案：`read("code://...", level="l2")`；回傳附 `file_hash`（磁碟上目前的內容 hash），供 `code_edit` 的 `expected_hash` 使用
- 瀏覽 repo 目錄：`browse("code://{repo}/{dir}")`

**專屬工具（agent profile）**

| 工具 | 說明 |
|---|---|
| `code_symbol(uri, relations=["callers","callees"], depth=1)` | 取符號定義與指定方向的關係（callers、callees、imports、inherits、subclasses） |
| `code_overview(uri)` | repo 或目錄的 repo map：結構 + 依 rank 排序的重要符號簽名 |
| `code_edit(uri, op, new_code?, new_name?, expected_hash?, dry_run=false, edit_id?)` | 以 AST 精準修改程式碼，詳見下方「以 AST 精準修改程式碼」 |

#### AST 的儲存方式【決定：AST 必須存入 L4；格式與用法為提案】

**每個程式檔的 AST 都存入 L4 `file_asts`**（一檔一筆，綁定解析當下的 `content_hash`）：
- **寫入時機**：worker 索引時（每次解析後）；server 在 `code_edit` 寫入檔案後立即寫入新的 AST，不等重新索引。
- **格式**：`json_zlib`。只存**具名節點**（tree-sitter 的 named node，略過括號、逗號等匿名 token），每個節點為 `{type, field?, start_byte, end_byte, start_point, end_point, children}`；另存檔案層級的 `has_errors`（有 `ERROR` 或 `MISSING` 節點）與 `node_count`。【提案】只存具名節點可讓體積少一半以上；壓縮後預估約為原始碼大小的 1–3 倍。
- **一致性**：`file_asts.content_hash` 與磁碟上的檔案 hash 不同時，該筆 AST 視為過期，**一律不用**，改為重新解析並覆寫。因此 AST 過期只會變慢，不會改錯。
- **限制**：存下來的是 JSON，無法還原成 tree-sitter 的樹物件；需要「解析 → 修改 → 再解析」的步驟（如語法驗證）仍在記憶體中以 tree-sitter 執行。

**用途**
| 用途 | 怎麼用 |
|---|---|
| `code_edit` 定位 | hash 相符時，直接在存下來的 AST 中依限定名稱找節點的 byte 範圍，不必重新解析 |
| 增量索引 | content_hash 沒變的檔案跳過解析 |
| 語法錯誤清單 | `index_status` 列出 `has_errors=1` 的檔案（L4 `list_ast_errors`） |
| 離線分析 | 統計、結構查詢等，可直接讀 L4，不必再掃 repo |

除 AST 本身外，從 AST 萃取的結果另外存成以下形式，供檢索與關係查詢使用：

| 從 AST 萃取的東西 | L4 位置 |
|---|---|
| 符號（模組、類別、函式、方法） | `items`（`kind=symbol`）：URI、`parent_uri`、`span`、`l0`（簽名 + docstring 首行）、`metadata`（語言、簽名、`rank`） |
| 檔案、目錄、repo 樹狀結構 | `items`（`kind=file / dir / repo`），以 `parent_uri` 串接 |
| 每個符號的原始碼 | `chunks` + `chunks_fts` + `chunks_vec` |
| `calls`、`imports`、`inherits` 關係 | `edges` |
| 檔案本身與 hash | `file_registry`（`source_type=external`） |
| 符號完整原始碼（L2） | 不存；以 `items.file_id` + `span` 直接讀 repo 檔案 |
| 修改前內容、diff（供復原） | `code_edits`（第 4 部 3.3 (13)） |
| AST 本身 | `file_asts`（第 4 部 3.3 (14)） |

server 另可用程序內的快取（L3 Core 的 LRU，鍵 = 絕對路徑 + content_hash）保留最近解析過的 tree-sitter 樹物件，避免同一檔案連續修改時重複解析；這只是最佳化，不影響正確性。

#### 以 AST 精準修改程式碼【決定：要有；設計細節為提案】

**目的**：讓 agent 以「符號」為單位修改程式碼（例如「把 `Invoice.total` 的主體換掉」），而不是以行號或字串比對，避免改錯位置、改到一半造成語法錯誤。

**可修改的範圍**
- 只有 `editable: true` 的 repo（`server.yaml` 或 `code_add_repo(editable=true)` 設定，預設 false）；否則回傳 `READONLY_VIOLATION`。
- 只能修改 repo 內、被 git 追蹤（`git ls-files`）且屬於支援語言的檔案；否則回傳 `PATH_NOT_ALLOWED`。
- 不做 git commit / push，修改留在 working tree。

**操作（`op`）**

| op | 對象 | 行為 |
|---|---|---|
| `replace` | 符號 | 以 `new_code` 取代整個符號（含 decorator、簽名、docstring） |
| `replace_body` | 函式、方法、類別 | 只取代主體，保留簽名與 decorator |
| `insert_before` / `insert_after` | 符號或檔案 | 在符號前／後以同層級插入 `new_code`；對象是檔案時插在檔頭（import 區塊之後）／檔尾 |
| `delete` | 符號 | 刪除符號，含其 decorator 與緊鄰上方的註解 |
| `rename` | 符號 | 把定義改名為 `new_name`，並修改參照：同檔案中指向它的識別字，加上 `edges`（`calls`、`imports`、`inherits`，方向 in）指到它的其他檔案中的對應識別字。與 `calls` 解析一樣是盡力而為，會漏掉動態呼叫與字串參照；回傳中以 `warnings` 提醒 |
| `undo` | `edit_id` | 還原某次修改（含 rename 的所有檔案）；只在每個檔案目前的 hash 都等於該次修改後的 hash 時才允許，否則 `CONFLICT` |

**處理流程**（每次呼叫都走完，`dry_run=true` 在第 5 步停下）
1. **定位**：由 `items` 取得符號所在檔案，讀檔並計算 hash。hash 與 `file_asts.content_hash` 相同時，直接在存下來的 AST 中依限定名稱（如 `Invoice.total`）找節點；不同時**重新以 tree-sitter 解析**並覆寫 `file_asts`，再找節點。不直接使用 `items` 中可能過期的 `span`。找不到時回傳 `NOT_FOUND`；同名有多個時回傳 `INVALID_ARGUMENT` 並列出候選的行號。
2. **並行檢查**：若有給 `expected_hash`（取自 `read(code://..., level="l2")` 回傳的 `file_hash`），與磁碟上目前的 hash 不同時回傳 `CONFLICT`，不修改。同一檔案的修改在 server 內以檔案鎖序列化。
3. **套用**：依節點的 byte 範圍替換；`new_code` 自動重新縮排到目標節點的縮排層級；保留原檔的編碼與換行符號（LF / CRLF）。`new_code` 上限 100 KB。
4. **語法驗證**：重新解析修改後的整個檔案，若出現原本沒有的 `ERROR` 或 `MISSING` 節點，回傳 `SYNTAX_ERROR`（附行號與該段內容），不寫入。
5. **預覽**：產生 unified diff。`dry_run=true` 時到此為止，只回傳 diff。
6. **寫入**：寫到同目錄的暫存檔後以 `os.replace` 原子替換。`rename` 涉及多檔時先全部完成第 1–5 步才開始寫；寫入途中失敗則用修改前內容還原已寫入的檔案，不留下改一半的狀態。
7. **記錄、更新 AST、排入重新索引**：以一次 L4 `batch` 寫入（第 4 部 5.4）：`record_code_edit`（每個被修改檔案的修改前內容、前後 hash、diff，一次操作共用一個 `edit_id`，供 `undo` 使用，保留 30 天）、以第 4 步產生的新樹 `save_ast`（新的 hash）、為每個被修改檔案 `enqueue_job`（最高優先 priority 0 的索引 job）。這個 batch 失敗時（例如 L4 不可用），以修改前內容還原第 6 步寫入的檔案並回 `SOURCE_UNAVAILABLE`，確保「檔案改了就一定有 undo 紀錄」。
8. **重新索引**：索引完成前 `search` 可能還看到舊內容；但再次 `code_edit` 不受影響，因為 `file_asts` 已是新版。

**回傳**：`{edit_id, diff, files: [{path, before_hash, after_hash}], reindex: "queued", warnings}`；`dry_run` 時沒有 `edit_id`。diff 超過 `max_tokens` 時截斷，並附各檔案的增減行數。

**專屬工具（admin profile）：新增來源**

| 工具 | 說明 |
|---|---|
| `code_add_repo(name, path, languages?, branch?, editable=false)` | 登記一個新 repo（伺服器上的本地路徑，必須在 `allowed_roots` 內，且為 git repo）。`editable=true` 才允許 `code_edit` 修改此 repo。透過 L4 `register_external_file` 登記檔案（不複製），排入索引 job，立即回傳 `{repo_uri, job_count}`；索引進度以 `index_status` 查看 |

新增的 repo 以 L4 `save_json("sources", ...)` 保存，重啟後保留；`server.yaml` 中的 repo 與以工具新增的 repo 合併使用。

### 7.3 Memory 模組

**範圍（scope）**：`session:{id}`、`user:{id}`、`project:{name}`。由呼叫端傳入字串識別，本版不驗證。

**短期記憶**（L4 `messages` 表）：session 內的事件流，例如使用者指示、決策、工具結果摘要。依 session 保留，預設 30 天後清除。**【提案】** 只清除**已整併**、且 `metadata.source` 不是 `user` 的事件；使用者指示（`source=user`）永久保留，供 L1 重開舊 session 時顯示（第 2 部 10.1）。

**長期記憶**（L4 `memory_facts` 表，借鑑 Graphiti 的時序事實）：陳述、相關實體、`valid_from`、`invalid_at`、來源事件、信心值。事實同時寫入 `items` 與 chunks，與其他模組共用檢索。
- **整併（consolidation）**：MCP 沒有明確的「session 結束」訊號，因此 **【提案】** 在以下任一條件觸發：同一 session 累積 20 個未整併事件，或該 session 閒置 30 分鐘（worker 定時檢查）。由 LLM 從短期事件抽出事實。
- **衝突處理**：新事實與既有事實語意相近且矛盾時，呼叫 L4 `invalidate_fact`（設 `invalid_at` 並寫入 `supersedes` 邊），不刪除。
- 檢索預設只回 `invalid_at IS NULL` 的事實。

**工具**

| 工具 | 說明 |
|---|---|
| `memory_write(scope, content, kind="event"\|"fact", metadata?)` | 寫入事件（短期）或明確事實（長期）。`metadata` 為 JSON 物件，原樣保存（L2 用它標記 `source`、`run_id`、`message_kind`、`ts`）。**只在 `/state-mcp`**：記憶寫入由 L2 自動處理，agent 不直接寫 |
| `memory_list(scope, kind?, metadata_filter?, after_id?, limit=100)` | 依時間順序列出某 scope 的短期事件；`metadata_filter` 對 metadata 做鍵值相等比對。L2 用來讀回使用者指示。**只在 `/state-mcp`** |
| `memory_context(session_id, user_id?, project?)` | session 開始時呼叫，回傳精簡的「目前已知」摘要（≤ 1,000 tokens） |

記憶檢索使用 Gateway 的 `search(query, modules=["memory"], scope="mem://project:billing", filters={"include_history": false})`；讀取單一事實與其取代歷史用 `read("mem://...")`。

#### Checkpointer

L2 的 LangGraph checkpoint 由 **state 模組（7.6）** 保存。L2 的 `StateStore.checkpointer()` 自己實作 LangGraph `BaseCheckpointSaver`，經 `state_commit`、`state_checkpoint_get`、`state_checkpoint_list`、`state_thread_delete` 存取。L4 的 `checkpoints`、`checkpoint_writes` 表與 LangGraph 官方 SQLite checkpointer 的欄位對齊（第 4 部 3.3 (11)(12)）。

### 7.4 Docs 模組

**支援格式【提案】**：PDF、DOCX、PPTX、XLSX、HTML、Markdown、TXT。以 Docling 解析成結構化 Markdown（保留標題階層、表格、頁碼）。掃描型 PDF 走 Docling 的 OCR。

**索引流程**：
1. 依 collection 掃描資料夾，用 content_hash 做增量。
2. 解析後依標題階層切成 section item（父子關係 = 文件結構），section 內再切 chunk（約 500 tokens、重疊 50）。
3. 產生 section 與文件的 L0/L1；資料夾與 collection 的 L1 由子項彙整。

**透過 Gateway 統一工具提供的能力**
- 搜尋：`search(query, modules=["docs"], scope="doc://hr-policy")`
- 讀概覽或全文：`read("doc://...", level="l1"|"l2", cursor?)`
- 瀏覽集合與文件結構：`browse("doc://")`、`browse("doc://{collection}/{path}")`

**專屬工具（admin profile）：新增來源**

| 工具 | 說明 |
|---|---|
| `docs_add(collection, path?, file_name?, content_base64?)` | 兩種用法擇一：①`path`：登記伺服器上的檔案或資料夾（必須在 `allowed_roots` 內），不複製，之後該資料夾的新增/修改會被增量索引；②`file_name` + `content_base64`：上傳單一檔案（上限 20 MB），透過 L4 `save_file` 存入 `storage/files/docs/`。collection 不存在時自動建立。立即回傳 `{uris, job_count}` |

新增的 collection 同樣保存在 L4 的 `sources`。

### 7.5 工具總表

| 提供者 | 工具 | `/mcp`（agent） | `/state-mcp`（state） | `/admin-mcp`（admin） |
|---|---|:-:|:-:|:-:|
| Gateway | `search` | ✓ | | ✓ |
| Gateway | `read` | ✓ | | ✓ |
| Gateway | `browse` | ✓ | | ✓ |
| Gateway | `index_status(module?)`：索引進度、job 統計、最近錯誤、外部 DB 連線狀態 | ✓ | | ✓ |
| Gateway | `index_refresh(uri_prefix)`：手動觸發重新掃描/索引某 repo、目錄或文件集合 | | | ✓ |
| Gateway | `source_remove(uri_prefix)`：移除以工具新增的 repo 或文件集合（刪除索引；外部原始檔不刪） | | | ✓ |
| db | `db_query` | ✓ | | ✓ |
| code | `code_symbol` | ✓ | | ✓ |
| code | `code_overview` | ✓ | | ✓ |
| code | `code_edit`（L2 對 `dry_run=false` 要求核准） | ✓ | | ✓ |
| code | `code_add_repo` | | | ✓ |
| memory | `memory_context` | ✓ | | ✓ |
| memory | `memory_write`、`memory_list` | | ✓ | ✓ |
| state | 12 個 `state_*`（7.6） | | ✓ | ✓ |
| docs | `docs_add` | | | ✓ |
| **合計** | | **9** | **14** | **27** |

原本各模組的 `*_search`、`*_read`、`*_browse`、`db_describe` 由 Gateway 的 `search` / `read` / `browse` 取代。

### 7.6 State 模組（保存 L2 執行狀態）

**用途**：保存 L2 的 session、run、SSE 事件與 LangGraph checkpoint，讓 L2 不必連 L4 也能在重啟後恢復、讓 L1 斷線後補送事件。這個模組**不做索引、不參與檢索**：沒有 URI scheme，`search`、`read`、`browse` 不會分派到它；工具只出現在 `/state-mcp` 與 `/admin-mcp`。

**工具與對應的 L4 方法**（L4 方法見第 4 部 4.10、4.12）

| 工具 | 說明 | L4 方法 |
|---|---|---|
| `state_session_create(meta)` | 建立 session，回傳 `{session_id}` | `create_session` |
| `state_session_get(session_id)` | 取得 `{session_id, meta, created_at, updated_at}`；不存在回 `NOT_FOUND` | `get_session` |
| `state_session_list()` | 依 `updated_at` 新到舊；每筆附 `latest_run` 與 `pending_approvals`（含子 run） | `list_sessions` |
| `state_session_update(session_id, meta)` | 取代 `meta` | `update_session` |
| `state_run_create(run)` | 建立 run 記錄，回傳 `{run_id}` | `create_run` |
| `state_run_get(run_id)` | 取得 run 記錄 | `get_run` |
| `state_run_list(session_id?, status?)` | `status` 可為字串或陣列（重啟復原時用） | `list_runs` |
| `state_commit(commit_id, run_id, run_fields?, events[], checkpoint?, writes[])` | 單一交易：更新 run、附加事件、存 checkpoint 與 pending writes；回傳 `{seqs}`。同一 `commit_id` 重送時直接回傳第一次的 `seqs` | `commit_run_state` |
| `state_events_read(run_id, after_seq, limit=500)` | 讀 `after_seq` 之後的事件，依 `seq` 遞增 | `read_run_events` |
| `state_checkpoint_get(thread_id, checkpoint_ns="", checkpoint_id?)` | 不給 id 取最新；含 pending writes | `get_checkpoint` |
| `state_checkpoint_list(thread_id, checkpoint_ns?, before?, limit?)` | 新到舊；不含 pending writes | `list_checkpoints` |
| `state_thread_delete(thread_id)` | 刪除該 thread 的 checkpoint 與 writes（事件與 run 保留） | `delete_checkpoint_thread` |

**資料格式**
- `events[]`：`{type, ts, data}`；`seq` 由 L4 在交易內指定（該 run 目前最大值 + 1），L2 不自己編號。
- `checkpoint`：`{thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint_b64, metadata}`。
- `writes[]`：`{thread_id, checkpoint_ns, checkpoint_id, task_id, task_path?, idx, channel, type, value_b64}`；`idx` 正負的覆寫規則依 L4 3.3 (12)。
- blob 以 base64 傳輸；L3 把它包成 `{"$b64": ...}` 直接轉給 L4（第 4 部 5.3），**不解碼、不解讀內容**，L3 不需要安裝 LangGraph。大小檢查以 base64 長度換算。

**規則**
- 單一 checkpoint 解碼後 ≤ `max_checkpoint_mb`（預設 10 MB；L2 自己的上限是 4 MB，見第 2 部 15.3），超過回 `INVALID_ARGUMENT`。base64 格式錯誤也回 `INVALID_ARGUMENT`。
- `state_commit` 對應 L4 的單一方法 `commit_run_state`，任何一部分失敗，全部不寫入（L4 交易回滾），回傳錯誤讓 L2 帶同一 `commit_id` 重試。
- `run_id` 不存在回 `NOT_FOUND`。
- 效能目標：`state_commit` 本機 p95 < 100 ms（第 2 部 15.4）。
- 保留：本版不自動清除 session、run、事件（第 5 部 5.2 P2）。

## 8. 傳輸與部署

- 傳輸：Streamable HTTP（集中部署）與 stdio（本機開發）都支援。另有 CLI（`python -m ctxserver.cli`）與選配的 REST（`/api`，同一個 port），兩者與 MCP 共用同一個應用層（見 4.4）。
- **練習階段的部署**：L1、L2、L3、L4 在同一台使用者電腦（Windows 或 macOS）。L3 Gateway 聽 `127.0.0.1:8600`，L4 Storage Gateway 聽 `127.0.0.1:8650`。L3 可直接以 Python 執行（`python -m ctxserver.server`、`python -m ctxserver.worker`），或用 Docker Desktop 跑下列 Compose。L3 的程序不需要存取 `storage/`。
- 部署【提案】：Docker Compose 包含 `storage`（L4 Gateway，見第 4 部）、`server`、`worker`、`ollama`（掛 GPU）。只有 `storage` 掛載 `storage/` volume（必須在本機磁碟）；`server`、`worker` 以 `http://storage:8650/v1` 連 L4。repo 與文件資料夾要以相同路徑掛載到 `storage`、`server`、`worker` 三個容器（L4 的 `detect_changes` 要讀檔案算 hash）。embedding 模型在 worker 載入；server 查詢時也需要 embedding，**【提案】** server 同樣載入同一模型，或改呼叫 worker 提供的小型 embedding HTTP 端點，由實作者評估記憶體後決定。
- 設定：單一 `server.yaml`，敏感值（DB 密碼、API key）以環境變數注入。

## 9. 可觀測性
- 結構化 JSON log：每次工具呼叫記錄工具名、參數摘要、耗時、回傳 token 數、錯誤。
- `index_status` 工具與 worker log 回報索引狀況。
- OpenTelemetry tracing 為選配。

## 10. 錯誤處理
- 工具錯誤一律由應用層 pipeline 正規化為 `{code, message, hint}`，再由各 adapter 轉成該傳輸的格式（MCP 錯誤結果、CLI 結束碼、REST HTTP 狀態，見 4.4），含可讀訊息與建議下一步（例如「collection 不存在，請先用 search(modules=["db"])」）。
- 錯誤碼【提案】：`NOT_FOUND`、`INVALID_ARGUMENT`、`READONLY_VIOLATION`、`SOURCE_UNAVAILABLE`、`TIMEOUT`、`PATH_NOT_ALLOWED`、`MODULE_DISABLED`、`CONFLICT`（`code_edit` 的檔案已被他人修改）、`SYNTAX_ERROR`（`code_edit` 修改後語法不正確，未寫入）、`INTERNAL`（未預期的例外；訊息不含堆疊，堆疊只寫 log）。
- 外部 DB 連線失敗不影響其他模組。
- L4 Storage Gateway 連不上、或回 `STORAGE_BUSY` / `TIMEOUT` 並經 `StorageClient` 自動重試後仍失敗時，工具回 `SOURCE_UNAVAILABLE`（hint：請確認 L4 Storage Gateway 已啟動）。L4 錯誤碼的完整對應見第 4 部 5.6。
- Worker job 失敗重試 3 次（指數退避），之後標記 failed 並保留錯誤。

## 11. 驗收與評估

### 功能驗收
- 四模組可在設定檔中各自開關，關閉的模組其專屬工具不出現，且 `search` / `browse` 不再回傳該模組的結果。
- Gateway：`read` / `browse` 對四種 URI scheme 都能正確分派；未知 scheme 回傳 `NOT_FOUND`。
- Gateway：`search` 不指定 modules 時，同一個問題能同時回傳 code、docs、db 的結果，且一個模組逾時或失敗時其餘結果照常回傳（並在回應中標示失敗的模組）。
- Gateway：`/mcp` 只看到 9 個工具；`/state-mcp` 14 個；`/admin-mcp` 27 個。
- 應用層與 adapter（4.4）：
  - ①adapter 一致性：同一組工具與參數經 MCP、CLI（`--local` 與 remote）、REST 呼叫，回傳的 `result` 與錯誤 `code` 完全相同；
  - ②三種 adapter 的 `tools` 清單在每個 profile 下與 MCP 端點的工具數相同（9／14／27）；
  - ③呼叫 profile 外的工具，三種 adapter 都回 `NOT_FOUND`；
  - ④逾時、`max_tokens` 截斷與 log 每次呼叫只發生一次（不因 adapter 重複套用）；
  - ⑤handler 拋出未預期例外時回 `INTERNAL`，回應不含堆疊；
  - ⑥依賴檢查：`modules/`、`core/`、`app/` 沒有 import `fastmcp`、`fastapi` 或 CLI 框架；
  - ⑦REST 關閉時 `/api` 回 404；CLI remote 模式在 Gateway 未執行時結束碼為 3。
- `code_edit`（每種支援語言都跑一次）：
  - ①`replace_body` 後只有該符號主體改變，檔案其他位元組不變（含 CRLF 換行與非 ASCII 註解）；
  - ②`new_code` 有語法錯誤時回傳 `SYNTAX_ERROR`，檔案內容與修改時間都不變；
  - ③給錯的 `expected_hash` 回傳 `CONFLICT`；
  - ④`dry_run=true` 只回傳 diff，檔案不變、`code_edits` 無新紀錄；
  - ⑤`undo` 後檔案與修改前逐 byte 相同；修改後檔案又被別人改過時 `undo` 回傳 `CONFLICT`；
  - ⑥`rename` 跨 3 個檔案時，模擬第 2 個檔案寫入失敗，三個檔案都維持原狀；
  - ⑦`editable: false` 的 repo 回傳 `READONLY_VIOLATION`；
  - ⑧索引過期（檔案被外部插入 10 行、尚未重新索引）時仍能改到正確的符號；
  - ⑨修改後該檔案的索引 job 以 priority 0 排入，完成後 `search` 找得到新內容；
  - ⑩【AST】修改後 `file_asts.content_hash` 立即等於新檔案的 hash；把 `file_asts` 竄改成錯誤的節點位置但保留舊 hash、再從外部改檔，`code_edit` 仍改到正確位置（證明過期 AST 不被使用）。
- AST 儲存：索引一個 repo 後，每個支援語言的檔案在 `file_asts` 都有一筆、hash 與檔案相符；故意放一個語法錯誤的檔案，`index_status` 會列出它；未變動的檔案重新索引時不重新解析。
- State 模組（以第 2 部的 `L3McpStateStore` 執行）：
  - ①`state_commit` 以同一 `commit_id` 送兩次，事件只寫入一次，兩次回傳相同 `seqs`；
  - ②`state_commit` 中途失敗（模擬 L4 例外）時，run 欄位、事件、checkpoint 都沒有寫入；
  - ③`seq` 在每個 run 內從 1 開始連續遞增；
  - ④用 L2 的 saver 跑 LangGraph 圖：`interrupt` 後重啟 L2 再繼續、`get_state_history` 步數正確、從舊 checkpoint 改狀態後重跑形成分支且原分支可讀、節點拋例外時已完成節點的 writes 被保存、sync 與 async 都通過；
  - ⑤`/mcp` 看不到任何 `state_*`、`memory_write`、`memory_list`；
  - ⑥`memory_list(scope, metadata_filter={"source": "user"})` 依時間順序回傳 L2 寫入的使用者指示，執行 `purge_messages` 之後仍在。
- `code_add_repo` / `docs_add`：路徑在 `allowed_roots` 外時回傳 `PATH_NOT_ALLOWED`；新增後可在 `index_status` 看到 job，完成後可被 `search` 找到；重啟後來源仍在。
- `source_remove`：移除後該前綴的索引全部消失，外部原始檔不受影響。
- 修改 repo 中一個檔案後，只有該檔相關的 item 被重新索引。
- `db_query` 對每種 adapter 都拒絕寫入型查詢（SQL 的 INSERT/UPDATE/DELETE/DDL 與多陳述、MongoDB 的 `$out`/`$merge`、Cypher 的 CREATE/MERGE/DELETE 等、Redis 白名單外指令）。每種 adapter 都要有這組拒絕測試。
- 同一個自然語言問題，`search(modules=["db"])` 能跨關聯式與 NoSQL 來源找出相關 collection。
- 在沒有 GPU、`summarize: off` 的設定下，系統仍能完整索引並搜尋。
- 所有工具回傳不超過 `max_tokens`。
- L4 中斷：停掉 L4 Storage Gateway 時，需要 L4 的工具都回 `SOURCE_UNAVAILABLE`，server 與 worker 不當機；L4 恢復後不需重啟 L3 即恢復正常，worker 繼續領工作。
- 索引原子性：worker 寫入某個檔案的 batch 中途失敗時，該檔案的 item、chunks、edges、AST 維持舊版，不會只更新一部分。
- 只透過 L4：L3 的程式碼與設定中沒有 SQLite 路徑或 `storage/` 路徑，只有 L4 Gateway 的 URL。

### 檢索品質評估【提案】
- 準備一個中型開源 repo + 一組文件 + 一個範例 DB 作為測試語料。
- 每個模組寫 20–30 題「問題 → 正確 URI」，量測 Recall@5 與 MRR。
- 比較：只用向量 vs 混合檢索 vs 混合 + rerank。

### 效能目標【提案，練習階段參考值】
- 搜尋類工具 p95 < 1.5 秒（不含 rerank）。
- 10 萬行程式碼的 repo 初次索引 < 30 分鐘（不含 LLM 摘要時可大幅縮短）。

## 12. 專案結構【提案】

```
mcp-context-server/
├─ server.yaml
├─ src/ctxserver/
│  ├─ app/         # 【4.4】ToolSpec、ToolRegistry、pipeline（middleware）、錯誤正規化
│  ├─ adapters/    # 【4.4】mcp.py、cli.py、rest.py：只依賴 app/
│  ├─ gateway/     # profile、URI router、統一工具、跨模組合併
│  ├─ core/        # uri, retrieval（RRF、rerank）, budget, providers, 程序內快取, StorageClient 的建立與錯誤對應
│  ├─ modules/
│  │  ├─ db/
│  │  ├─ code/
│  │  ├─ memory/
│  │  ├─ docs/
│  │  └─ state/     # 保存 L2 狀態
│  ├─ server.py    # 啟動 Gateway（MCP adapter，選配 REST adapter）
│  ├─ cli.py       # `python -m ctxserver.cli` 入口
│  └─ worker.py    # 索引 worker 入口
├─ eval/           # 檢索評估語料與腳本
└─ tests/
```

## 13. 建議實作順序【提案】
1. Core（URI、混合檢索、budget、provider）+ 接上 L4（開發時先用 `LocalStorageClient`，L4 Gateway 完成後改用 `StorageClient`）+ 應用層（ToolRegistry、pipeline）+ Gateway 骨架（router、search/read/browse）+ MCP 與 CLI adapter + worker 骨架。REST adapter 有需要時再加
2. Docs 模組：最直接驗證 L0/L1/L2 與混合檢索
3. Code 模組（先做索引與查詢，再做 `code_edit`）
4. DB 模組
5. Memory 模組：依賴最多 LLM 判斷，放最後

state 模組不依賴其他模組，應在第 1 步完成後**最先**做（L2 要靠它保存狀態）；全系統順序見第 5 部 5.3。

## 14. 留給實作者決定
- embedding 在 server 端的提供方式（見第 8 節）。
- `calls` 關係的名稱解析策略細節（`rename` 找參照時沿用同一套）。
- `code_edit` 各語言「主體」節點的對應（如 Python `block`、TypeScript `statement_block`）與 `delete` 時「緊鄰註解」的判定規則。
- chunk 大小、RRF 參數等檢索超參數（以第 11 節評估結果調整）。
- 測試框架與 CI 設定。
- CLI 框架（Typer、Click 或 argparse）與 REST adapter 是否在練習階段實作。
- 實際使用的本地 LLM 型號（需能穩定輸出 JSON 與中文）。
- LangGraph 版本由 L2 鎖定；L3、L4 只需維持 checkpoint schema 相容。
- MongoDB 抽樣推斷 schema 的取樣數與「欄位出現率」門檻。
- 各 adapter 的整合測試環境（建議以 Docker Compose 起各資料庫的測試容器）。

---

# 第 4 部　L4 儲存層（Storage Layer）與 L4 Storage Gateway

- 範圍：L4 的資料結構、`StorageManager` 的方法、對 L3 提供服務的 L4 Storage Gateway（HTTP）、L3 使用的 `StorageClient`。
- **L4 是獨立程序，只給 L3 用。【決定】** L4 Storage Gateway 是唯一開啟 SQLite 與 `storage/` 的程序；L1、L2 不連 L4。
- 技術選型：Python 3.11+、SQLite 3.35+（WAL + **FTS5** + **sqlite-vec**）、本地檔案系統、JSON、記憶體快取；HTTP 服務用 FastAPI + uvicorn【提案】，`StorageClient` 用 httpx【提案】。

---

## 1. 系統概述

### 1.1 目的
定義 L4 的資料結構與對外介面。L4 承接 L3 的所有**內部資料**存取，提供持久化、檢索、工作佇列與狀態保存，使 L3 不必關心檔案路徑、SQL 語法、索引細節與交易規則。

### 1.2 系統邊界與定位

```mermaid
flowchart LR
    L1[L1: UI] <-->|REST + SSE| L2[L2: Agent Loop]
    L2 <-->|MCP 工具| L3S[L3 Gateway]
    subgraph L3 [L3: Agent Knowledge]
        L3S
        L3W[L3 索引 worker]
        L3C[L3 CLI]
    end
    L3S -->|"HTTP /v1（StorageClient）"| GW
    L3W -->|"HTTP /v1（StorageClient）"| GW
    L3C -->|"HTTP /v1（StorageClient）"| GW
    L3S -.->|唯讀連線（不經 L4）| EXT[(公司外部資料庫)]

    subgraph L4 [L4: 一個程序]
        GW[L4 Storage Gateway<br/>127.0.0.1:8650]
        SM[StorageManager]
        GW --> SM
        SM --> DB[(SQLite<br/>+ FTS5 + sqlite-vec)]
        SM --> FILE[Local Files]
        SM --> JSON[JSON Files]
        SM --> RAM[記憶體快取]
    end
```

- **L4 只與 L3 交換資料。** L3 的 server、worker、CLI 都以 `StorageClient` 經 HTTP 呼叫 L4 Gateway（第 5 節）；L1、L2 不連 L4。L2 的狀態經 L3 的 `/state-mcp` 端點寫入（第 3 部 7.6）。
- **L4 Gateway 是唯一開啟儲存的程序。** 它以 `StorageManager` 操作 SQLite、檔案、JSON；啟動時在 `storage/` 取得獨佔鎖（`storage/.gateway.lock`），第二個 Gateway 或程序內的 `LocalStorageClient` 不能同時開啟同一個 `storage/`。
- **L4 不管理公司外部資料庫。** L3 的 DB 模組直接以唯讀帳號連線；L4 只儲存這些資料庫的「結構索引」（表／collection 的描述、欄位、範例），不儲存業務資料。
- **L4 不寫入外部檔案。** 修改 repo 原始檔是 L3 code 模組的職責；L4 只保存修改紀錄與修改前內容（`code_edits`）。L4 會**讀取**已登記的外部檔案（`detect_changes` 計算 hash），所以 L4 Gateway 必須看得到與 L3 相同的路徑。
- **L4 不解讀內容的意義。** URI、L0/L1 摘要、checkpoint 內容、AST 格式都由上層決定；L4 只負責保存、索引與依規則查詢。

### 1.3 考慮過的做法

| 做法 | 內容 | 取捨 |
|---|---|---|
| A 程序內函式庫 | L3 的 server、worker 各自建立 `StorageManager`，共用同一個 SQLite 檔 | 最簡單、沒有網路往返；但兩個程序搶寫鎖、都要掛載 `storage/`、換語言實作 worker 要重寫 schema 與交易規則 |
| **B HTTP Storage Gateway** | 一個獨立程序持有 `StorageManager`，以 HTTP + JSON 對 L3 提供同一組方法 | 單一寫入者、L3 不碰儲存檔案、契約是一份 API；代價是每次呼叫多一次本機往返，跨呼叫的交易改用 `batch` |
| C gRPC Storage Gateway | 同 B，改用 gRPC 與 protobuf | 型別嚴謹、bytes 不必 base64；但要維護 `.proto`、除錯不如 JSON 直觀，練習階段過重 |

**採用 B。【決定】** 傳輸用 HTTP + JSON【提案】：所有語言都能輕易實作用戶端，可以用 curl 除錯，與 L3 的 REST adapter 做法一致。

---

## 2. 儲存媒介與 L3 對應

| L4 儲存媒介 | 技術實作 | 主要支援的 L3 模組 | 儲存內容 |
|---|---|---|---|
| **Database** | SQLite + FTS5 + sqlite-vec | 全部 | 索引物件、檢索 chunk、全文與向量索引、關係圖、短期/長期記憶、工作佇列、檔案登記、L2 的 session／run／事件／checkpoint、程式碼修改紀錄、程式碼 AST |
| **File** | 本地檔案系統（`pathlib`） | docs、code | 使用者上傳的檔案（copied）；外部 repo/文件**只登記路徑不複製**（external） |
| **JSON** | 本地 `.json` 檔 | 全部 | L3 的來源清單（`sources`）、任務/索引狀態快照 |
| **記憶體快取** | Gateway 程序內一份 LRU + TTL | 全部（間接） | L4 自己的熱門查詢結果（例如 `job_stats`、`list_children`）；可隨時遺失，不得作為唯一存放處 |

L3 自己的快取（embedding、最近解析過的 tree-sitter 樹）放在 L3 程序內，不經過 L4（第 3 部 7.2）。

---

## 3. 資料結構與目錄設計

### 3.1 目錄結構

```text
storage/
├── db/
│   └── agent_system.db        # SQLite 主資料庫（WAL 模式會另有 -wal、-shm 檔）
├── files/
│   ├── docs/                  # 上傳的文件（source_type = copied）
│   └── code/                  # 上傳的程式碼（source_type = copied）
├── json/
│   ├── sources.json           # L3 的來源清單（save_json("sources")）
│   └── snapshots/             # 任務或索引狀態快照
├── backups/                   # 資料庫備份（見 6.6）
└── .gateway.lock              # L4 Gateway 的獨佔鎖（見 1.2）
```

外部的 repo 與文件資料夾（例如 `/repos/billing`、`D:\docs\hr`）**不搬進 `storage/`**，只在 `file_registry` 登記絕對路徑。

### 3.2 URI 規則
L3 的每個可取用物件以 URI 識別，L4 以 URI 作為主鍵，不解析其意義：

| 前綴 | 範例 |
|---|---|
| `code://` | `code://billing/src/invoice.py#Invoice.total` |
| `doc://` | `doc://hr-policy/leave/2026.pdf#s3` |
| `db://` | `db://erp_pg/public/orders` |
| `mem://` | `mem://project:billing/f_0192` |

L4 提供以「URI 前綴」篩選與刪除的能力（例如刪除 `code://billing/src/old.py` 底下所有物件）。

### 3.3 SQLite Schema

#### (1) `conversations`（即 L2 的 session）
| 欄位 | 型別 | 限制 | 說明 |
|---|---|---|---|
| `session_id` | TEXT | PRIMARY KEY | 對話識別碼（UUID） |
| `title` | TEXT | | 對話標題或摘要 |
| `meta` | TEXT | | JSON：L2 的 session 資料（`title`、`title_source`）；寫入時同步更新 `title` 欄 |
| `created_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | |
| `updated_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | |

#### (2) `messages`（短期記憶事件表）
| 欄位 | 型別 | 限制 | 說明 |
|---|---|---|---|
| `id` | INTEGER | PRIMARY KEY AUTOINCREMENT | |
| `session_id` | TEXT | FOREIGN KEY | 對應 `conversations`（與 L2 的 session_id 相同）；`scope` 為 `user:` / `project:` 時可為 NULL |
| `role` | TEXT | NOT NULL | `user` / `assistant` / `tool` / `system` |
| `content` | TEXT | NOT NULL | 內容 |
| `scope` | TEXT | NOT NULL DEFAULT `'session'` | `session:{id}` / `user:{id}` / `project:{name}` |
| `kind` | TEXT | NOT NULL DEFAULT `'message'` | `message` / `event` / `decision` / `tool_result` |
| `consolidated` | INTEGER | NOT NULL DEFAULT 0 | 0 = 尚未整併為長期記憶，1 = 已整併 |
| `metadata` | TEXT | | JSON 字串（工具名稱、檔案 URI 等） |
| `created_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | |

索引：`(session_id, created_at)`、`(consolidated, session_id)`、`(scope, created_at)`。

#### (3) `file_registry`
| 欄位 | 型別 | 限制 | 說明 |
|---|---|---|---|
| `file_id` | TEXT | PRIMARY KEY | 檔案識別碼 |
| `category` | TEXT | NOT NULL | `doc` / `code` / `json` |
| `file_name` | TEXT | NOT NULL | 原始檔名 |
| `file_path` | TEXT | NOT NULL | copied：`storage/` 下的相對路徑；external：絕對路徑 |
| `source_type` | TEXT | NOT NULL DEFAULT `'copied'` | `copied` / `external` |
| `collection` | TEXT | | 所屬 repo 或文件集合名稱（如 `billing`、`hr-policy`） |
| `content_hash` | TEXT | | SHA-256，增量索引比對用 |
| `size_bytes` | INTEGER | | |
| `mtime` | REAL | | 檔案修改時間（快速判斷是否需要重算雜湊） |
| `index_status` | TEXT | DEFAULT `'pending'` | `pending` / `indexed` / `failed` / `deleted` |
| `created_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | |
| `updated_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | |

唯一索引：`(collection, file_path)`。

#### (4) `items`（可取用物件）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `uri` | TEXT PRIMARY KEY | |
| `module` | TEXT NOT NULL | `code` / `docs` / `db` / `memory` |
| `kind` | TEXT NOT NULL | `repo` / `dir` / `file` / `symbol` / `doc` / `section` / `table` / `fact` ... |
| `parent_uri` | TEXT | 構成樹狀結構（可為 NULL） |
| `title` | TEXT | |
| `l0` | TEXT | 一句話摘要 |
| `l1` | TEXT | 概覽 |
| `l1_source` | TEXT | `rule` / `llm`（摘要由規則或 LLM 產生） |
| `file_id` | TEXT | 對應 `file_registry`（若有） |
| `span` | TEXT | JSON：行號或頁碼範圍 |
| `content_hash` | TEXT | |
| `metadata` | TEXT | JSON（如符號重要度 `rank`、DB 方言 `dialect`） |
| `updated_at` | DATETIME | |

索引：`(parent_uri)`、`(module, kind)`、`(file_id)`。

#### (5) `contents`（分層內容的 L2：全文）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `uri` | TEXT PRIMARY KEY | 對應 `items.uri` |
| `body` | TEXT | 全文（如文件解析後的 Markdown） |

code 的全文不存這裡，直接讀原始檔（`items.file_id` + `span`）。

#### (6) `chunks` + `chunks_fts` + `chunks_vec`（檢索單位）

```sql
CREATE TABLE chunks (
  id        INTEGER PRIMARY KEY,
  item_uri  TEXT NOT NULL REFERENCES items(uri) ON DELETE CASCADE,
  module    TEXT NOT NULL,
  ord       INTEGER NOT NULL,         -- 在 item 內的順序
  text      TEXT NOT NULL,            -- 原文
  tokens    TEXT NOT NULL,            -- 斷詞後、以空白分隔的文字（給 FTS5 用）
  span      TEXT                      -- JSON：行號/頁碼
);

-- 全文索引（BM25），external content 指向 chunks
CREATE VIRTUAL TABLE chunks_fts USING fts5(
  tokens, content='chunks', content_rowid='id', tokenize='unicode61'
);

-- 向量索引（sqlite-vec），rowid 與 chunks.id 相同
CREATE VIRTUAL TABLE chunks_vec USING vec0(
  embedding float[1024],
  module text                         -- metadata 欄位，可在 KNN 時篩選
);
```

- **中文斷詞**：FTS5 內建斷詞器無法正確切中文詞（`trigram` 對兩字詞無效）。因此 L4 在寫入 chunk 時以 **jieba** 斷詞，寫入 `tokens` 欄；查詢時對查詢字串做相同斷詞。英文與程式碼識別字另外拆分 camelCase / snake_case（`getUserName` → `get user name getusername`）。
- `chunks`、`chunks_fts`、`chunks_vec` 三者由 L4 介面**在同一個交易內同步維護**，L3 不直接操作虛擬表。

#### (7) `edges`（關係圖）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `src_uri` | TEXT NOT NULL | |
| `dst_uri` | TEXT NOT NULL | |
| `rel` | TEXT NOT NULL | `calls` / `imports` / `inherits` / `references` / `contains` / `supersedes` / `mentions` |
| `metadata` | TEXT | JSON |

主鍵：`(src_uri, rel, dst_uri)`。索引：`(dst_uri, rel)`（反向查詢，例如「誰呼叫了這個函式」）。

#### (8) `memory_facts`（長期記憶）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `uri` | TEXT PRIMARY KEY | `mem://{scope}/{id}`，同時存在 `items`，以便共用檢索 |
| `scope` | TEXT NOT NULL | |
| `statement` | TEXT NOT NULL | 事實陳述 |
| `entities` | TEXT | JSON 陣列 |
| `valid_from` | DATETIME NOT NULL | |
| `invalid_at` | DATETIME | NULL = 仍有效 |
| `source_message_ids` | TEXT | JSON 陣列，對應 `messages.id` |
| `confidence` | REAL | |
| `created_at` | DATETIME | |

索引：`(scope, invalid_at)`。

#### (9) `jobs`（工作佇列）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | INTEGER PRIMARY KEY | |
| `module` | TEXT NOT NULL | |
| `kind` | TEXT NOT NULL | 例：`index_file` / `summarize` / `consolidate_memory` / `introspect_db` |
| `payload` | TEXT NOT NULL | JSON |
| `priority` | INTEGER DEFAULT 100 | 數字小者先做（解析/embedding = 10，LLM 摘要 = 100） |
| `status` | TEXT NOT NULL | `queued` / `running` / `done` / `failed` |
| `attempts` | INTEGER DEFAULT 0 | |
| `dedupe_key` | TEXT | 相同 key 且未完成的工作不重複排入 |
| `claimed_by` | TEXT | worker 識別碼 |
| `run_after` | DATETIME | 重試退避用 |
| `error` | TEXT | |
| `created_at` / `updated_at` | DATETIME | |

索引：`(status, priority, run_after)`；部分唯一索引：`dedupe_key WHERE status IN ('queued','running')`。

#### (10) `schema_version`
記錄目前 schema 版本，啟動時自動執行遷移（見 6.5）。

#### (11) `checkpoints`（agent 執行狀態）
欄位與主鍵對齊 LangGraph 官方 SQLite checkpointer，方便相容與比對。

| 欄位 | 型別 | 說明 |
|---|---|---|
| `thread_id` | TEXT NOT NULL | 一次對話／任務的識別碼 |
| `checkpoint_ns` | TEXT NOT NULL DEFAULT `''` | 子圖命名空間（LangGraph subgraph），根圖為空字串 |
| `checkpoint_id` | TEXT NOT NULL | 由呼叫端產生（LangGraph 使用可依字串排序的 UUIDv6） |
| `parent_checkpoint_id` | TEXT | 上一個 checkpoint；回溯後重跑會形成分支 |
| `type` | TEXT | 序列化格式標記（由呼叫端的 serializer 決定，L4 不解讀） |
| `checkpoint` | BLOB NOT NULL | 序列化後的完整狀態（L4 不解讀） |
| `metadata` | TEXT | JSON（如 `source`、`step`、`parents`），以文字存放以便以 `json_extract` 篩選 |
| `created_at` | DATETIME | |

主鍵：`(thread_id, checkpoint_ns, checkpoint_id)`。

#### (12) `checkpoint_writes`（某一步內的待寫入結果）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `thread_id` / `checkpoint_ns` / `checkpoint_id` | TEXT | 對應 `checkpoints` |
| `task_id` | TEXT NOT NULL | 該步中的任務（節點）識別碼 |
| `task_path` | TEXT NOT NULL DEFAULT `''` | |
| `idx` | INTEGER NOT NULL | 寫入序號；負數代表特殊通道（如錯誤、中斷） |
| `channel` | TEXT NOT NULL | |
| `type` | TEXT | 序列化格式標記 |
| `value` | BLOB | |

主鍵：`(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)`。寫入規則：`idx < 0` 時覆寫（INSERT OR REPLACE），`idx ≥ 0` 時已存在就略過（INSERT OR IGNORE），與 LangGraph 行為一致。

**L4 不解讀狀態內容**：`checkpoint`、`value` 是不透明的 bytes，序列化與反序列化由使用者端（L2 的 LangGraph 轉接器）負責。L3 與 L4 都不需要安裝 LangGraph。

#### (13) `code_edits`（程式碼修改紀錄）
一次 `code_edit` 操作一個 `edit_id`；跨多檔的操作（如 rename）每個檔案一列。

| 欄位 | 型別 | 說明 |
|---|---|---|
| `edit_id` | TEXT NOT NULL | 由 L3 產生（UUID） |
| `path` | TEXT NOT NULL | 被修改檔案的絕對路徑 |
| `repo` | TEXT NOT NULL | repo 名稱 |
| `uri` | TEXT NOT NULL | 修改目標（符號或檔案 URI） |
| `op` | TEXT NOT NULL | `replace`、`replace_body`、`insert_before`、`insert_after`、`delete`、`rename` |
| `before_hash` / `after_hash` | TEXT NOT NULL | 修改前／後的內容 hash |
| `before_content` | BLOB NOT NULL | 修改前的完整檔案內容（原始 bytes，保留編碼與換行） |
| `diff` | TEXT | unified diff |
| `status` | TEXT NOT NULL DEFAULT `'applied'` | `applied`、`undone` |
| `created_at` / `undone_at` | DATETIME | |

主鍵：`(edit_id, path)`；索引：`(path, created_at)`、`(repo, created_at)`。

#### (14) `file_asts`（程式碼 AST）【決定：必用】
L3 每解析一個程式檔就寫入一筆（worker 索引時、server 修改程式碼後）。`content_hash` 與檔案目前的 hash 不同即視為過期，L3 不會使用過期的 AST。內容格式由 L3 決定（第 3 部 7.2），L4 只負責壓縮與存取。

| 欄位 | 型別 | 限制 | 說明 |
|---|---|---|---|
| `file_id` | TEXT | PRIMARY KEY，FOREIGN KEY（`ON DELETE CASCADE`） | 對應 `file_registry.file_id` |
| `language` | TEXT | NOT NULL | `python`、`typescript`、`java`、`go` |
| `content_hash` | TEXT | NOT NULL | 解析當下的檔案 SHA-256 |
| `ast_format` | TEXT | NOT NULL DEFAULT `'json_zlib'` | `json_zlib` / `sexp_zlib` |
| `ast_blob` | BLOB | NOT NULL | zlib 壓縮後的序列化 AST |
| `has_errors` | INTEGER | NOT NULL DEFAULT 0 | 1 = tree-sitter 偵測到 `ERROR` 節點 |
| `node_count` | INTEGER | | 節點總數 |
| `updated_at` | DATETIME | DEFAULT CURRENT_TIMESTAMP | |

索引：`(language)`、`(has_errors)`。

#### (15) `runs`（L2 的 run）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `run_id` | TEXT PRIMARY KEY | UUID，由 L4 產生 |
| `session_id` | TEXT NOT NULL | 對應 `conversations` |
| `parent_run_id` | TEXT | 子 agent 的 run 指向主 run |
| `status` | TEXT NOT NULL | `queued` / `running` / `awaiting_approval` / `pausing` / `paused` / `completed` / `failed` / `aborted` |
| `pause_reason` | TEXT | |
| `loop` | TEXT | 目前的 loop |
| `pending_approvals` | INTEGER NOT NULL DEFAULT 0 | 本 run 的待核准數（不含子 run） |
| `data` | TEXT NOT NULL | JSON：其餘 L2 欄位（`loop_history`、`limits`、`usage`、`graph_args`、`thread_ids` 等），L4 不解讀 |
| `created_at` / `updated_at` | DATETIME | |

索引：`(session_id, created_at)`、`(status)`、`(parent_run_id)`。

#### (16) `run_events`（L2 推送給 L1 的事件）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `run_id` | TEXT NOT NULL | |
| `seq` | INTEGER NOT NULL | 每個 run 從 1 開始連續遞增，由 L4 在交易內指定 |
| `type` | TEXT NOT NULL | 事件類型（第 2 部 13.2） |
| `ts` | TEXT NOT NULL | 事件時間（L2 提供） |
| `data` | TEXT | JSON |

主鍵：`(run_id, seq)`。

#### (17) `state_commits`（`state_commit` 冪等紀錄）
| 欄位 | 型別 | 說明 |
|---|---|---|
| `commit_id` | TEXT PRIMARY KEY | L2 產生 |
| `run_id` | TEXT NOT NULL | |
| `seqs` | TEXT NOT NULL | JSON 陣列：該次寫入的事件 `seq` |
| `created_at` | DATETIME | |

---

## 4. StorageManager 方法

`StorageManager` 是 L4 Gateway 程序內的實作；L3 使用的 `StorageClient`（5.7）提供**同名、同參數、同回傳**的方法，經 HTTP 轉呼叫。本節的參數與回傳型別以 Python 表示，在 HTTP 上的編碼見 5.3。

每個方法標示類別，決定它能否放進 `batch`（5.4）、`StorageClient` 能否自動重試（5.7）：
- **（讀）**：不改變資料。
- **（寫）**：改變資料；重送可能產生重複資料，不自動重試。
- **（寫，冪等）**：同樣的參數送兩次，結果與送一次相同，可以安全重試。

### 4.1 Database 基礎
- `save_message(session_id, role, content, *, scope='session', kind='message', metadata=None) -> int`（寫）
- `get_messages(session_id, limit=20) -> list[dict]`（讀）
- `execute_query(sql, params=()) -> list[dict]`（讀）：**只能唯讀查詢 L4 自己的資料庫**（僅允許單一 SELECT，供除錯與報表用）；其他語句拋 `StorageReadOnlyViolation`。外部資料庫查詢不經過此方法。

多個寫入要在同一個交易內完成時，用 Gateway 的 `batch`（5.4），不提供跨呼叫的 `transaction()`。

### 4.2 File
- `save_file(category, file_name, content: bytes) -> str`（寫）：source_type = copied，回傳 `file_id`
- `read_file(file_id) -> bytes`（讀）
- `delete_file(file_id) -> bool`（寫，冪等）：external 檔案只刪除登記，**不刪除原始檔**；同時刪除對應的 `file_asts`
- `register_external_file(category, collection, abs_path) -> str`（寫，冪等）：登記外部檔案，不複製；同一 `(collection, abs_path)` 已登記時回傳既有的 `file_id`
- `get_file_info(file_id) -> dict`（讀）
- `list_files(collection, *, status=None) -> list[dict]`（讀）
- `detect_changes(collection, current_paths: list[str]) -> ChangeSet`（讀）：與登記內容比對（先比 mtime/size，再比 hash），回傳 `added`、`modified`、`deleted` 三組 file_id/路徑，供增量索引使用
- `update_file_status(file_id, index_status, content_hash=None) -> None`（寫，冪等）

### 4.3 Index（物件與內容）
- `upsert_item(item: dict) -> None`（寫，冪等）
- `get_item(uri) -> dict | None`（讀）
- `list_children(parent_uri, *, limit=100, cursor=None) -> Page`（讀）
- `delete_items(uri_prefix) -> int`（寫，冪等）：刪除前綴下所有物件，連帶刪除其 chunks、向量、全文索引、edges、contents
- `save_content(uri, body) -> None`（寫，冪等）
- `read_content(uri, *, offset=0, length=None) -> str`（讀）：支援分段讀取

### 4.4 Search（檢索）
- `replace_chunks(item_uri, chunks: list[{text, span, embedding}]) -> None`（寫，冪等）：取代該 item 的全部 chunk，同步更新 FTS 與向量索引；斷詞由 L4 處理
- `search_fts(query, *, module=None, uri_prefix=None, limit=50) -> list[Hit]`（讀）
- `search_vector(embedding, *, module=None, uri_prefix=None, limit=50) -> list[Hit]`（讀）
- `Hit = {chunk_id, item_uri, score, text, span}`

L4 只提供兩種原始檢索；**混合排序（RRF）與 rerank 由 L3 檢索核心負責**，L4 不涉入排序策略。L3 對兩路檢索平行呼叫（兩個 HTTP 請求），L4 Gateway 以讀取連線池同時處理。

`uri_prefix` 篩選做法：先以 `module` 縮小範圍，再多取（`limit × 4`）後於 L4 內過濾前綴。

### 4.5 Graph
- `add_edges(edges: list[{src_uri, dst_uri, rel, metadata}]) -> None`（寫，冪等）：主鍵重複時覆寫 `metadata`
- `replace_edges_from(src_uri_prefix, edges) -> None`（寫，冪等）：重新索引某檔案時，先刪除其舊的出邊再寫入新邊
- `get_neighbors(uri, *, rel=None, direction='out' | 'in' | 'both', depth=1, limit=100) -> list[Edge]`（讀）：depth > 1 時以遞迴 CTE 實作，深度上限 3

### 4.6 Memory
- `get_unconsolidated_messages(session_id=None, *, limit=100) -> list[dict]`（讀）
- `mark_consolidated(message_ids: list[int]) -> None`（寫，冪等）
- `save_fact(fact: dict) -> str`（寫）：寫入 `memory_facts`，並同步寫入 `items`（module = memory）與 chunks，以便共用檢索
- `invalidate_fact(uri, *, at=None, superseded_by=None) -> None`（寫，冪等）：設定 `invalid_at`，並寫入 `supersedes` 邊；**不刪除**
- `get_facts(scope, *, include_invalid=False, limit=100) -> list[dict]`（讀）
- `purge_messages(older_than_days: int) -> int`（寫，冪等）：清除過期的短期記憶，只清除已整併、且 `metadata.source` 不是 `user` 的
- `list_messages(scope, *, kind=None, metadata_filter: dict | None = None, after_id: int | None = None, limit=100) -> list[dict]`（讀）：依 `id` 遞增列出；`metadata_filter` 以 `json_extract` 做鍵值相等比對（鍵只允許 `[A-Za-z0-9_]`，否則 `ValueError`）

### 4.7 Jobs
- `enqueue_job(module, kind, payload, *, priority=100, dedupe_key=None) -> int | None`（寫；有 `dedupe_key` 時冪等）：重複時回傳 None
- `claim_job(worker_id, *, kinds=None) -> dict | None`（寫）：以單一 `UPDATE ... RETURNING` 原子性取得一個工作，確保多個 worker 不會領到同一筆
- `complete_job(job_id) -> None`（寫，冪等）
- `fail_job(job_id, error, *, max_attempts=3) -> None`（寫）：未達上限時以指數退避設定 `run_after` 並放回佇列
- `requeue_stale_jobs(timeout_seconds=600) -> int`（寫，冪等）：worker 當機留下的 running 工作重新排入。L4 Gateway 每 60 秒自動執行一次【提案】，L3 不必呼叫
- `job_stats(module=None) -> dict`（讀）：各狀態數量（給 L3 的 `index_status` 工具）

### 4.8 JSON
- `save_json(name, data) -> str`（寫，冪等）
- `load_json(name) -> dict | list | None`（讀）

`name` 只允許 `[A-Za-z0-9_-]`，存放在 `storage/json/{name}.json`。

### 4.9 快取（Gateway 內部）
- 快取只在 L4 Gateway 程序內使用，**不提供給 L3**：跨 HTTP 無法傳遞 `cache_get_or_set` 需要的函式，而 L3 需要的快取（embedding、tree-sitter 樹）本來就應該放在 L3 程序內。
- 用途【提案】：`job_stats`、`list_children` 這類重複讀取的結果；任何寫入後清除相關的鍵。
- 規範：容量上限（預設 10,000 筆，LRU 淘汰）；需要持久化的資料不得只存在快取。

### 4.10 Checkpoint
- `put_checkpoint(thread_id, checkpoint_ns, checkpoint_id, *, parent_checkpoint_id, type, checkpoint: bytes, metadata: dict) -> None`（寫，冪等）：同主鍵已存在時覆寫
- `put_checkpoint_writes(thread_id, checkpoint_ns, checkpoint_id, task_id, writes: list[{idx, channel, type, value: bytes}], *, task_path='') -> None`（寫，冪等）：依 idx 正負套用覆寫/略過規則
- `get_checkpoint(thread_id, checkpoint_ns='', checkpoint_id=None) -> dict | None`（讀）：不給 `checkpoint_id` 時取該 thread + ns 的**最新**一筆（依 `checkpoint_id` 字串排序最大者）；回傳含 `pending_writes`（該 checkpoint 的所有 writes，依 `task_id, idx` 排序）
- `list_checkpoints(thread_id=None, *, checkpoint_ns=None, before: str | None = None, filter: dict | None = None, limit: int | None = None) -> list[dict]`（讀）：新到舊；`before` 為 checkpoint_id（只回傳更早的）；`filter` 對 metadata 做鍵值相等比對；不含 pending writes
- `delete_checkpoint_thread(thread_id) -> int`（寫，冪等）：刪除該 thread 所有 checkpoint 與 writes，回傳刪除的 checkpoint 數

### 4.11 Code Edit
- `record_code_edit(edit_id, *, repo, uri, op, files: list[{path, before_hash, after_hash, before_content: bytes, diff}]) -> None`（寫）：在同一交易寫入所有檔案的紀錄；`edit_id` 已存在時拋 `StorageConflictError`
- `get_code_edit(edit_id) -> dict | None`（讀）：回傳 `{edit_id, repo, uri, op, status, created_at, undone_at, files: [{path, before_hash, after_hash, before_content: bytes, diff}]}`
- `mark_code_edit_undone(edit_id) -> bool`（寫）：將該 `edit_id` 所有列設為 `undone`；已是 `undone` 或不存在時回傳 False
- `list_code_edits(*, repo=None, path=None, limit=50) -> list[dict]`（讀）：新到舊，每個 `edit_id` 一筆，不含 `before_content`，含 `paths` 清單
- `purge_code_edits(older_than_days: int = 30) -> int`（寫，冪等）：刪除過期紀錄，回傳刪除的 `edit_id` 數

### 4.12 State（L2 的 session、run、事件）
- `create_session(meta: dict) -> str`（寫）：建立 `conversations` 列，回傳 `session_id`（UUID）
- `get_session(session_id) -> dict | None`（讀）：`{session_id, meta, created_at, updated_at}`
- `list_sessions() -> list[dict]`（讀）：依 `updated_at` 新到舊；每筆附 `latest_run: {run_id, status, pause_reason, loop} | None`（該 session 最新的**主** run）與 `pending_approvals`（該 session 所有 run 的加總，含子 run）
- `update_session(session_id, meta: dict) -> None`（寫，冪等）：取代 `meta`，同步 `title` 與 `updated_at`；不存在拋 `StorageNotFoundError`
- `create_run(run: dict) -> str`（寫）：`run` 含 `session_id`、`status` 等欄位，未列為欄位的鍵放進 `data`；回傳 `run_id`
- `get_run(run_id) -> dict | None`（讀）：欄位與 `data` 合併成一個 dict 回傳
- `list_runs(*, session_id=None, status: str | list[str] | None = None) -> list[dict]`（讀）
- `commit_run_state(commit_id, run_id, *, run_fields: dict | None = None, events: list[dict] = (), checkpoint: dict | None = None, writes: list[dict] = ()) -> list[int]`（寫，冪等）：在**同一個 `BEGIN IMMEDIATE` 交易**內：
  1. `commit_id` 已存在 → 直接回傳當時的 `seqs`，不做任何寫入（冪等）；
  2. 更新 `runs`（`run_fields` 中屬於欄位的直接更新，其餘合併進 `data`），並更新該 run 與所屬 session 的 `updated_at`；
  3. 依序寫入 `events`，`seq` = 該 run 目前最大 `seq` + 1、+ 2…；
  4. 有 `checkpoint` 時寫入 `checkpoints`，有 `writes` 時依 checkpoint 分組寫入 `checkpoint_writes`（規則同 4.10）；
  5. 寫入 `state_commits`，回傳 `seqs`。

  任何一步失敗整個交易回滾；`run_id` 不存在拋 `StorageNotFoundError`。
- `read_run_events(run_id, after_seq: int = 0, limit: int = 500) -> list[dict]`（讀）：`{seq, type, ts, data}`，依 `seq` 遞增

### 4.13 AST【決定：必用】
- `save_ast(file_id, language, content_hash, ast_data: dict | str, *, ast_format='json_zlib', has_errors=False, node_count=None) -> None`（寫，冪等）：UTF-8 編碼後以 zlib 壓縮存入；已存在則覆寫
- `get_ast(file_id, *, expected_hash=None) -> dict | None`（讀）：解壓縮後回傳 `{file_id, language, content_hash, ast_format, ast_data, has_errors, node_count, updated_at}`；給了 `expected_hash` 而與資料庫不符時回傳 None（視為過期）
- `delete_ast(file_id) -> bool`（寫，冪等）
- `list_ast_errors(collection=None) -> list[dict]`（讀）：列出 `has_errors=1` 的檔案（`file_id`、路徑、語言），給 L3 `index_status` 用

### 4.14 管理
- `health() -> dict`（讀）：`{status, api_version, schema_version, embedding_dim, extensions: {fts5, vec}, writer_queue_depth, uptime_seconds}`
- `backup(dest_path) -> None`（寫）：使用 SQLite online backup API（WAL 模式下直接複製檔案可能不一致）；`dest_path` 必須在 `storage/backups/` 底下【提案】

---

## 5. L4 Storage Gateway【決定：要有；內部設計為提案】

### 5.1 程序與內部結構

```
L3 StorageClient ──HTTP──▶ ┌──────────────── L4 Storage Gateway ────────────────┐
                           │ HTTP adapter（FastAPI）                              │
                           │   POST /v1/call/{method} · POST /v1/batch · GET ... │
                           │ MethodRegistry：每個方法一個 MethodSpec              │
                           │   （名稱、參數模型、讀／寫／冪等、handler）          │
                           │ Pipeline：request id → 驗證參數 → 分派 → 逾時       │
                           │           → 錯誤對應 → 結構化 log                    │
                           │ 執行：讀取 → 讀取連線池（多執行緒，各自一條連線）    │
                           │       寫入 → 寫入佇列 → 單一寫入執行緒（一條連線）   │
                           │ StorageManager → SQLite / 檔案 / JSON / 快取        │
                           └──────────────────────────────────────────────────────┘
```

- MethodRegistry 與 L3 的 ToolRegistry（第 3 部 4.4）同一種做法：方法定義一次，HTTP adapter 與測試用的 `LocalStorageClient` 共用。日後要加 gRPC 或 Unix socket，只需新增 adapter。
- **單一寫入者**：所有寫入（含 `batch`）排進一個先進先出的佇列，由一個寫入執行緒依序執行，因此 L4 內部不會出現兩個寫入交易搶鎖。讀取使用連線池（預設 4 條連線），在 WAL 模式下不會被寫入擋住。
- 程序啟動順序：取得 `storage/.gateway.lock` → 載入擴充並檢查向量維度（6.3）→ 執行 schema 遷移（6.5） → 開始接受連線。任何一步失敗就結束程序並印出原因。

### 5.2 HTTP API（`/v1`）

| 方法與路徑 | 說明 |
|---|---|
| `POST /v1/call/{method}` | 呼叫一個方法。body 為參數物件（`{"uri": "...", "level": "l1"}`），依 MethodSpec 驗證 |
| `POST /v1/batch` | 在同一個交易內依序執行多個寫入方法（5.4） |
| `GET /v1/methods` | 方法清單：名稱、類別（讀／寫／冪等）、參數 JSON Schema |
| `GET /v1/health` | 同 `health()`；不經過寫入佇列，L4 忙碌時也能回應 |
| `POST /v1/admin/backup` | 同 `backup(dest_path)` |

**回應格式**（與 L3 的 `ToolResult` 相同結構）：

```json
{"ok": true,  "result": {...}, "request_id": "..."}
{"ok": false, "error": {"code": "NOT_FOUND", "message": "run r_123 不存在"}, "request_id": "..."}
```

- header `X-Request-Id`：L3 帶入它自己的 request id，L4 沿用並寫入 log；沒帶時由 L4 產生。
- 只聽 `127.0.0.1`，不做身分驗證（與全系統非目標一致）。`storage.yaml` 設成其他位址時拒絕啟動。
- 方法名稱不在 MethodRegistry 中時回 `NOT_FOUND`。`backup` 只能經 `/v1/admin/backup` 呼叫，其他方法都經 `call`。

### 5.3 資料編碼

| Python 型別 | JSON 表示 |
|---|---|
| `bytes`（`checkpoint`、`value`、`before_content`、`save_file` 的 `content`、`read_file` 的回傳） | `{"$b64": "<base64>"}` |
| 向量（`embedding`） | `{"$f32": "<base64 的 little-endian float32 陣列>"}`；也接受一般的數字陣列【提案】 |
| `datetime` | ISO 8601 字串（UTC，例如 `2026-12-21T08:30:00Z`） |
| `tuple` | 陣列 |

- 文字一律 UTF-8，JSON 輸出不轉義非 ASCII 字元。
- 單一請求 body 上限 32 MB【提案】（足以放入 L3 上限 10 MB 的 checkpoint 經 base64 後的大小）；超過回 `INVALID_ARGUMENT`。
- `StorageClient` 負責兩邊的轉換：L3 程式只看到 `bytes` 與 `list[float]`。L3 的 state 工具收到的 base64 可以包成 `{"$b64": ...}` 直接轉交，不必先解碼。

### 5.4 交易語意與 `batch`

- **一次呼叫 = 一個交易。** 寫入方法在寫入執行緒中以 `BEGIN IMMEDIATE` 開始、在方法結束時提交；失敗則整個回滾。`commit_run_state`、`record_code_edit`、`save_fact`、`delete_items`、`replace_chunks` 這類方法本身就包含多個表的寫入，一次呼叫即可。
- **`batch`**：需要「多個方法一起成功或一起失敗」時使用，例如 worker 寫入一個檔案的索引結果、`code_edit` 寫入修改紀錄與新 AST：

  ```json
  POST /v1/batch
  {"ops": [
    {"method": "upsert_item",        "args": {"item": {...}}},
    {"method": "replace_chunks",     "args": {"item_uri": "code://billing/src/invoice.py", "chunks": [...]}},
    {"method": "replace_edges_from", "args": {"src_uri_prefix": "code://billing/src/invoice.py", "edges": [...]}},
    {"method": "save_ast",           "args": {...}},
    {"method": "update_file_status", "args": {"file_id": "f_01", "index_status": "indexed", "content_hash": "..."}}
  ]}
  ```

  - 只能放寫入方法（`claim_job`、`backup` 除外）；最多 500 個 op【提案】，與「每個交易不超過約 500 筆寫入」的原則一致。
  - 全部在同一個交易內依序執行；任何一個失敗就全部回滾，回應指出失敗的 op 序號：`{"ok": false, "error": {..., "op_index": 2}}`。
  - 成功時 `result` 為各 op 的回傳值陣列。
  - 整個 batch 只有在所有 op 都是「寫，冪等」時才算冪等。
- `StorageClient` 提供 `with client.batch() as b: b.upsert_item(...); b.replace_chunks(...)` 的寫法，離開區塊時送出。

### 5.5 並發與逾時

- 寫入佇列上限 1,000 個請求【提案】；滿了直接回 `STORAGE_BUSY`，不讓請求無限排隊。讀取不受影響。
- 每個請求的伺服端逾時預設 10 秒（含排隊時間），超過回 `TIMEOUT`。已在執行中的寫入交易會做完或回滾，不會停在一半；因此逾時的寫入**可能已經提交**，用戶端只能對冪等方法重試。
- 寫入交易必須短小：單一方法或單一 batch 不得長時間持有寫入執行緒；`delete_items` 這類可能刪大量資料的方法，內部每 500 筆提交一次並在 log 記錄進度【提案】。
- `search_fts` 與 `search_vector` 在讀取連線池中執行，同時進行的讀取數 = 連線池大小。

### 5.6 錯誤對應

| L4 例外 | 錯誤碼 | HTTP | L3 的處理 |
|---|---|---|---|
| `StorageNotFoundError`、未知的方法 | `NOT_FOUND` | 404 | 轉為 L3 的 `NOT_FOUND` |
| 參數驗證失敗、`ValueError` | `INVALID_ARGUMENT` | 400 | 輸入來自工具參數時轉為 `INVALID_ARGUMENT`；否則是 L3 的錯誤，轉為 `INTERNAL` |
| `StorageReadOnlyViolation` | `READONLY_VIOLATION` | 403 | 轉為 `READONLY_VIOLATION` |
| `StorageConflictError` | `CONFLICT` | 409 | 轉為 `CONFLICT` |
| `StorageBusyError`、寫入佇列滿 | `STORAGE_BUSY` | 503 | 自動重試（5.7）後仍失敗 → `SOURCE_UNAVAILABLE` |
| 超過伺服端逾時 | `TIMEOUT` | 504 | 自動重試（只限冪等）後仍失敗 → `TIMEOUT` |
| 其他例外 | `INTERNAL` | 500 | 轉為 `SOURCE_UNAVAILABLE`；訊息不含堆疊，堆疊只寫 L4 log |
| 連不上 L4（用戶端偵測） | — | — | `SOURCE_UNAVAILABLE`，hint：「請確認 L4 Storage Gateway 已啟動」 |

L4 的例外一律在 Gateway 內轉成上表的錯誤回應，不會讓 Gateway 程序結束。

### 5.7 StorageClient（L3 使用）

L4 隨附一個 Python 套件 `ctxstore-client`，L3 只依賴它，不依賴 L4 的實作：

```python
class StorageClient:                     # 同步版，給 worker、CLI
    def __init__(self, base_url="http://127.0.0.1:8650/v1", *, timeout=10.0, retries=2): ...
    # 第 4 節的每個方法都有同名方法，例如：
    def upsert_item(self, item: dict) -> None: ...
    def commit_run_state(self, commit_id, run_id, **kw) -> list[int]: ...
    def batch(self) -> BatchBuilder: ...
    def health(self) -> dict: ...

class AsyncStorageClient: ...            # 非同步版，給 L3 Gateway（asyncio）
class LocalStorageClient: ...            # 同介面，在程序內直接呼叫 StorageManager；只供測試與開發
```

- **方法清單由 MethodRegistry 產生**（或依 `GET /v1/methods` 檢查），確保三個用戶端與 Gateway 的方法一致。
- **自動重試**：只在連線失敗、`STORAGE_BUSY`、`TIMEOUT` 時重試，而且只限「讀」與「寫，冪等」的方法；最多 `retries` 次，指數退避（0.2、0.4 秒）。其他方法不重試，直接回報錯誤，由 L3 決定怎麼處理。
- **啟動檢查**：建立後呼叫 `health()`，`api_version` 主版本不同、或 `embedding_dim` 與 L3 設定不同時拋 `StorageVersionError`，L3 拒絕啟動。L4 暫時連不上時不拋錯，第一次呼叫時再檢查。
- **`LocalStorageClient`**：在同一程序內建立 `StorageManager`，不經 HTTP；啟動時若 `storage/.gateway.lock` 已被 Gateway 持有就拒絕，避免兩邊同時寫入。用途是單元測試、以及在沒有 Gateway 的情況下開發 L3。
- 連線重用：用 HTTP keep-alive 連線池，避免每次呼叫重新建立連線。

### 5.8 設定檔 `storage.yaml`

```yaml
listen: {host: 127.0.0.1, port: 8650}     # 只允許 loopback 位址
root: ./storage                           # 一定要在本機磁碟
embedding_dim: 1024                       # 與 L3 的 embedding 模型一致；改變時須重建索引（6.3）
writer: {queue_max: 1000}
readers: {pool_size: 4}
call_timeout_seconds: 10
batch_max_ops: 500
max_body_mb: 32
cache: {max_items: 10000}
jobs: {requeue_stale_seconds: 600, requeue_interval_seconds: 60}
log: {format: json, level: info}
```

### 5.9 可觀測性
- 結構化 JSON log：每次呼叫記錄 `request_id`、方法、類別、排隊時間、執行時間、影響筆數、錯誤碼。
- `GET /v1/health` 回報寫入佇列深度與擴充載入狀態，L3 的 `index_status` 會一併顯示。

---

## 6. 非功能性需求

### 6.1 字元編碼
所有文字一律 UTF-8；JSON 寫入使用 `ensure_ascii=False`。

### 6.2 SQLite 設定與交易
- 每條連線設定：`journal_mode=WAL`、`busy_timeout=5000`、`foreign_keys=ON`、`synchronous=NORMAL`。
- 只有寫入執行緒的連線會寫入；寫入交易以 `BEGIN IMMEDIATE` 開始。
- 每條連線只在一個執行緒中使用（不共用 `sqlite3.Connection`）。
- 讀取（L3 的檢索）不得因寫入而失敗。

### 6.3 擴充載入與向量維度
- 啟動時載入 sqlite-vec，並檢查 FTS5 可用；任一失敗即拋出 `StorageInitError`，附上安裝說明，Gateway 不啟動。
- 向量維度寫在 `storage.yaml`，啟動時與資料庫中的定義比對，不一致時拒絕啟動（避免換了 embedding 模型卻沒重建索引）。

### 6.4 容量與效能界線【提案，練習階段參考值】
- sqlite-vec 為暴力（brute-force）KNN。目標：**≤ 300,000 個 chunk**，`search_vector` p95 < 500 ms。
- `commit_run_state` 在 Gateway 內 p95 < 50 ms；加上 HTTP 往返，L3 看到的 p95 < 60 ms（L3 `state_commit` 的目標是 100 ms，含 MCP 往返）。
- HTTP 本身的額外延遲：本機、body < 100 KB 時 p95 < 5 ms。
- `file_asts.ast_blob` 一律以 zlib 壓縮。容量估計：只存具名節點時，壓縮後約為原始碼大小的 1–3 倍；10 萬行（約 4 MB）的 repo 約增加 4–12 MB。
- 超過此規模時可採用的做法（不在本版範圍）：改用 int8 量化向量、依 module 分表，或在 API 不變的前提下替換底層儲存。

### 6.5 Schema 遷移
- `schema_version` 記錄目前版本；Gateway 啟動時依序執行 `migrations/` 中尚未執行的腳本。
- 第一個版本直接建立 3.3 的全部資料表。之後每次修改 schema 都新增一個遷移腳本，不修改已發布的腳本。
- API 版本與 schema 版本分開：schema 改變但方法不變時，`api_version` 不變。

### 6.6 備份
- 以 `backup(dest_path)` 或 `POST /v1/admin/backup` 執行；Gateway 執行中也可以備份。

### 6.7 路徑相容性
全面使用 `pathlib.Path`。external 檔案的路徑以絕對路徑儲存。Windows 與 macOS 都要能執行。

### 6.8 錯誤處理
自訂例外：`StorageNotFoundError`、`StorageInitError`、`StorageReadOnlyViolation`（`execute_query` 收到非 SELECT）、`StorageConflictError`（`record_code_edit` 的 `edit_id` 重複）、`StorageBusyError`（超過 busy_timeout 仍無法寫入）、`StorageVersionError`（用戶端與 Gateway 版本不相容）。Gateway 對外的錯誤格式見 5.6。

---

## 7. 驗收標準

**StorageManager**
1. **初始化**：空的 `storage/` 啟動後建立所有目錄與資料表，`schema_version` 為最新版。
2. **CRUD**：每一類方法（第 4 節）都能寫入並讀回相同內容。
3. **持久化**：Gateway 重啟後資料完整。
4. **中文與特殊字元**：中文、emoji、CRLF、NUL 以外的控制字元都能原樣寫入與讀回。
5. **遷移**：以前一版 schema 建立的資料庫啟動新版，自動遷移成功且舊資料完整。
6. **全文檢索（中文）**：寫入含中文的 chunk 後，以兩字中文詞（如「請假」）查詢可命中。
7. **識別字檢索**：以 `user name` 可查到含 `getUserName` 的 chunk。
8. **向量檢索**：寫入已知向量後，`search_vector` 回傳最近鄰順序正確；`module` 篩選正確。
9. **一致性**：`replace_chunks`、`delete_items` 後，`chunks`、`chunks_fts`、`chunks_vec` 三者筆數一致，無孤兒資料。
10. **工作佇列**：兩個 worker 同時 `claim_job` 1,000 筆工作，每筆恰好被領取一次；當機遺留的工作在 `requeue_stale_seconds` 後自動回到佇列。
11. **外部檔案**：`register_external_file` 不複製檔案、重複登記回傳同一個 `file_id`；`delete_file` 不刪除原始檔；`detect_changes` 正確回報新增、修改、刪除。
12. **記憶時效**：`invalidate_fact` 後，`get_facts` 預設不回傳該事實，`include_invalid=True` 時回傳。
13. **Checkpoint 存取**：同一 thread 寫入 cp1→cp2→cp3 後，`get_checkpoint` 不給 id 回傳 cp3；給 cp1 回傳 cp1；從 cp1 分支寫入 cp2' 後，`list_checkpoints` 能看到兩條分支（以 `parent_checkpoint_id` 可還原樹狀結構）；blob 原樣讀回（逐 byte 相同）。
14. **Checkpoint writes**：`idx ≥ 0` 重複寫入不覆蓋原值，`idx < 0` 覆蓋；`delete_checkpoint_thread` 後該 thread 的 checkpoint 與 writes 全部消失，其他 thread 不受影響。
15. **Code edit 紀錄**：一個跨 2 檔的 `record_code_edit` 後，`get_code_edit` 讀回兩個檔案，`before_content`（含 CRLF 與中文）逐 byte 相同；同一 `edit_id` 再寫一次回 `CONFLICT`；`mark_code_edit_undone` 第一次回傳 True、第二次 False；`list_code_edits(path=...)` 只回傳涉及該檔的修改；`purge_code_edits` 只刪除超過天數的紀錄。
16. **State 交易與冪等**：`commit_run_state` 帶同一 `commit_id` 呼叫兩次，事件只有一份、兩次回傳相同 `seqs`；在寫入 checkpoint 時模擬例外，run 欄位與事件都沒有寫入；兩個用戶端同時對同一 run 各 commit 100 次，`seq` 為 1–200 連續且不重複。
17. **Session 摘要**：一個 session 有主 run（`paused`）與兩個子 run（各 1 個待核准），`list_sessions` 回傳 `latest_run.status = paused`、`pending_approvals = 2`；`update_session` 後 `title` 與 `meta.title` 一致。
18. **使用者指示保留**：寫入 `metadata.source=user` 與 `source=step` 的事件各一筆，標為已整併並設為 40 天前，`purge_messages(30)` 只刪除後者；`list_messages(scope, metadata_filter={"source": "user"})` 只回傳前者。
19. **AST 存取**：`save_ast` 存入大型 JSON 後 `get_ast` 還原內容完全一致，`ast_blob` 明顯小於原始 JSON；`expected_hash` 不符時回傳 None；`delete_file` 後對應的 `file_asts` 一併刪除。

**L4 Storage Gateway**

20. **用戶端一致性**：同一組測試（1–19）分別透過 `StorageClient`、`AsyncStorageClient`、`LocalStorageClient` 執行，結果完全相同。
21. **bytes 與向量編碼**：含 CRLF、中文、`\x00` 的 bytes 與 1024 維向量經 HTTP 往返後逐 byte／逐值相同；`$f32` 與數字陣列兩種寫法寫入的向量檢索結果相同。
22. **batch**：5 個 op 的 batch 中第 4 個失敗時，前 3 個都沒有寫入，回應的 `op_index` 為 3；batch 放入讀取方法或 `claim_job` 時回 `INVALID_ARGUMENT`；超過 `batch_max_ops` 時回 `INVALID_ARGUMENT`。
23. **錯誤對應**：5.6 的每一種例外都回傳對應的錯誤碼與 HTTP 狀態，Gateway 程序不中止。
24. **讀寫並行**：一個用戶端持續寫入（每秒數百筆）時，另一個用戶端的檢索 p95 不超過 6.4 的目標，且沒有任何 `database is locked`。
25. **寫入佇列滿**：把 `queue_max` 設為 10 並同時送 50 個寫入，多出來的立即回 `STORAGE_BUSY`；同時間 `health` 與讀取照常回應。
26. **重試只限冪等**：在 `commit_run_state` 回應前切斷連線，`StorageClient` 自動重試，事件不重複；對 `create_run` 做同樣的事，用戶端不重試並回報錯誤。
27. **獨佔**：Gateway 執行中時，第二個 Gateway 與 `LocalStorageClient` 指向同一個 `storage/` 都拒絕啟動。
28. **版本檢查**：`api_version` 主版本不同或 `embedding_dim` 不同時，`StorageClient` 拋 `StorageVersionError`。
29. **Gateway 重啟**：L3 server 與 worker 執行中重啟 Gateway，L3 不需重啟即恢復；重啟期間的呼叫回 `SOURCE_UNAVAILABLE`，不當機。
30. **只聽本機**：`listen.host` 設成 `0.0.0.0` 時 Gateway 拒絕啟動。
31. **跨平台**：Windows 與 macOS 上 1–30 都通過。

---

## 8. 專案結構【提案】

```
ctxstore/
├─ storage.yaml
├─ src/ctxstore/
│  ├─ manager/       # StorageManager：各類方法、斷詞、遷移
│  ├─ gateway/       # MethodRegistry、pipeline、寫入佇列、讀取連線池、HTTP adapter
│  └─ __main__.py    # python -m ctxstore（啟動 Gateway）
├─ client/           # ctxstore-client 套件：StorageClient、AsyncStorageClient、LocalStorageClient、編碼
├─ migrations/
└─ tests/
   ├─ manager/       # 驗收 1–19（以 LocalStorageClient 執行）
   └─ gateway/       # 驗收 20–31
```

`client/` 是獨立發布的小套件（只依賴 httpx 與 pydantic），L3 只安裝它；`LocalStorageClient` 放在 `ctxstore` 主套件，避免 L3 正式執行時依賴 L4 的實作。

## 9. 建議實作順序【提案】
1. StorageManager 的 schema、遷移、File、Index、Search（含 jieba 斷詞與 sqlite-vec），以 `LocalStorageClient` 跑驗收 1–9
2. Jobs、Memory、JSON、Graph，驗收 10–12
3. State、Checkpoint、Code Edit、AST，驗收 13–19（L2–L3 的狀態保存要靠這一步）
4. Gateway：MethodRegistry、HTTP adapter、編碼、錯誤對應、寫入佇列，驗收 20–25
5. `StorageClient` 的重試、版本檢查、`batch` 寫法，以及獨佔鎖，驗收 26–31

## 10. 留給實作者決定
- HTTP 框架（FastAPI、Starlette 或 aiohttp）與用戶端的連線池大小。
- 寫入佇列的實作方式（`queue.Queue` + 執行緒，或 asyncio + 專用執行緒）。
- `$f32` 以外是否支援其他向量編碼（例如 int8）。
- 快取要放哪些查詢結果，以及寫入後如何清除。
- log 的存放位置與輪替方式。
- 測試框架與 CI；Windows / macOS 的 CI runner 設定。

---

# 第 5 部　全系統驗收、待決事項、實作順序

## 5.1 系統驗收（端到端）

各部的驗收標準照舊（第 1 部 15、第 2 部 20、第 3 部 11、第 4 部 7）。以下是只有在四層一起跑時才能驗證的項目：

1. **完整流程**：在 L1 送出「找出 `Invoice.total` 被誰呼叫，並說明計算方式」，L2 選 ReAct，呼叫 `l3.search` 與 `l3.code_symbol`，回答中引用 `code://` URI；L4 的 `runs`、`run_events`、`checkpoints` 都有對應資料。
2. **重開舊 session**：關掉 L1、重啟 L2，再打開該 session，看到完整對話與使用者指示（來自 `memory_list`）。
3. **L3 中斷與恢復**：執行中停掉 L3 server，run 進入 `paused(state_unavailable)`，L1 顯示 L3 不可用；重啟 L3 後補寫成功，按繼續可以完成，`run_events` 的 `seq` 連續、無重複。
4. **L4 中斷與恢復**：執行中停掉 L4 Gateway，run 進入 `paused(state_unavailable)`，L3 不當機、`index_status` 顯示 L4 不可用；重啟 L4 後不需重啟 L3、L2，按繼續可以完成，`seq` 連續、無重複。
5. **code_edit 核准**：agent 呼叫 `l3.code_edit`（`dry_run=false`）時 L1 出現核准卡片；拒絕後 repo 檔案不變；核准後檔案改變、`code_edits` 有紀錄、`index_status` 看到 priority 0 的 job。
6. **code_edit 與 L4 失敗**：核准後、L3 寫入 L4 前停掉 L4 Gateway，repo 檔案還原為修改前內容，agent 收到 `SOURCE_UNAVAILABLE`。
7. **state 工具隱藏**：L2 的 agent 工具清單、L1 的工具時間軸都看不到 `state_*`、`memory_write`、`memory_list`。
8. **只有 L4 碰儲存**：L1、L2 的設定與程式碼中沒有 SQLite 路徑、L4 位址或任何資料庫連線；L3 的設定只有 L4 Gateway 的 URL，沒有 `storage/` 路徑；系統執行中，`storage/db/agent_system.db` 只被 L4 Gateway 程序開啟。
9. **追查一次呼叫**：同一個 `request_id` 可以在 L3 與 L4 的 log 中找到對應的紀錄。
10. **跨平台**：Windows 與 macOS 上，L3、L4 以 Python 直接執行時，1–9 都通過。

## 5.2 待決事項

| # | 事項 | 建議 |
|---|---|---|
| P1 | 是否要讓 agent 直接查詢 AST 節點（`file_asts` 已定為必用，但目前只有 L3 內部使用） | 需要時另外設計查詢工具，並注意 agent 工具數上限 10 |
| P2 | `run_events`、session、run 的保留期限與刪除方式 | 本版不自動清除；之後新增「刪除 session」的 REST 端點、state 工具與 L4 方法 |
| P3 | L2 的 tool call 與 L3、L4 的 log 如何對應 | L2 呼叫 L3 時帶 `X-Run-Id` header，L3 寫進 log 並連同 `request_id` 轉給 L4【提案】 |
| P4 | L4 Gateway 日後是否開放給 L3 以外的服務（例如報表、離線分析） | 本版只給 L3【決定】；若要開放，需要先加上身分驗證與唯讀權限 |
| P5 | 練習階段之後若要部署到公司伺服器（L3、L4 共用，L1、L2 在個人電腦） | 需要身分驗證與多使用者，屬下一版；L4 Gateway 已經是獨立服務，這部分不需改架構 |

## 5.3 全系統實作順序【提案】

L1、L2、L3 都有假的下一層可以先開發（`fake_l2.py`、`InMemoryStateStore`、`LocalStorageClient`），所以可以平行進行：

| 階段 | L4 | L3 | L2 | L1 |
|---|---|---|---|---|
| 1 | StorageManager 全部方法，以 `LocalStorageClient` 驗收（第 4 部 9 的 1–3） | — | StateStore（記憶體版）、Surface、ReAct、REST/SSE | fake_l2、Client、reducer |
| 2 | L4 Gateway、`StorageClient`（第 4 部 9 的 4–5） | Core + 應用層（ToolRegistry）+ L3 Gateway（三個端點）+ CLI + **state 模組** + worker 骨架 | 停止／繼續、上限、重啟復原 | 版面、對話、控制列 |
| 3 | — | Docs 模組 | 換成 `L3McpStateStore`，**第一次整合 L2–L3–L4** | 對接真正的 L2 |
| 4 | — | Code 模組（含 `code_edit`） | Plan-and-Execute、核准流程（含 `code_edit`） | 核准卡片、儀表板 |
| 5 | — | DB 模組 | Graph、Router、子 agent | 子 agent、評分面板 |
| 6 | — | Memory 模組（`memory_list`、整併） | Memory Bridge、Context Manager、內建 Graph | 設定、多語系、打包 |
| 7 | 全系統驗收（5.1） |||  |

L3 在階段 2 開始前可以先用 `LocalStorageClient` 開發；L4 Gateway 完成後，只要把設定換成 Gateway 的 URL，L3 程式不需修改。
