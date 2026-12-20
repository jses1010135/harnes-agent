# AI Agent 系統規格書 — L2 Agent Loop

> 本文件為 L2 Agent Loop 規格 v1.4（由 v1.3 整合修訂，見「v1.3 → v1.4」）。
>
> 各層規格與跨層契約（端點、連線矩陣、資料歸屬、端到端驗收）的總覽見[《系統規格書（整合版）》](2026-12-20-agent-system-spec.md)第 0 部；兩處內容不一致時，以《系統規格書（整合版）》為準。

- 日期：2026-12-14（v1.1 修訂：2026-12-20；v1.2 修訂：2026-12-20；v1.3 修訂：2026-12-20）
- 版本：v1.4（整合修訂，草稿待審）
- 範圍：只含 L2（agent loop、對 L1 的 REST/SSE 介面、對 L3 與外部 MCP server 的工具呼叫）。L1 UI、L3 MCP server 由其他負責人實作，本文件只寫 L2 對它們的**需求與契約**。
- **L2 只連接 L1 與 L3。【決定】** L2 不連接 L4，也不直接連任何資料庫；需要保存的狀態一律透過 L3 的 MCP 工具存取。外部 MCP server 是工具來源，不算一層，L2 仍直接連線。【決定】
- 技術選型：Python 3.11+、LangGraph、FastAPI（REST + SSE）、MCP Python SDK（client）、LangSmith

> 標記說明：**【決定】** 是使用者拍板的；**【提案】** 是撰寫者的判斷，可推翻。

### 修訂摘要（v1.0 → v1.1）

| # | 修改 |
|---|---|
| C1 | 新增三個**內建 Graph 範例**：Reflexion、Evaluator-Optimizer、Deep Research（第 7.4 節）。以 Graph 形式提供，不改動 Surface 與上層架構。【決定】 |
| C2 | Router 判斷原則加入內建 Graph（第 6 節） |
| C3 | 新增 `evaluation` 事件（第 13.2 節）、`graphs` 設定區塊（第 17 節）、對應驗收項目（第 20 節） |

### 修訂摘要（v1.1 → v1.2）

| # | 修改 |
|---|---|
| D1 | L2 只連接 L1 與 L3，**移除與 L4 的連接**。【決定】 |
| D2 | L2 的執行狀態（run、事件、checkpoint）改為透過 **L3 提供的 state MCP 工具**存取（第 15 節重寫）。【決定】 |
| D3 | 新增 `pause_reason=state_unavailable`，以及 L3 不可用時的處理（第 15.5、19 節） |
| D4 | 外部 MCP server 維持由 L2 直接連線，不視為一層。【決定】 |
| D5 | 新增附錄 A：L2 整體與每個 loop 的流程圖（Mermaid） |

### 修訂摘要（v1.2 → v1.3）

依《L1 UI 規格 v1.0》第 14 節（R1–R9）補上 L1 需要的介面。

| # | 修改 | 對應 |
|---|---|---|
| E1 | 思考過程改用獨立事件 `llm.thinking`，`llm.token` 只帶最終回答（13.2、15.4）。【決定】 | R1 |
| E2 | 使用者指示記錄在 **L3 的記憶**，新增 `GET /sessions/{id}/messages` 讀回（10.1）。【決定】 | R2 |
| E3 | Graph 以 Pydantic `args_model` 宣告參數，`GET /loops` 回傳 JSON Schema（7.3）。【決定】 | R3 |
| E4 | session 標題由 LLM 產生，使用者可改名：`PATCH /sessions/{id}`、`session.updated` 事件（13.1.1）。【決定】 | R4 |
| E5 | `GET /sessions` 附狀態摘要，**並**新增全域 SSE `GET /events`（13.1.1、13.2.1）。【決定】 | R5 |
| E6 | 規定 `approval.requested` 的欄位（13.2）。 | R6 |
| E7 | 核准作廢時發 `approval.resolved(decision=void)`，之後再送核准回 `409`（9.2）。【決定】 | R7 |
| E8 | **不新增**換 loop 的端點；第一步前要換 loop 一樣走「停止 → resume 帶 loop」（6、13.4）。【決定】 | R8 |
| E9 | `queued` 可以停止，直接變成 `paused(user_stop)`（3.1）。【決定】 | R9 |
| E10 | L3 state 模組新增 session 工具，run 記錄加 `pending_approvals`（15）；L3 記憶需提供依 scope 列出的工具（23）。 | E2、E4、E5 |

### 修訂摘要（v1.3 → v1.4，整合修訂）【整合】

與 L3、L4 合併成系統規格時，為了讓各層一致所做的修改（《系統規格書（整合版）》第 0 部 0.5 的檢查項）。

| # | 修改 | 對應 |
|---|---|---|
| H1 | Deep Research 與範例改用 L3 Gateway 的 `search` / `read`（7.4.3、9.1） | K2 |
| H2 | L3 的 `code_edit`（`dry_run=false`）會修改 repo 檔案，改為需要使用者核准（9.1、17、20） | K4 |
| H3 | L3 的 state 模組、`memory_write` 的 `metadata`、`memory_list` 已由 L3 提供（《L3 規格》 7.3、7.6），15.2 與 23 改為已確認 | K1、K3 |
| H4 | 15.3 更正 L3 工具數上限為 ≤ 10；15.4 新增 checkpointer 暫存寫入的說明 | K11、K16 |

---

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
- 進度：沒有計畫，顯示「第 N 輪」與目前動作（例如「呼叫 search」【整合】）。【決定】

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
- **search**：依子問題呼叫 L3 的 `search`，以 `modules` 指定 `docs`、`code`、`db`、`memory`（可一次多個）【整合】。設定檔若有提供網路搜尋的外部 MCP server，也可以使用（仍需核准）。
- **read**：對搜尋結果中最相關的項目取細節：`read`（文件、程式碼、DB 結構與查詢語法、記憶都用它）、`code_symbol`、`code_overview`、`db_query`【整合】。已讀過的 URI 記在 `scratch.visited`，不重複讀取。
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
| L3 MCP server | Streamable HTTP 或 stdio | **自動**；唯一例外是 `code_edit` 在 `dry_run=false` 時會修改 repo 檔案，**需要使用者核准**（`approval_required_tools`，見 17）【整合】 |
| 外部 MCP server（設定檔列出） | Streamable HTTP 或 stdio | **一律要使用者核准**【決定】 |
| L2 內建（`spawn_subagent`、`wait_subagents`） | — | 自動 |

- 工具名稱一律加上 server 前綴，避免撞名：`l3.search`、`github.create_issue`。
- **L3 的 `memory_write` 不開放給 agent。** 記憶寫入全部由 L2 自動處理（第 10 節）。agent 以 `search(modules=["memory"])` 與 `memory_context` 讀取記憶。L3 把 `memory_write`、`memory_list` 放在 state 端點，agent 用的 `/mcp` 端點本來就看不到【整合】。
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

- 長期事實的萃取與整併由 L3 負責（依 L3 規格 7.3 的觸發條件），L2 不做。
- 記憶寫入為**非同步、盡力而為**：失敗只記錄 log 並發 `memory.error` 事件，不阻擋 run。
- 寫入走背景佇列，不佔用 step 時間，也不計入步數。

### 10.1 使用者指示的記錄與讀回【決定：放在 L3 的記憶】

L1 重新打開舊 session 時，需要看到使用者當初下過的指示。這些指示**只記錄在 L3 的記憶**，不另外寫入 state 事件。

- 寫入時機：建立任務（`message_kind=task`）、修改指示（`edit`）、`resume` 附 `edit_prompt`（`resume`）。
- 寫入內容：`memory_write(scope="session:{id}", kind="event", content=指示原文, metadata={source: "user", run_id, message_kind, ts})`。指示原文完整保存，不摘要。
- **重試。【提案】** 一般記憶寫入失敗只記錄；使用者指示因為要給 L1 顯示，失敗時在背景重試 3 次（指數退避），仍失敗發 `memory.error`（`data.user_message_lost=true`）。重試不阻擋 run。
- **讀回：** `GET /sessions/{id}/messages` → L2 呼叫 L3 的記憶列出工具（第 23 節），篩選 `metadata.source=user`，依 `ts` 排序，回傳 `[{run_id, message_kind, text, ts}]`。
- 寫入還在佇列中的指示，L2 也會從記憶體併入回傳結果（依 `run_id` + `ts` 去重），避免剛送出的指示暫時看不到。【提案】
- L3 不可用時，`GET /sessions/{id}/messages` 回 `503`。
- 限制：記憶由 L3 管理，若 L3 日後整併或清除 session 範圍的事件，舊指示可能讀不回來。需與 L3 負責人確認 `source=user` 的事件不被清除（第 23 節）。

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

L2 只連接 L1 與 L3，因此 L2 的執行狀態**透過 L3 提供的 state MCP 工具**存取。【決定】L2 內部只依賴 `StateStore` 介面，正式實作是 `L3McpStateStore`；L3 背後如何保存（例如存進 L4），L2 不需要知道。L3 由其他負責人實作，**以下是 L2 對 L3 的需求，需與 L3 負責人確認**。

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

### 15.2 需要 L3 提供的 state 工具

L3 新增 **`state` 模組**（已確認，規格見《L3 規格》 7.6）【整合】。依 L3 規格的模組化設計（L3 G1：新增模組不需改核心），這個模組只負責保存 L2 的狀態，**不做索引、不參與檢索**。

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

### 15.3 對 L3 state 模組的規定
- **對 agent 隱藏。** state 工具只給 L2 程式使用，不能出現在 agent 的工具清單中。建議 L3 以**獨立的 MCP 端點**提供（例如 `/state-mcp`），這樣 L3 對 agent 的工具數仍符合 L3 規格 G3（≤ 10 個）【整合】。【提案】L2 端也會在 Tool Gateway 把 state 工具列為隱藏，作為第二道保護。
- **checkpoint 以不透明的 blob 傳遞。** L2 用 LangGraph 的 serializer 序列化後以 base64 傳送；L3 只負責保存，不解析內容。
- **大小上限。** 單一 checkpoint 預設上限 4 MB【提案】。超過時 L2 先觸發 context 壓縮（第 11 節）再寫入；仍超過則 run 暫停並記錄錯誤。
- **冪等。** `state_commit` 帶 `commit_id`，L3 收到重複的 `commit_id` 時直接回傳原結果，讓 L2 可以安全重試。

### 15.4 效能考量
每個 step boundary 都要寫一次 checkpoint，因此：
- 每個 step boundary 只呼叫**一次** `state_commit`，把 run 狀態、事件與 checkpoint 合併送出，不拆成多次呼叫。
- `llm.token`、`llm.thinking` 的即時片段（`final=false`）**不寫入** state，只即時推給 SSE；step 結束時各寫入一筆 `final=true` 的彙整事件（該 step 的完整文字）。重連時補送的是彙整後的事件，L1 以 `step_id` 取代未完成的串流文字。【提案】
- L2 在記憶體中保留每個 run 最近 500 筆事件，SSE 重連時優先從記憶體補送，不夠才呼叫 `state_events_read`。【提案】
- 目標：`state_commit` 在本機 p95 < 100 ms【提案】，以免拖慢每個 step。
- **checkpointer 暫存寫入【整合】**：LangGraph 在節點執行中會呼叫 saver 的 `put_writes`，在 superstep 結束時呼叫 `put`。`StateStore.checkpointer()` 回傳的 saver 不直接呼叫 L3，而是先把這些寫入暫存在記憶體，由 `after_step` 的 `state_commit` 一次送出；`get_tuple` / `list` 先查暫存、再查 L3。這樣才能做到「每個 step 只呼叫一次 `state_commit`」。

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
    approval_required_tools: [code_edit]   # 【整合】L3 中唯一會修改外部來源的工具；dry_run=true 時免核准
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
31. **code_edit 核准**【整合】：agent 呼叫 `l3.code_edit`（`dry_run=false`）時出現 `approval.requested`；拒絕後 repo 檔案不變；`dry_run=true` 不需要核准。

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
11. 換成 L3McpStateStore（等 L3 的 state 模組完成）

## 23. 對其他層的依賴與待確認事項

| 對象 | 事項 |
|---|---|
| L3 | MCP 端點位址與傳輸方式；`memory_context` 需要的 `user_id` / `project` 值；L3 規格中 `memory_write` 的使用者改為 L2 本身（不是 agent） |
| L3 | **新增 state 模組與獨立的 state MCP 端點**（第 15.2–15.4 節）：工具清單、單一交易的 `state_commit`、冪等、checkpoint 大小上限、效能目標；v1.3 新增 session 工具與 run 的 `pending_approvals` 欄位 |
| L3 | **記憶**（v1.3）：`memory_write` 接受並保存 `metadata`；提供依 `scope` 與 `kind` 列出記憶的工具（例如 `memory_list(scope, kind, metadata_filter?)`），並與 `memory_write` 一樣**對 agent 隱藏**，供 L2 讀回使用者指示（10.1）；`metadata.source=user` 的事件不可被整併或清除 |
| L1 | 《L1 UI 規格 v1.0》第 14 節的 R1–R9 已在 v1.3 處理；《L1 UI 規格 v1.1》已依 v1.3 更新 |

【整合】上表三項 L3 事項都已在《L3 規格》處理：端點與 profile 見《L3 規格》 4.3；state 模組見 7.6；`memory_write` 的 `metadata`、`memory_list`、`source=user` 不清除見 7.3。

## 24. 留給實作者決定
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
