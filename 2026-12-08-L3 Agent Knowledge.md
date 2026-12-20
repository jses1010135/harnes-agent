# AI Agent 系統規格書 — L3 Agent Knowledge（MCP server）

> 本文件為 L3 MCP server 規格，2026-12-20 依系統整合檢查修訂：新增 state 模組與三個 MCP 端點，`memory_write` 移到 state 端點並新增 `memory_list`，`file_asts` 改為必用。
>
> 各層規格與跨層契約（端點、連線矩陣、資料歸屬、端到端驗收）的總覽見[《系統規格書（整合版）》](2026-12-20-agent-system-spec.md)第 0 部；兩處內容不一致時，以《系統規格書（整合版）》為準。

- 日期：2026-12-08
- 狀態：草稿（待審）；2026-12-14 改為建立在 L4 儲存層 v1.1（SQLite）之上；同日新增 L3 Gateway、code/docs 新增來源工具、memory 模組的 LangGraph 相容 checkpointer；2026-12-18 code 模組新增以 AST 精準修改程式碼（`code_edit`）；2026-12-20 併入系統規格書並整合修訂（state 模組、三個端點）；同日新增與傳輸方式無關的應用層（Tool Registry + 共用 middleware），MCP／CLI／REST 都是其上的 adapter（4.4）
- 範圍：只含 MCP server 本身（不含 agent harness、前端 UI）

> 標記說明：**【決定】** 是使用者在討論中拍板的；**【提案】** 是撰寫者的判斷，可推翻。

---

## 1. 目的與背景

做一個給 agent harness（如 Claude Code、自建 agent）使用的 MCP server，讓 agent 能用少量、一致的工具取得四類 context：

1. **DB**：讀取分散在多種資料庫的資料
2. **Code**：快速索引並查詢大型 codebase（符號、呼叫關係），並能以 AST 精準修改程式碼（以符號為單位，可預覽、可復原）
3. **Memory**：agent 的長短期記憶。另有 **state 模組**保存 L2 的 session、run、事件與 LangGraph checkpoint（可恢復、可回溯），見 7.6【整合】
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
- 程式碼是唯一可寫入的外部來源：**只限**設定為 `editable: true` 的 repo、只能透過 `code_edit` 以符號為單位修改（見 7.2）。**【決定】** 不做 git commit / push / 開分支，修改留在 working tree 給人以 `git diff` 檢查。`dry_run=false` 的 `code_edit` 須由 L2 先向使用者取得核准（《L2 Agent Loop 規格》 9.1）【整合】。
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

本 MCP server 即整體四層架構中的 **L3（Agent Knowledge）**，所有內部資料透過 **L4 儲存層 v2.0**（`StorageManager`，SQLite + FTS5 + sqlite-vec）存取。**【決定】** L4 規格見 [《L4 規格》](2026-12-20-l4-storage-v2.0.md)。

```
┌──────────────┐  MCP (Streamable HTTP / stdio)
│ L2 Agent Loop│ ───────────────────────────────┐
└──────────────┘                                ▼
              ┌──────────────── L3 ─────────────────────────┐
              │ MCP Server (FastMCP)                        │
              │  ├ Module: db ──────────┐ 唯讀直連           │
              │  ├ Module: code         │                    │
              │  ├ Module: memory       │                    │
              │  └ Module: docs         │                    │
              │  Core: Retrieval / URI / Budget / Registry   │
              │                                              │
              │ Indexer Worker（獨立程序）                    │
              │  解析 → 切塊 → embedding → 摘要               │
              └───────┬─────────────────┼───────────────────┘
                      │ StorageManager  │
              ┌───────▼──────── L4 ─────┼────────┐          │
              │ SQLite(WAL)+FTS5+vec    │        │          ▼
              │ Files / JSON / RAM 快取 │        │  公司外部資料庫
              └─────────────────────────┘        │  PG/MySQL/Mongo/ES/Neo4j
                                                  
  外部 Git repos / 文件資料夾：worker 就地讀取，只在 L4 登記路徑（不複製）
  editable repo：server 的 code 模組可經 code_edit 就地寫回（修改紀錄存 L4 code_edits）
```

### 4.1 元件

| 元件 | 職責 |
|---|---|
| MCP Server | 載入模組、註冊工具、處理請求；透過 L4 讀取索引；DB 模組另以唯讀帳號直連外部資料庫；code 模組可修改 editable repo 的檔案（`code_edit`） |
| Core | 模組註冊、統一 URI、分層內容（L0/L1/L2）、混合檢索排序（RRF + rerank）、回傳預算、provider 抽象 |
| Indexer Worker | 透過 L4 的 jobs 介面領取工作，解析來源、產生 embedding 與摘要，透過 L4 寫回 |
| L4 Storage | SQLite + FTS5（全文）+ sqlite-vec（向量）、檔案登記、JSON、RAM 快取；提供 items / chunks / edges / memory / jobs 介面 |

**分工原則**：L4 只提供**原始檢索**（`search_fts`、`search_vector`）與資料存取；**排序策略（RRF、rerank）、摘要、URI 語意都屬於 L3**。L3 不直接寫 SQL、不直接操作 SQLite 虛擬表。

**外部資料庫不經過 L4**：DB 模組查詢的是公司的業務資料庫，由 DB adapter 直連；L4 只存這些資料庫的「結構索引」（collection 的 item 與 chunk）。

### 4.2 Server 與 Worker 的介面（G5）
兩者只透過 L4 溝通：
- Server 需要觸發索引時呼叫 `enqueue_job`（例如 lazy 摘要）。
- Worker 以 `claim_job` 領取，處理後寫回並 `complete_job` / `fail_job`。
- 契約 = L4 的 `StorageManager` 介面與 SQLite schema。換語言實作 worker 時，需直接遵守 L4 的 schema 與交易規則（見 L4 規格 5.2）。

### 4.3 L3 Gateway【決定：要有統一 Gateway；內部設計為提案】

Gateway 是 L3 對 L2 的**唯一入口**。各模組不直接對外，而是把工具（ToolSpec）交給 Gateway 註冊進應用層的 ToolRegistry，再由 MCP／CLI／REST adapter 開出去（見 4.4）。

**三個端點【整合】**：Gateway 在同一個程序、同一個 port（預設 `127.0.0.1:8600`）開三個 MCP 端點，以端點決定工具清單：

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
| 4 | 工具曝光控制（profile） | 依連線的端點（`/mcp`、`/state-mcp`、`/admin-mcp`；stdio 以 `--profile`）決定工具清單【整合】。**這不是權限控管**，只是避免 agent 看到太多工具；本版不驗證身分 |
| 5 | 共通 middleware | 每次工具呼叫：產生 request id、計時、套用逾時（預設 30 秒）、強制 `max_tokens` 截斷與 `next_cursor`、統一錯誤格式、結構化 log。實作在應用層，所有傳輸 adapter 共用（見 4.4） |
| 6 | 健康狀態 | `index_status` 彙整各模組狀態、L4 job 統計、外部 DB 連線狀況 |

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

**目的**：讓 L3 的工具不只能用 MCP 呼叫，也能快速接上 CLI、REST 或日後其他介面，而且**不必重寫** middleware、profile 過濾與錯誤格式。MCP 仍是 L2 使用的唯一介面（《L2 Agent Loop 規格》：L2 ↔ L3 只走 MCP），CLI 與 REST 是給開發、測試、管理與腳本用的。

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
  - **remote（預設）**：以 MCP client 連到執行中的 Gateway（`http://127.0.0.1:8600/{endpoint}`，端點依 `--profile` 對應）。不重複載入 embedding 模型，也不和 server 搶 SQLite 寫入。
  - **`--local`**：在 CLI 程序內直接建立 registry 並 `invoke`，不需要 server 在跑。用於開發、測試與 server 起不來時的除錯；會載入模組與 provider，啟動較慢。Gateway 正在執行時不建議對同一個 `storage/` 執行會寫入的工具。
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

所有資料表由 L4 定義與維護，見 L4 規格第 3.3 節。L3 各模組使用的表：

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
| `conversations`、`runs`、`run_events`、`state_commits`、`checkpoints`、`checkpoint_writes` | L2 的 session、run、事件、checkpoint【整合】 | state |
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
storage: {root: ./storage, embedding_dim: 1024}   # L4 StorageManager
gateway:
  transport: [http, stdio]              # MCP 的傳輸方式
  adapters:                             # 4.4；MCP adapter 一定啟用
    cli: {default_profile: admin, mode: remote}   # remote | local
    rest: {enabled: false, prefix: /api}
  tool_timeout_seconds: 30
  default_max_tokens: 2000
  allowed_roots: [/repos, /data/docs]   # 新增來源時，路徑必須在這些目錄底下
  listen: {host: 127.0.0.1, port: 8600}
  endpoints: {/mcp: agent, /state-mcp: state, /admin-mcp: admin}   # 【整合】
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
  state:                                # 【整合】保存 L2 狀態，不做索引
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
| 修改前內容、diff（供復原） | `code_edits`（L4 規格 3.3 (13)） |
| AST 本身 | `file_asts`（L4 規格 3.3 (14)） |

server 另可用 L4 RAM 快取（`cache_get_or_set`，鍵 = 絕對路徑 + content_hash）保留最近解析過的 tree-sitter 樹物件，避免同一檔案連續修改時重複解析；這只是最佳化，不影響正確性。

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
7. **記錄**：每個被修改檔案的修改前內容、前後 hash、diff 寫入 L4 `code_edits`（一次操作共用一個 `edit_id`），供 `undo` 使用；保留 30 天。
8. **更新 AST 並重新索引**：以第 4 步產生的新樹立即寫入 `file_asts`（新的 hash）；再為每個被修改檔案排入最高優先（priority 0）的索引 job。索引完成前 `search` 可能還看到舊內容；但再次 `code_edit` 不受影響，因為 `file_asts` 已是新版。

**回傳**：`{edit_id, diff, files: [{path, before_hash, after_hash}], reindex: "queued", warnings}`；`dry_run` 時沒有 `edit_id`。diff 超過 `max_tokens` 時截斷，並附各檔案的增減行數。

**專屬工具（admin profile）：新增來源**

| 工具 | 說明 |
|---|---|
| `code_add_repo(name, path, languages?, branch?, editable=false)` | 登記一個新 repo（伺服器上的本地路徑，必須在 `allowed_roots` 內，且為 git repo）。`editable=true` 才允許 `code_edit` 修改此 repo。透過 L4 `register_external_file` 登記檔案（不複製），排入索引 job，立即回傳 `{repo_uri, job_count}`；索引進度以 `index_status` 查看 |

新增的 repo 會寫回 `storage/json/sources.json`（L4 JSON），重啟後保留；`server.yaml` 中的 repo 與以工具新增的 repo 合併使用。

### 7.3 Memory 模組

**範圍（scope）**：`session:{id}`、`user:{id}`、`project:{name}`。由呼叫端傳入字串識別，本版不驗證。

**短期記憶**（L4 `messages` 表）：session 內的事件流，例如使用者指示、決策、工具結果摘要。依 session 保留，預設 30 天後清除。**【提案】** 只清除**已整併**、且 `metadata.source` 不是 `user` 的事件；使用者指示（`source=user`）永久保留，供 L1 重開舊 session 時顯示（《L2 Agent Loop 規格》 10.1）【整合】。

**長期記憶**（L4 `memory_facts` 表，借鑑 Graphiti 的時序事實）：陳述、相關實體、`valid_from`、`invalid_at`、來源事件、信心值。事實同時寫入 `items` 與 chunks，與其他模組共用檢索。
- **整併（consolidation）**：MCP 沒有明確的「session 結束」訊號，因此 **【提案】** 在以下任一條件觸發：同一 session 累積 20 個未整併事件，或該 session 閒置 30 分鐘（worker 定時檢查）。由 LLM 從短期事件抽出事實。
- **衝突處理**：新事實與既有事實語意相近且矛盾時，呼叫 L4 `invalidate_fact`（設 `invalid_at` 並寫入 `supersedes` 邊），不刪除。
- 檢索預設只回 `invalid_at IS NULL` 的事實。

**工具**

| 工具 | 說明 |
|---|---|
| `memory_write(scope, content, kind="event"\|"fact", metadata?)` | 寫入事件（短期）或明確事實（長期）。`metadata` 為 JSON 物件，原樣保存（L2 用它標記 `source`、`run_id`、`message_kind`、`ts`）。**只在 `/state-mcp`**：記憶寫入由 L2 自動處理，agent 不直接寫【整合】 |
| `memory_list(scope, kind?, metadata_filter?, after_id?, limit=100)` | 依時間順序列出某 scope 的短期事件；`metadata_filter` 對 metadata 做鍵值相等比對。L2 用來讀回使用者指示。**只在 `/state-mcp`**【整合】 |
| `memory_context(session_id, user_id?, project?)` | session 開始時呼叫，回傳精簡的「目前已知」摘要（≤ 1,000 tokens） |

記憶檢索使用 Gateway 的 `search(query, modules=["memory"], scope="mem://project:billing", filters={"include_history": false})`；讀取單一事實與其取代歷史用 `read("mem://...")`。

#### Checkpointer

【整合】原本在這裡的 5 個 `checkpoint_*` 工具與 `ctx_checkpoint` 轉接器，已由 **state 模組（7.6）** 取代。L2 的 `StateStore.checkpointer()` 自己實作 LangGraph `BaseCheckpointSaver`，經 `state_commit`、`state_checkpoint_get`、`state_checkpoint_list`、`state_thread_delete` 存取。L4 的 LangGraph 相容 schema 不變。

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

新增的 collection 同樣寫回 `storage/json/sources.json`。

### 7.5 工具總表【整合】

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

### 7.6 State 模組（保存 L2 執行狀態）【整合：依《L2 Agent Loop 規格》 15.2–15.4 新增】

**用途**：保存 L2 的 session、run、SSE 事件與 LangGraph checkpoint，讓 L2 不必連 L4 也能在重啟後恢復、讓 L1 斷線後補送事件。這個模組**不做索引、不參與檢索**：沒有 URI scheme，`search`、`read`、`browse` 不會分派到它；工具只出現在 `/state-mcp` 與 `/admin-mcp`。

**工具與對應的 L4 方法**（L4 方法見《L4 規格》 4.10、4.12）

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
- blob 以 base64 傳輸，L3 解碼後以 bytes 交給 L4，**不解讀內容**，L3 不需要安裝 LangGraph。

**規則**
- 單一 checkpoint 解碼後 ≤ `max_checkpoint_mb`（預設 10 MB；L2 自己的上限是 4 MB，見《L2 Agent Loop 規格》 15.3），超過回 `INVALID_ARGUMENT`。base64 格式錯誤也回 `INVALID_ARGUMENT`。
- `state_commit` 中任何一部分失敗，全部不寫入（L4 交易回滾），回傳錯誤讓 L2 帶同一 `commit_id` 重試。
- `run_id` 不存在回 `NOT_FOUND`。
- 效能目標：`state_commit` 本機 p95 < 100 ms（《L2 Agent Loop 規格》 15.4）。
- 保留：本版不自動清除 session、run、事件（《系統規格書（整合版）》第 0 部 0.10 P2）。

## 8. 傳輸與部署

- 傳輸：Streamable HTTP（集中部署）與 stdio（本機開發）都支援。另有 CLI（`python -m ctxserver.cli`）與選配的 REST（`/api`，同一個 port），兩者與 MCP 共用同一個應用層（見 4.4）。
- **練習階段的部署【整合】**：L1、L2、L3 在同一台使用者電腦（Windows 或 macOS）。Gateway 聽 `127.0.0.1:8600`。L3 可直接以 Python 執行（`python -m ctxserver.server`、`python -m ctxserver.worker`），或用 Docker Desktop 跑下列 Compose。`storage/` 一定要在本機磁碟。
- 部署【提案】：Docker Compose 包含 `server`、`worker`、`ollama`（掛 GPU）；server 與 worker 掛載同一個 `storage/` volume 共用 SQLite 檔案（同一台機器，**不可放在網路磁碟**，SQLite 的檔案鎖在網路檔案系統上不可靠）。embedding 模型在 worker 載入；server 查詢時也需要 embedding，**【提案】** server 同樣載入同一模型，或改呼叫 worker 提供的小型 embedding HTTP 端點，由實作者評估記憶體後決定。
- 設定：單一 `server.yaml`，敏感值（DB 密碼、API key）以環境變數注入。

## 9. 可觀測性
- 結構化 JSON log：每次工具呼叫記錄工具名、參數摘要、耗時、回傳 token 數、錯誤。
- `index_status` 工具與 worker log 回報索引狀況。
- OpenTelemetry tracing 為選配。

## 10. 錯誤處理
- 工具錯誤一律由應用層 pipeline 正規化為 `{code, message, hint}`，再由各 adapter 轉成該傳輸的格式（MCP 錯誤結果、CLI 結束碼、REST HTTP 狀態，見 4.4），含可讀訊息與建議下一步（例如「collection 不存在，請先用 search(modules=["db"])」）。
- 錯誤碼【提案】：`NOT_FOUND`、`INVALID_ARGUMENT`、`READONLY_VIOLATION`、`SOURCE_UNAVAILABLE`、`TIMEOUT`、`PATH_NOT_ALLOWED`、`MODULE_DISABLED`、`CONFLICT`（`code_edit` 的檔案已被他人修改）、`SYNTAX_ERROR`（`code_edit` 修改後語法不正確，未寫入）、`INTERNAL`（未預期的例外；訊息不含堆疊，堆疊只寫 log）。
- 外部 DB 連線失敗不影響其他模組。
- Worker job 失敗重試 3 次（指數退避），之後標記 failed 並保留錯誤。

## 11. 驗收與評估

### 功能驗收
- 四模組可在設定檔中各自開關，關閉的模組其專屬工具不出現，且 `search` / `browse` 不再回傳該模組的結果。
- Gateway：`read` / `browse` 對四種 URI scheme 都能正確分派；未知 scheme 回傳 `NOT_FOUND`。
- Gateway：`search` 不指定 modules 時，同一個問題能同時回傳 code、docs、db 的結果，且一個模組逾時或失敗時其餘結果照常回傳（並在回應中標示失敗的模組）。
- Gateway：`/mcp` 只看到 9 個工具；`/state-mcp` 14 個；`/admin-mcp` 27 個【整合】。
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
- State 模組【整合】（以《L2 Agent Loop 規格》的 `L3McpStateStore` 執行）：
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
│  ├─ core/        # uri, retrieval（RRF、rerank）, budget, providers, L4 client
│  ├─ modules/
│  │  ├─ db/
│  │  ├─ code/
│  │  ├─ memory/
│  │  ├─ docs/
│  │  └─ state/     # 【整合】保存 L2 狀態
│  ├─ server.py    # 啟動 Gateway（MCP adapter，選配 REST adapter）
│  ├─ cli.py       # `python -m ctxserver.cli` 入口
│  └─ worker.py    # 索引 worker 入口
├─ storage/        # L4 StorageManager 實作與 migrations
├─ eval/           # 檢索評估語料與腳本
└─ tests/
```

## 13. 建議實作順序【提案】
1. Core（URI、混合檢索、budget、provider）+ L4 StorageManager + 應用層（ToolRegistry、pipeline）+ Gateway 骨架（router、search/read/browse）+ MCP 與 CLI adapter + worker 骨架。REST adapter 有需要時再加
2. Docs 模組：最直接驗證 L0/L1/L2 與混合檢索
3. Code 模組（先做索引與查詢，再做 `code_edit`）
4. DB 模組
5. Memory 模組：依賴最多 LLM 判斷，放最後

【整合】state 模組不依賴其他模組，應在第 1 步完成後**最先**做（L2 要靠它保存狀態）；全系統順序見《系統規格書（整合版）》第 0 部 0.11。

## 14. 留給實作者決定
- embedding 在 server 端的提供方式（見第 8 節）。
- `calls` 關係的名稱解析策略細節（`rename` 找參照時沿用同一套）。
- `code_edit` 各語言「主體」節點的對應（如 Python `block`、TypeScript `statement_block`）與 `delete` 時「緊鄰註解」的判定規則。
- chunk 大小、RRF 參數等檢索超參數（以第 11 節評估結果調整）。
- 測試框架與 CI 設定。
- CLI 框架（Typer、Click 或 argparse）與 REST adapter 是否在練習階段實作。
- 實際使用的本地 LLM 型號（需能穩定輸出 JSON 與中文）。
- LangGraph 版本由 L2 鎖定；L3、L4 只需維持 checkpoint schema 相容【整合】。
- MongoDB 抽樣推斷 schema 的取樣數與「欄位出現率」門檻。
- 各 adapter 的整合測試環境（建議以 Docker Compose 起各資料庫的測試容器）。
