# L3 Agent Knowledge 實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 做出 L3。L3 Gateway 是一個 server 程序，在 127.0.0.1:8600 開 `/mcp`（9 個工具）、`/state-mcp`（14 個）、`/admin-mcp`（27 個）三個 MCP 端點。另外有一個獨立的索引 worker 程序，和一個連 `/admin-mcp` 的 CLI。所有內部資料都只經 `AsyncStorageClient` 存到 L4。

**Architecture:** 應用層與傳輸方式無關。每個工具是一個 `ToolSpec`（名稱、參數模型、所屬 profile、handler），註冊在 `ToolRegistry`。所有呼叫都走同一條 pipeline：產生 request id → 驗證參數 → 呼叫 → 對應錯誤 → 套用回傳預算。MCP adapter 依 profile 把 registry 掛成三個 FastMCP 端點。知識模組（code、docs、db、memory、state）與 Core（URI、檢索、預算）只依賴 registry 和 `Ctx`，不直接接觸 MCP。

**Tech Stack:** Python 3.11+、fastmcp 4.2（Streamable HTTP）、Starlette + uvicorn、pydantic 2、ctxstore-client（L4 計畫產出）、tree-sitter 0.27 + tree-sitter-python、pypdf、psycopg 3、httpx（Ollama）、PyYAML、pytest + pytest-asyncio；測試另外依賴 `ctxstore`（啟動真的 L4 Gateway）。

**Spec:** `2026-12-21-system-spec.md`（v3.1 精簡版）的 §1（L3 列與連線規則）、§2.1–2.3 中 L3 的步驟、§3.2 全節、§3.3 的「L3 state 工具與 L4 方法的對應」。精簡版沒寫的細節以本計畫的「補充決定」為準。L4 的介面以 `docs/superpowers/plans/2026-12-26-l4-storage-gateway.md` 為準。

**前置條件：** L4 計畫已完成（`ctxstore`、`ctxstore-client` 可安裝）。

## Global Constraints

- 只聽 `127.0.0.1:8600`；三個端點 `/mcp`、`/state-mcp`、`/admin-mcp` 在同一個程序、同一個 port。
- 端點與工具：`/mcp` = `search`、`read`、`browse`、`index_status`、`db_query`、`code_symbol`、`code_overview`、`code_edit`、`memory_context`（9 個）；`/state-mcp` = 12 個 `state_*` 加上 `memory_write`、`memory_list`（14 個）；`/admin-mcp` = 以上全部，再加 `code_add_repo`、`docs_add`、`index_refresh`、`source_remove`（27 個）。
- 工具參數名稱、預設值完全照規格 §3.2 的表（例如 `search(..., mode="hybrid", limit=10)`、`state_events_read(..., limit=500)`、`memory_list(..., limit=100)`）。
- 工具錯誤一律是 `{code, message, hint}`，錯誤碼只能用：`NOT_FOUND`、`INVALID_ARGUMENT`、`READONLY_VIOLATION`、`SOURCE_UNAVAILABLE`、`TIMEOUT`、`PATH_NOT_ALLOWED`、`MODULE_DISABLED`、`CONFLICT`、`SYNTAX_ERROR`、`INTERNAL`。
- L3 只透過 `StorageClient`／`AsyncStorageClient` 存取 L4；不寫 SQL、不開啟 `storage/`。
- 公司資料庫只能用唯讀方式連線；`db_query` 不得執行任何寫入。
- `code_edit` 寫入 L4 用一次 `batch`，內容是 `record_code_edit`、`save_ast`、`enqueue_job(priority=0)`；batch 失敗時要用修改前內容還原檔案，並回 `SOURCE_UNAVAILABLE`。
- checkpoint 與 writes 的內容在 MCP 上以 base64 傳遞，L3 不解讀。
- L3 不主動連 L2；worker 與 server 只透過 L4 的 jobs 交換工作。

## 補充決定（精簡版未規定，本計畫補上）

| # | 決定 |
|---|---|
| D1 | 套件 `agentknow`，放在 `l3/`。三個進入點：`python -m agentknow.server`、`python -m agentknow.worker`、`python -m agentknow.cli`，共用 `server.yaml`。 |
| D2 | MCP 錯誤的傳法：handler 拋 `ToolError` 時，MCP adapter 改拋 `fastmcp.exceptions.ToolError(json.dumps({"code","message","hint"}, ensure_ascii=False))`，所以 MCP 結果是 `isError=true`、文字內容就是這個 JSON。成功時回 structured content（dict）。 |
| D3 | L4 錯誤對應：`NOT_FOUND`→`NOT_FOUND`；`READONLY_VIOLATION`→`READONLY_VIOLATION`；`CONFLICT`→`CONFLICT`；`TIMEOUT`→`TIMEOUT`；`STORAGE_BUSY`、L4 的 `INTERNAL`、連不上→`SOURCE_UNAVAILABLE`（連不上時 hint 為「請確認 L4 Storage Gateway 已啟動」）；L4 的 `INVALID_ARGUMENT`→`INTERNAL`（表示 L3 自己送錯參數）。 |
| D4 | 回傳預算：`budget.max_tokens` 預設 4000，token 數估為 `ceil(字元數 / 2)`。超過時截斷，並回傳 `truncated: true` 與 `next_cursor`。工具逾時預設 `tool_timeout_seconds: 30`。 |
| D5 | URI 形式：`code://{repo}`、`code://{repo}/{relpath}`（目錄或檔案）、`code://{repo}/{relpath}#{Qualified.name}`（符號）；`doc://{collection}/{relpath}`、`#s{n}`（第 n 個 section，從 1 起）；`db://{source}/{schema}/{table}`；`mem://{scope}/{id}`。模組對應：code→`code`、doc→`docs`、db→`db`、mem→`memory`。 |
| D6 | 混合檢索：同時呼叫 `search_fts` 與 `search_vector`（各取 `limit*3` 筆），以 RRF（k=60）合併；同一個 item 取最好的排名；`mode="exact"` 只走 FTS。`filters` 支援 `kind`、`language`，取得 item 之後再過濾。命中片段截為 300 字元。 |
| D7 | Embedding：`embedding.provider: ollama`（`http://127.0.0.1:11434/api/embed`，model `bge-m3`，dim 1024）；測試用 `HashEmbedder(dim)`，以詞的雜湊建出 bag-of-words 向量並正規化，結果可重現。 |
| D8 | 本版的程式碼語言只支援 Python（tree-sitter-python）。其他副檔名照樣登記，但不解析，`index_status` 會列為 `unsupported`。 |
| D9 | 文件格式：`.md`（依標題切 section）、`.txt`（每 1500 字元一個 section）、`.pdf`（每頁一個 section，用 pypdf）。chunk 為 800 字元的視窗，重疊 100 字元。摘要以規則產生：l0 是第一個標題或檔名，l1 是 section 標題清單。本版不用 LLM 摘要。 |
| D10 | 本版的資料庫 adapter 只做 `sqlite`（給測試與本機使用）與 `postgres`；`server.yaml` 中出現其他類型時拒絕啟動，並註明要等後續計畫（MySQL／Mongo／ES／Neo4j）。 |
| D11 | 唯讀三層：(1) 設定要求使用唯讀帳號，寫在文件上；(2) 連線層：sqlite 以 `mode=ro` 開啟並設 `PRAGMA query_only=ON`，postgres 用 `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY` 加 `statement_timeout`；(3) 語句檢查：去掉註解後只能有一個語句，而且第一個關鍵字是 `select`、`with`、`explain` 或 `show`，否則回 `READONLY_VIOLATION`。`max_rows` 上限 1000。 |
| D12 | 記憶：`memory_write(kind="fact")` 對應 `save_fact`（statement = content，並帶 embedding）；其他 kind 對應 `save_message`，其中 `session_id` 取自 `session:{id}` 型的 scope，`role` 取 `metadata.role`，沒有時用 `"system"`。本版沒有自動整併（沒有 LLM），事實只經 `memory_write(kind="fact")` 寫入。 |
| D13 | `memory_context` 回傳 `{facts: [{uri, scope, statement}], instructions: [str]}`。facts 是 `session:{id}`、`user:{user_id}`、`project:{project}` 各 scope 中仍有效的事實；instructions 是該 session 最近 20 筆 `metadata.source=user` 的內容。整體套用預算。 |
| D14 | 來源清單：`server.yaml` 的 `repos`、`docs`、`databases` 是設定來源；以工具新增的來源存在 L4 的 JSON `sources`（`{repos: [...], docs: [...]}`）。`source_remove` 只能移除 JSON 裡的來源；試圖移除設定來源時回 `INVALID_ARGUMENT`，hint 為「請從 server.yaml 移除」。`code_add_repo` 與 `docs_add` 的 path 必須在 `allowed_roots` 之下，否則回 `PATH_NOT_ALLOWED`。 |
| D15 | 工作種類（`jobs.kind`）：`index_repo {repo}`、`index_file {file_id}`、`index_docs {collection}`、`index_doc {file_id}`、`introspect_db {source}`。`dedupe_key` 為 `f"{kind}:{主鍵}"`；`code_edit` 之後的重新索引排 `priority=0`，一般索引排 10。 |
| D16 | AST 格式（`json_zlib`）：只保留具名節點，形式為 `{"t": type, "s": [row, col], "e": [row, col], "n": name?, "c": [children]}`。 |
| D17 | `code_edit` 語意：uri 必須是符號（`undo` 除外，`undo` 只看 `edit_id`）。`replace` 換掉整個符號範圍；`replace_body` 換掉 tree-sitter 的 `body` 欄位，並把 `new_code` 縮排成 body 的縮排；`insert_before`／`insert_after` 把 `new_code` 縮排成符號的縮排，與符號之間隔一個空行；`delete` 刪掉符號範圍與其後的一個空行；`rename` 把定義檔，以及經 `calls`／`imports`／`references` 入邊指到它的檔案中，所有名稱相同的 `identifier` 節點改名。保留原檔的換行（CRLF／LF）與 UTF-8 BOM；非 UTF-8 檔回 `INVALID_ARGUMENT`。`expected_hash` 是目前檔案 bytes 的 SHA-256，不符時回 `CONFLICT`。repo 不是 `editable` 時回 `READONLY_VIOLATION`。修改後重新解析，有錯誤節點就回 `SYNTAX_ERROR`，檔案不動。寫入時先寫暫存檔，再用 `os.replace`。`undo` 時每個檔案目前的 hash 都必須等於 `after_hash`，否則回 `CONFLICT`。 |
| D18 | `code_edit` 的結果：`{edit_id, op, dry_run, diff, files: [path], new_hashes: {path: sha256}, reindex: "queued" \| None}`；`dry_run=true` 時不寫檔、不寫 L4，`edit_id` 為 None。 |
| D19 | 啟動：L4 連不上時 server 照常啟動，需要 L4 的工具回 `SOURCE_UNAVAILABLE`；連得上但版本不符（`StorageVersionError`）時以代碼 2 結束。worker 連不上 L4 時每 5 秒重試。 |

## Review Focus

1. **agent 傳來不存在或格式錯的 URI**：例如 `read("code://")` 或 `read("http://x")`，應回 `INVALID_ARGUMENT`，`read("code://r/nope.py")` 應回 `NOT_FOUND`，都不能變成 `INTERNAL`。由 Task 4 的 `test_read_bad_uris` 鎖住。
2. **索引後檔案又被改，再用 `code_edit`**：檔案 hash 已和 AST 不同時，code_edit 必須重新解析目前內容，不能用過期的 AST 或行號，否則會改錯位置。由 Task 8 的 `test_edit_uses_current_file_not_stale_index` 鎖住。
3. **CRLF 檔案**：在 Windows 存的 CRLF 檔經 `code_edit` 之後，全檔都要維持 CRLF，不能混成 LF。由 Task 8 的 `test_edit_preserves_crlf` 鎖住。
4. **`db_query` 偷寫入**：`with x as (delete from t returning *) select * from x`、`select 1; drop table t`、`/* */ update t set a=1` 都必須擋下，資料表不能被改動。由 Task 9 的 `test_db_query_blocks_sneaky_writes` 鎖住。
5. **L4 暫時中斷**：server 執行中 L4 重啟，工具應回 `SOURCE_UNAVAILABLE` 而不是當機，L4 回來後不必重啟 L3 就恢復。由 Task 11 的 `test_l4_restart_recovers` 鎖住。

---

## 檔案結構

```
l3/
├─ pyproject.toml              # 依賴 ctxstore-client、fastmcp、tree-sitter、tree-sitter-python、pypdf、psycopg、httpx、pyyaml；test 另加 ctxstore
├─ server.yaml                 # 範例設定
├─ src/agentknow/
│  ├─ config.py                # ServerConfig、load_config()
│  ├─ app/
│  │  ├─ errors.py             # ToolError、錯誤碼、from_storage_error()
│  │  ├─ registry.py           # ToolSpec、ToolRegistry、PROFILES
│  │  ├─ pipeline.py           # Ctx、run_tool()
│  │  └─ budget.py             # estimate_tokens()、truncate_text()、fit_list()
│  ├─ core/
│  │  ├─ uri.py                # Uri、parse_uri()、module_of()
│  │  ├─ embed.py              # Embedder、OllamaEmbedder、HashEmbedder
│  │  └─ retrieval.py          # hybrid_search()
│  ├─ modules/
│  │  ├─ generic.py            # search、read、browse、index_status、memory_context
│  │  ├─ state.py              # 12 個 state_* 工具
│  │  ├─ memory.py             # memory_write、memory_list
│  │  ├─ sources.py            # 來源清單、code_add_repo、docs_add、index_refresh、source_remove
│  │  ├─ docs/{parse,index}.py
│  │  ├─ code/{parse,index,tools,edit}.py
│  │  └─ db/{adapters,index,tools}.py
│  ├─ adapters/mcp.py          # build_app(registry, ctx_factory) -> Starlette
│  ├─ server.py  worker.py  cli.py
│  └─ tools.py                 # build_registry(config) -> ToolRegistry（把所有模組註冊進來）
└─ tests/
   ├─ conftest.py              # l4（真的 L4 Gateway）、ctx、call()、l3_server
   └─ test_*.py
```

---

### Task 1: 設定、應用層 pipeline、測試基礎

**Files:**
- Create: `l3/pyproject.toml`、`l3/server.yaml`、`src/agentknow/config.py`、`app/errors.py`、`app/registry.py`、`app/pipeline.py`、`app/budget.py`、`core/embed.py`
- Test: `tests/conftest.py`、`tests/test_pipeline.py`、`tests/test_budget.py`

**Interfaces:**
- Consumes: `ctxstore_client.AsyncStorageClient`、`request_id_var`、各種 `StorageError`（L4 計畫 Task 1、12）。
- Produces:
  - `ServerConfig`（pydantic）：`host="127.0.0.1"`、`port=8600`、`storage_url="http://127.0.0.1:8650/v1"`、`embedding: {provider: "ollama" | "hash", model="bge-m3", dim=1024, url="http://127.0.0.1:11434"}`、`modules: {code, docs, db, memory, state: bool}`（預設全部 True）、`repos: list[{name, path, languages=["python"], branch=None, editable=False}]`、`docs: list[{collection, path}]`、`databases: list[{name, type: "sqlite" | "postgres", dsn_env: str, schemas: list[str] | None}]`、`allowed_roots: list[Path]`、`budget: {max_tokens=4000}`、`tool_timeout_seconds=30`。`load_config(path) -> ServerConfig`；databases 的 type 不支援時拋 `ValueError`（D10）。
  - `ToolError(code: str, message: str, hint: str = "")`：`.to_dict() -> {code, message, hint}`；`ERROR_CODES: frozenset`（Global Constraints 的 10 個）；`from_storage_error(e: StorageError) -> ToolError`（D3）。
  - `ToolSpec(name: str, description: str, params: type[BaseModel], handler: Callable[[Ctx, BaseModel], Awaitable[dict]], profiles: frozenset[str], module: str)`。profile 只有 `"agent"`、`"state"`、`"admin_only"` 三種；`/admin-mcp` 顯示所有工具。`ToolRegistry.register(spec)`（名稱重複時 `ValueError`）、`.get(name)`、`.for_endpoint(endpoint: Literal["mcp", "state-mcp", "admin-mcp"]) -> list[ToolSpec]`。
  - `Ctx`（dataclass）：`request_id: str`、`storage: AsyncStorageClient`、`config: ServerConfig`、`embedder: Embedder`、`db: dict[str, DBAdapter]`（Task 9 填入）。`CtxFactory = Callable[[], Ctx]`。
  - `async run_tool(registry, make_ctx: CtxFactory, name: str, args: dict) -> dict`：(1) `request_id = uuid4().hex`，並設定 `request_id_var`；(2) 找不到工具 → `NOT_FOUND`；(3) 模組在設定中關閉 → `MODULE_DISABLED`；(4) `params.model_validate(args)` 失敗 → `INVALID_ARGUMENT`（message 列出欄位）；(5) 以 `asyncio.wait_for(..., tool_timeout_seconds)` 呼叫，逾時 → `TIMEOUT`；(6) `StorageError` → `from_storage_error`；其他例外 → `INTERNAL`（message 固定為 `"internal error"`，堆疊寫 log）；(7) 每次呼叫寫一行 JSON log：`{request_id, tool, ms, code}`。成功時回傳 handler 的 dict；失敗時拋 `ToolError`。
  - `estimate_tokens(text: str) -> int`、`truncate_text(text: str, max_tokens: int, offset: int = 0) -> tuple[str, int | None]`（回傳截好的文字與下一個 offset）、`fit_list(items: list[dict], max_tokens: int) -> tuple[list[dict], bool]`（以 `json.dumps` 長度估算，回傳放得下的部分與是否截斷）。
  - `Embedder` protocol：`dim: int`、`async embed(texts: list[str]) -> list[list[float]]`；`HashEmbedder(dim)`、`OllamaEmbedder(url, model, dim)`（回傳長度 ≠ dim 時 `ValueError`）；`make_embedder(cfg) -> Embedder`。
  - 測試 fixtures（`conftest.py`）：`l4`：在背景執行緒用 uvicorn 啟動 `ctxstore` Gateway，`embedding_dim=4`，root 在 `tmp_path`，port 隨機，提供 `.url`、`.stop()`、`.start()`；`cfg`：`ServerConfig(storage_url=l4.url, embedding={"provider": "hash", "dim": 4}, allowed_roots=[tmp_path])`；`ctx`；`call(name, **args)`：以 `build_registry(cfg)` 加 `run_tool` 執行。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_unknown_tool(call): 
    with pytest.raises(ToolError) as e: await call("nope")
    assert e.value.code == "NOT_FOUND"

async def test_validation_error(registry_with_echo, make_ctx):
    with pytest.raises(ToolError) as e: await run_tool(registry_with_echo, make_ctx, "echo", {"n": "x"})
    assert e.value.code == "INVALID_ARGUMENT" and "n" in e.value.message

async def test_module_disabled(registry_with_echo, make_ctx_echo_disabled):
    with pytest.raises(ToolError) as e: await run_tool(registry_with_echo, make_ctx_echo_disabled, "echo", {"n": 1})
    assert e.value.code == "MODULE_DISABLED"

async def test_storage_errors_mapped(registry_with_raiser, make_ctx):
    for exc, code in [(StorageNotFoundError("NOT_FOUND", "x"), "NOT_FOUND"), (StorageBusyError("STORAGE_BUSY", "x"), "SOURCE_UNAVAILABLE"),
                      (StorageUnavailableError("UNAVAILABLE", "x"), "SOURCE_UNAVAILABLE"), (StorageInvalidArgument("INVALID_ARGUMENT", "x"), "INTERNAL")]:
        with pytest.raises(ToolError) as e: await run_tool(registry_with_raiser(exc), make_ctx, "raiser", {})
        assert e.value.code == code

async def test_unexpected_exception_hides_details(registry_with_raiser, make_ctx):
    with pytest.raises(ToolError) as e: await run_tool(registry_with_raiser(RuntimeError("secret path /etc")), make_ctx, "raiser", {})
    assert (e.value.code, e.value.message) == ("INTERNAL", "internal error")

async def test_timeout(registry_with_sleeper, make_ctx_timeout_01):
    with pytest.raises(ToolError) as e: await run_tool(registry_with_sleeper, make_ctx_timeout_01, "sleeper", {})
    assert e.value.code == "TIMEOUT"

def test_truncate_text_cursor():
    text = "中" * 10000
    part, nxt = truncate_text(text, 100)
    assert estimate_tokens(part) <= 100 and nxt == len(part)
    assert truncate_text(text, 100, offset=nxt)[0] == text[nxt:nxt + len(part)]

async def test_hash_embedder_deterministic_and_normalized():
    e = HashEmbedder(4); [a] = await e.embed(["請假 流程"]); [b] = await e.embed(["請假 流程"])
    assert a == b and abs(sum(x * x for x in a) - 1) < 1e-6
```

`registry_with_echo` 等 fixture 會註冊一個測試用 ToolSpec（`echo(n: int)`、`raiser()`、`sleeper()`），`module="test"`。

- [ ] **Step 2: 執行，確認失敗** — Run: `cd l3 && pip install -e ../ctxstore-client -e ../ctxstore -e .[test] && pytest tests/test_pipeline.py tests/test_budget.py -v`，Expected: FAIL（`ModuleNotFoundError: agentknow`）
- [ ] **Step 3: 實作**上面 Interfaces 列出的部分。
- [ ] **Step 4: 執行，確認通過** — Expected: all passed
- [ ] **Step 5: Commit** — `git add l3 && git commit -m "L3: config, tool registry, pipeline, budget, embedder"`

---

### Task 2: MCP adapter（三個端點）

**Files:**
- Create: `src/agentknow/adapters/mcp.py`
- Test: `tests/test_mcp_adapter.py`

**Interfaces:**
- Consumes: Task 1 的 `ToolRegistry.for_endpoint`、`run_tool`、`ToolError`。
- Produces: `build_app(registry: ToolRegistry, make_ctx: CtxFactory) -> Starlette`。對每個端點建立一個 `FastMCP` 實例，對該端點的每個 ToolSpec 註冊一個 wrapper：wrapper 的 `__signature__` 與 `__annotations__` 照 `params` 模型的欄位設定（名稱、型別、預設值），讓 fastmcp 產生正確的 inputSchema；呼叫時轉給 `run_tool`，`ToolError` 依 D2 改拋。三個 FastMCP 都用 `.http_app(path=endpoint)` 產生 app，合併成一個 `Starlette(routes=[...三個 app 的 routes...], lifespan=合併三個 lifespan 的 AsyncExitStack)`（已實測 fastmcp 4.2.11 可行）。fixture `l3_server(registry)` 在背景執行緒以 uvicorn 啟動，回傳 `.url(endpoint)`。

- [ ] **Step 1: 寫失敗的測試**（用 `fastmcp.Client`）

```python
async def test_endpoints_show_profiles(l3_server_with_three_tools):   # a: agent、s: state、x: admin_only
    names = {}
    for ep in ("mcp", "state-mcp", "admin-mcp"):
        async with Client(l3_server_with_three_tools.url(ep)) as c:
            names[ep] = {t.name for t in await c.list_tools()}
    assert names == {"mcp": {"a"}, "state-mcp": {"s"}, "admin-mcp": {"a", "s", "x"}}

async def test_input_schema_has_defaults(l3_server_with_three_tools):
    async with Client(l3_server_with_three_tools.url("mcp")) as c:
        [t] = await c.list_tools()
    assert t.inputSchema["properties"]["limit"]["default"] == 10

async def test_tool_error_is_json(l3_server_with_three_tools):
    async with Client(l3_server_with_three_tools.url("mcp")) as c:
        r = await c.call_tool("a", {"limit": "bad"}, raise_on_error=False)
    assert r.is_error and json.loads(r.content[0].text)["code"] == "INVALID_ARGUMENT"
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: MCP adapter with three profile endpoints"`

---

### Task 3: State 與 memory 寫入工具（`/state-mcp` 的 14 個工具）

**Files:**
- Create: `src/agentknow/modules/state.py`、`modules/memory.py`、`src/agentknow/tools.py`
- Test: `tests/test_state_tools.py`、`tests/test_memory_tools.py`

**Interfaces:**
- Consumes: L4 方法 `create_session`、`get_session`、`list_sessions`、`update_session`、`create_run`、`get_run`、`list_runs`、`commit_run_state`、`read_run_events`、`get_checkpoint`、`list_checkpoints`、`delete_checkpoint_thread`、`save_message`、`save_fact`、`list_messages`（對應規格 §3.3）。
- Produces（全部 `profiles={"state"}`；簽名照規格 §3.2）：
  - `state_session_create(meta: dict) -> {session_id}`；`state_session_get(session_id) -> dict`（不存在時 `NOT_FOUND`）；`state_session_list() -> {sessions: list}`；`state_session_update(session_id, meta) -> {ok: true}`。
  - `state_run_create(run: dict) -> {run_id}`；`state_run_get(run_id) -> dict`（不存在時 `NOT_FOUND`）；`state_run_list(session_id: str | None = None, status: str | list[str] | None = None) -> {runs: list}`。
  - `state_commit(commit_id, run_id, run_fields: dict | None = None, events: list[dict] = [], checkpoint: CheckpointIn | None = None, writes: list[WriteIn] = []) -> {seqs: list[int]}`。`CheckpointIn = {thread_id, checkpoint_ns="", checkpoint_id, parent_checkpoint_id=None, type=None, checkpoint: str(base64), metadata: dict = {}}`；`WriteIn = {thread_id, checkpoint_ns="", checkpoint_id, task_id, task_path="", idx: int, channel, type=None, value: str(base64)}`。base64 解碼成 bytes 後交給 L4，L3 不檢查內容。
  - `state_events_read(run_id, after_seq: int, limit: int = 500) -> {events: list}`。
  - `state_checkpoint_get(thread_id, checkpoint_ns: str = "", checkpoint_id: str | None = None) -> dict | {checkpoint: None}`：bytes 欄位（`checkpoint`、每個 pending write 的 `value`）編成 base64 字串。
  - `state_checkpoint_list(thread_id, checkpoint_ns: str | None = None, before: str | None = None, limit: int | None = None) -> {checkpoints: list}`（同樣編成 base64）。
  - `state_thread_delete(thread_id) -> {deleted: int}`。
  - `memory_write(scope, content, kind: Literal["event", "fact", "message", "decision", "tool_result"] = "event", metadata: dict | None = None) -> {id} | {uri}`（D12）；`memory_list(scope, kind=None, metadata_filter: dict | None = None, after_id: int | None = None, limit: int = 100) -> {messages: list}`。
  - `tools.build_registry(config: ServerConfig) -> ToolRegistry`：本 task 先註冊 state 與 memory，後續 task 陸續加入各模組。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_commit_roundtrip_with_checkpoint(call):
    sid = (await call("state_session_create", meta={"title": "t"}))["session_id"]
    rid = (await call("state_run_create", run={"session_id": sid, "status": "running"}))["run_id"]
    blob = base64.b64encode(b"\x00\x01\r\n").decode()
    args = dict(commit_id="c1", run_id=rid, run_fields={"status": "paused", "pause_reason": "user_stop"},
                events=[{"type": "run.status", "ts": "2026-12-26T00:00:00Z", "data": {"status": "paused"}}],
                checkpoint={"thread_id": "t1", "checkpoint_id": "cp1", "checkpoint": blob},
                writes=[{"thread_id": "t1", "checkpoint_id": "cp1", "task_id": "n", "idx": 0, "channel": "c", "value": blob}])
    assert (await call("state_commit", **args))["seqs"] == [1]
    assert (await call("state_commit", **args))["seqs"] == [1]            # 冪等
    cp = await call("state_checkpoint_get", thread_id="t1")
    assert cp["checkpoint"] == blob and cp["pending_writes"][0]["value"] == blob
    assert (await call("state_run_get", run_id=rid))["status"] == "paused"
    assert [e["seq"] for e in (await call("state_events_read", run_id=rid, after_seq=0))["events"]] == [1]

async def test_state_not_found(call):
    for name, args in [("state_run_get", {"run_id": "x"}), ("state_session_get", {"session_id": "x"}), ("state_commit", {"commit_id": "c", "run_id": "x"})]:
        with pytest.raises(ToolError) as e: await call(name, **args)
        assert e.value.code == "NOT_FOUND"

async def test_bad_base64_is_invalid_argument(call):
    with pytest.raises(ToolError) as e:
        await call("state_commit", commit_id="c", run_id="r", checkpoint={"thread_id": "t", "checkpoint_id": "c", "checkpoint": "%%%"})
    assert e.value.code == "INVALID_ARGUMENT"

async def test_user_instruction_roundtrip(call):
    await call("memory_write", scope="session:s1", content="請用繁中回答", metadata={"source": "user", "run_id": "r1"})
    await call("memory_write", scope="session:s1", content="step 摘要", metadata={"source": "step"})
    got = await call("memory_list", scope="session:s1", metadata_filter={"source": "user"})
    assert [m["content"] for m in got["messages"]] == ["請用繁中回答"]

async def test_memory_write_fact_searchable(ctx, call):
    r = await call("memory_write", scope="project:billing", content="發票時間一律用 UTC", kind="fact")
    assert r["uri"].startswith("mem://project:billing/")
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: state-mcp tools mapped to L4 state methods"`

---

### Task 4: Core（URI、混合檢索）與通用工具

**Files:**
- Create: `core/uri.py`、`core/retrieval.py`、`modules/generic.py`
- Test: `tests/test_uri.py`、`tests/test_generic_tools.py`

**Interfaces:**
- Consumes: Task 1 的 `Ctx`、`budget`；L4 的 `search_fts`、`search_vector`、`get_item`、`list_children`、`read_content`、`read_file`、`get_file_info`、`job_stats`、`list_ast_errors`、`health`、`get_facts`、`list_messages`。
- Produces:
  - `Uri(scheme: Literal["code", "doc", "db", "mem"], path: str, fragment: str | None)`；`parse_uri(s: str) -> Uri`（scheme 不認得或 path 為空時 `ToolError("INVALID_ARGUMENT")`）；`module_of(uri: str) -> str`；`ROOTS = ["code://", "doc://", "db://", "mem://"]`。
  - `async hybrid_search(ctx, query: str, *, modules: list[str] | None, scope: str | None, mode: Literal["hybrid", "exact"], filters: dict | None, limit: int) -> list[SearchHit]`，其中 `SearchHit = {uri, module, title, l0, score, snippet}`（D6）。
  - 工具（`profiles={"agent"}`）：
    - `search(query, modules: list[str] | None = None, scope: str | None = None, mode="hybrid", filters: dict | None = None, limit: int = 10) -> {hits, truncated}`。
    - `read(uri, level: Literal["l1", "l2"] = "l1", cursor: str | None = None) -> {uri, level, title, content, next_cursor, truncated}`。l1 = item 的 `l1`（沒有時用 `l0`）。l2 依模組：code 讀原始檔，再用 item 的 span 切出行範圍；docs 用 `read_content`；db 由 Task 9 註冊的 `db_read_l2(ctx, item)` 提供；memory 就是 statement。cursor 為字元 offset 的字串。item 不存在 → `NOT_FOUND`。
    - `browse(uri: str | None = None) -> {children: [{uri, kind, title, l0}], next_cursor}`。沒給 uri 時列出 `ROOTS` 中模組已啟用的根。
    - `index_status(module: str | None = None) -> {jobs, ast_errors, unsupported, l4: {reachable, writer_queue_depth}, databases: {name: bool}}`。L4 連不上時 `l4.reachable=false`、其他欄位為 null，**不**拋錯。
    - `memory_context(session_id, user_id: str | None = None, project: str | None = None) -> {facts, instructions, truncated}`（D13）。

- [ ] **Step 1: 寫失敗的測試**（測試資料用輔助函式 `seed_doc(ctx, uri, text, title)`：直接以 `ctx.storage` 呼叫 `upsert_item`、`save_content`、`replace_chunks`，embedding 來自 `ctx.embedder`）

```python
def test_parse_uri():
    assert parse_uri("code://billing/src/a.py#Invoice.total") == Uri("code", "billing/src/a.py", "Invoice.total")
    assert module_of("doc://hr/x.md") == "docs"

async def test_read_bad_uris(call):                                   # Review Focus 1
    for bad in ["code://", "http://x", ""]:
        with pytest.raises(ToolError) as e: await call("read", uri=bad)
        assert e.value.code == "INVALID_ARGUMENT"
    with pytest.raises(ToolError) as e: await call("read", uri="code://r/nope.py")
    assert e.value.code == "NOT_FOUND"

async def test_search_hybrid_and_scope(ctx, call):
    await seed_doc(ctx, "doc://hr/leave.md#s1", "員工請假需提前三天申請", "請假")
    await seed_doc(ctx, "doc://fin/pay.md#s1", "薪資每月五日發放", "薪資")
    hits = (await call("search", query="請假規定"))["hits"]
    assert hits[0]["uri"] == "doc://hr/leave.md#s1" and hits[0]["module"] == "docs"
    assert all(h["uri"].startswith("doc://fin/") for h in (await call("search", query="請假", scope="doc://fin/"))["hits"])

async def test_read_l2_paged(ctx, call):
    await seed_doc(ctx, "doc://hr/big.md#s1", "字" * 20000, "大")
    r1 = await call("read", uri="doc://hr/big.md#s1", level="l2")
    r2 = await call("read", uri="doc://hr/big.md#s1", level="l2", cursor=r1["next_cursor"])
    assert r1["truncated"] and len(r1["content"]) + len(r2["content"]) <= 20000 and r2["content"]

async def test_browse_roots(call):
    assert [c["uri"] for c in (await call("browse"))["children"]] == ["code://", "doc://", "db://", "mem://"]

async def test_memory_context(call):
    await call("memory_write", scope="user:u1", content="偏好繁體中文", kind="fact")
    await call("memory_write", scope="session:s1", content="只改 billing", metadata={"source": "user"})
    r = await call("memory_context", session_id="s1", user_id="u1")
    assert [f["statement"] for f in r["facts"]] == ["偏好繁體中文"] and r["instructions"] == ["只改 billing"]

async def test_index_status_when_l4_down(l4, call):
    l4.stop()
    assert (await call("index_status"))["l4"]["reachable"] is False
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: URI, hybrid retrieval, search/read/browse/index_status/memory_context"`

---

### Task 5: 來源管理與文件模組

**Files:**
- Create: `modules/sources.py`、`modules/docs/parse.py`、`modules/docs/index.py`
- Test: `tests/test_sources.py`、`tests/test_docs.py`

**Interfaces:**
- Consumes: L4 的 `load_json`、`save_json`、`enqueue_job`、`save_file`、`register_external_file`、`read_file`、`get_file_info`、`detect_changes`、`delete_items`、`delete_file`、`list_files`、`update_file_status`、`batch()`。
- Produces:
  - `async list_sources(ctx) -> {repos: list[dict], docs: list[dict], databases: list[dict]}`：設定來源加上 JSON 來源，每筆標註 `origin: "config" | "tool"`。`check_allowed(ctx, path: Path)`：不在 `allowed_roots` 底下時 `PATH_NOT_ALLOWED`，路徑不存在時 `NOT_FOUND`。
  - 管理工具（`profiles={"admin_only"}`）：`code_add_repo(name, path, languages: list[str] | None = None, branch: str | None = None, editable: bool = False) -> {uri, job_id}`（名稱重複時 `CONFLICT`；寫入 JSON 並排入 `index_repo`）；`docs_add(collection, path: str | None = None, file_name: str | None = None, content_base64: str | None = None) -> {uri, job_id}`（必須剛好給 path，或者 file_name 加 content_base64，否則 `INVALID_ARGUMENT`）；`index_refresh(uri_prefix) -> {jobs: list[int]}`（依前綴找出來源，排入 `index_repo`、`index_docs` 或 `introspect_db`；找不到時 `NOT_FOUND`）；`source_remove(uri_prefix) -> {removed: int}`（D14）。
  - `parse_document(file_name: str, data: bytes) -> list[Section]`，`Section = {title, body, span}`（D9；不支援的副檔名時 `ValueError`）。
  - Worker handlers（Task 10 會分派）：`async handle_index_docs(ctx, payload: {collection}) -> None`（掃描資料夾，`detect_changes`，新增或修改的檔案排入 `index_doc`，刪除的檔案就 `delete_items` 加 `delete_file`）；`async handle_index_doc(ctx, payload: {file_id}) -> None`（讀檔、解析、embedding，然後**一次 batch**：文件 item、各 section item、`save_content`、`replace_chunks`、`update_file_status("indexed", hash)`）。
  - `HANDLERS: dict[str, Handler]` 登錄表放在 `agentknow/worker.py`，本 task 加入 `index_docs`、`index_doc`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_parse_markdown_sections():
    secs = parse_document("a.md", "# 請假\n內容一\n## 病假\n內容二\n".encode())
    assert [s["title"] for s in secs] == ["請假", "病假"]

async def test_docs_add_path_not_allowed(call, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    with pytest.raises(ToolError) as e: await call("docs_add", collection="hr", path=str(outside))
    assert e.value.code == "PATH_NOT_ALLOWED"

async def test_docs_add_requires_exactly_one_source(call):
    with pytest.raises(ToolError) as e: await call("docs_add", collection="hr")
    assert e.value.code == "INVALID_ARGUMENT"

async def test_index_docs_then_search(ctx, call, tmp_path, run_jobs):
    d = tmp_path / "hr"; d.mkdir(); (d / "leave.md").write_text("# 請假\n員工請假需提前三天申請\n", encoding="utf-8")
    await call("docs_add", collection="hr", path=str(d))
    await run_jobs(ctx)                                        # 把佇列裡的工作直接用 HANDLERS 執行到空
    hits = (await call("search", query="請假", modules=["docs"]))["hits"]
    assert hits[0]["uri"] == "doc://hr/leave.md#s1"
    (d / "leave.md").unlink(); await call("index_refresh", uri_prefix="doc://hr"); await run_jobs(ctx)
    assert (await call("search", query="請假", modules=["docs"]))["hits"] == []

async def test_source_remove_only_tool_sources(call, cfg_with_config_docs):
    with pytest.raises(ToolError) as e: await call("source_remove", uri_prefix="doc://configured")
    assert e.value.code == "INVALID_ARGUMENT" and "server.yaml" in e.value.hint
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: source management and docs module"`

---

### Task 6: 程式碼解析與索引

**Files:**
- Create: `modules/code/parse.py`、`modules/code/index.py`
- Test: `tests/test_code_parse.py`、`tests/test_code_index.py`

**Interfaces:**
- Consumes: Task 5 的 `list_sources`、`HANDLERS`；L4 的 `register_external_file`、`detect_changes`、`batch()`（內含 `upsert_item`、`replace_chunks`、`replace_edges_from`、`save_ast`、`update_file_status`）。
- Produces:
  - `parse_python(source: bytes) -> ParsedFile`，`ParsedFile = {tree, has_errors: bool, symbols: list[Symbol], imports: dict[str, str], ast: dict, node_count: int}`；`Symbol = {qualname, kind: "function" | "class" | "method", start_line, end_line, start_byte, end_byte, signature, doc, calls: list[str]}`；`ast` 依 D16。
  - `async handle_index_repo(ctx, payload: {repo}) -> None`：列出 repo 下所有檔案（略過 `.git`、`__pycache__`、`node_modules`、`.venv`），登記每個檔案，用 `detect_changes` 找出要處理的檔案，排入 `index_file`（priority 10），刪除的檔案就 `delete_items` 加 `delete_file`；寫入 repo item 與目錄 items。
  - `async handle_index_file(ctx, payload: {file_id}) -> None`：不支援的語言時只把狀態設為 `unsupported`。支援的話解析，並以**一次 batch** 寫入：檔案 item（l0 = 第一行 docstring 或檔名，l1 = 符號簽名清單）、每個符號的 item（l0 = signature，l1 = signature 加 doc 第一行，`metadata: {language, kind}`）、chunks（符號原始碼，每 80 行切一塊）、edges（`contains`：檔案→符號、類別→方法；`imports`：檔案→可對應到 repo 內檔案的 `code://` URI；`calls`：符號→同檔或 import 進來的符號）、`save_ast`、`update_file_status("indexed", hash)`。
  - 註冊 `HANDLERS["index_repo"]`、`HANDLERS["index_file"]`。

- [ ] **Step 1: 寫失敗的測試**

```python
SRC = b'''from util import fmt\n\nclass Invoice:\n    """Bill."""\n    def total(self):\n        return fmt(self.sum())\n    def sum(self):\n        return 1\n'''

def test_parse_python_symbols_and_calls():
    p = parse_python(SRC)
    assert [s["qualname"] for s in p["symbols"]] == ["Invoice", "Invoice.total", "Invoice.sum"]
    total = p["symbols"][1]
    assert total["signature"] == "def total(self):" and set(total["calls"]) >= {"fmt", "self.sum"}
    assert p["imports"] == {"fmt": "util"} and not p["has_errors"]

def test_parse_error_flag():
    assert parse_python(b"def f(:\n  pass")["has_errors"]

async def test_index_repo_builds_items_edges_ast(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"src/invoice.py": SRC, "src/util.py": b"def fmt(x):\n    return str(x)\n", "README.md": b"x"})
    await call("code_add_repo", name="billing", path=str(repo))
    await run_jobs(ctx)
    assert (await ctx.storage.get_item("code://billing/src/invoice.py#Invoice.total"))["l0"] == "def total(self):"
    out = {e["dst_uri"] for e in await ctx.storage.get_neighbors("code://billing/src/invoice.py#Invoice.total", rel="calls")}
    assert {"code://billing/src/util.py#fmt", "code://billing/src/invoice.py#Invoice.sum"} <= out
    fid = (await ctx.storage.get_item("code://billing/src/invoice.py"))["file_id"]
    assert (await ctx.storage.get_ast(fid))["ast_data"]["t"] == "module"
    assert (await call("index_status", module="code"))["unsupported"] >= 1      # README.md

async def test_reindex_after_change_replaces_symbols(ctx, repo_factory, run_jobs, call):
    repo = repo_factory({"a.py": b"def old():\n    pass\n"}); await call("code_add_repo", name="r", path=str(repo)); await run_jobs(ctx)
    (repo / "a.py").write_bytes(b"def new():\n    pass\n"); await call("index_refresh", uri_prefix="code://r"); await run_jobs(ctx)
    assert await ctx.storage.get_item("code://r/a.py#old") is None and await ctx.storage.get_item("code://r/a.py#new")
```

`repo_factory(files: dict[str, bytes]) -> Path`：在 `tmp_path` 之下建立 repo 資料夾，也就是在 `allowed_roots` 之下。

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: python parsing and code indexing"`

---

### Task 7: `code_symbol`、`code_overview`

**Files:**
- Create: `modules/code/tools.py`
- Test: `tests/test_code_tools.py`

**Interfaces:**
- Consumes: Task 6 產生的 items 與 edges；L4 的 `get_item`、`get_neighbors`、`list_children`。
- Produces（`profiles={"agent"}`）：
  - `code_symbol(uri, relations: list[Literal["callers", "callees", "references", "imports", "inherits"]] = ["callers", "callees"], depth: int = 1) -> {symbol: {uri, signature, doc, span, source}, relations: {name: [{uri, l0}]}}`。對應方式：callers = `calls` 入邊；callees = `calls` 出邊；references = `references` 入邊；imports = `imports` 出邊；inherits = `inherits` 出邊。`depth` 只能是 1–3，否則 `INVALID_ARGUMENT`；uri 不是符號時也是 `INVALID_ARGUMENT`。整體套用預算。
  - `code_overview(uri) -> {uri, tree: [{uri, kind, l0, children: [...]}], truncated}`：repo 或目錄展開兩層，檔案則列出所有符號的簽名；套用預算。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_code_symbol_callers_callees(indexed_billing, call):
    r = await call("code_symbol", uri="code://billing/src/invoice.py#Invoice.sum")
    assert [c["uri"] for c in r["relations"]["callers"]] == ["code://billing/src/invoice.py#Invoice.total"]
    assert "return 1" in r["symbol"]["source"]

async def test_code_symbol_bad_depth(indexed_billing, call):
    with pytest.raises(ToolError) as e: await call("code_symbol", uri="code://billing/src/invoice.py#Invoice.sum", depth=4)
    assert e.value.code == "INVALID_ARGUMENT"

async def test_code_overview_repo(indexed_billing, call):
    tree = (await call("code_overview", uri="code://billing"))["tree"]
    assert [n["uri"] for n in tree] == ["code://billing/src"]
    assert {c["uri"] for c in tree[0]["children"]} == {"code://billing/src/invoice.py", "code://billing/src/util.py"}
```

`indexed_billing` fixture：重用 Task 6 的 `SRC`，以 `code_add_repo(editable=True)` 加上 `run_jobs` 建好索引。

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: code_symbol and code_overview"`

---

### Task 8: `code_edit`

**Files:**
- Create: `modules/code/edit.py`
- Test: `tests/test_code_edit.py`

**Interfaces:**
- Consumes: Task 6 的 `parse_python`；L4 的 `get_item`、`get_file_info`、`get_neighbors`、`get_code_edit`、`mark_code_edit_undone`、`batch()`（`record_code_edit`、`save_ast`、`enqueue_job`）。
- Produces（`profiles={"agent"}`）：`code_edit(uri, op: Literal["replace", "replace_body", "insert_before", "insert_after", "delete", "rename", "undo"], new_code: str | None = None, new_name: str | None = None, expected_hash: str | None = None, dry_run: bool = False, edit_id: str | None = None) -> EditResult`（D17、D18）。參數規則：`replace`、`replace_body`、`insert_*` 需要 `new_code`；`rename` 需要 `new_name`（必須是合法的 Python identifier）；`undo` 需要 `edit_id`；缺少就 `INVALID_ARGUMENT`。不是 undo 時 `edit_id` 由 L3 產生 uuid4。
  - 一律重新讀取並解析目前的檔案，依 `qualname` 找符號，不使用 L4 存的 span 或 AST；找不到時 `NOT_FOUND`。
  - 寫檔順序：所有檔案都先算好新內容並通過語法檢查，才開始逐一原子寫入；接著送 batch；batch 失敗時把已寫入的檔案逐一寫回 `before_content`，再拋 `SOURCE_UNAVAILABLE`。
  - `undo`：讀取 `get_code_edit`；每個檔案目前的 hash 必須等於 `after_hash`；寫回 `before_content`；`mark_code_edit_undone`；排入重新索引。結果的 `op` 為 `"undo"`。

- [ ] **Step 1: 寫失敗的測試**

```python
U = "code://billing/src/invoice.py#Invoice.sum"

async def test_dry_run_does_not_touch_file(indexed_billing, call):
    before = indexed_billing.read("src/invoice.py")
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2", dry_run=True)
    assert "+        return 2" in r["diff"] and r["edit_id"] is None and indexed_billing.read("src/invoice.py") == before

async def test_replace_body_writes_records_and_queues(indexed_billing, ctx, call):
    r = await call("code_edit", uri=U, op="replace_body", new_code="return 2")
    assert "return 2" in indexed_billing.read("src/invoice.py").decode()
    rec = await ctx.storage.get_code_edit(r["edit_id"])
    assert rec["files"][0]["before_content"] == SRC and r["reindex"] == "queued"
    assert (await ctx.storage.job_stats("code"))["queued"] >= 1

async def test_syntax_error_leaves_file(indexed_billing, call):
    before = indexed_billing.read("src/invoice.py")
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="replace_body", new_code="return (")
    assert e.value.code == "SYNTAX_ERROR" and indexed_billing.read("src/invoice.py") == before

async def test_expected_hash_conflict(indexed_billing, call):
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="delete", expected_hash="0" * 64)
    assert e.value.code == "CONFLICT"

async def test_not_editable(indexed_readonly_repo, call):
    with pytest.raises(ToolError) as e: await call("code_edit", uri=indexed_readonly_repo.symbol, op="delete")
    assert e.value.code == "READONLY_VIOLATION"

async def test_rename_across_files(indexed_billing, call):
    await call("code_edit", uri="code://billing/src/util.py#fmt", op="rename", new_name="format_money")
    assert "def format_money" in indexed_billing.read("src/util.py").decode()
    assert "from util import format_money" in indexed_billing.read("src/invoice.py").decode()

async def test_undo_restores_and_conflicts_if_changed(indexed_billing, call):
    r = await call("code_edit", uri=U, op="delete")
    await call("code_edit", uri=U, op="undo", edit_id=r["edit_id"])
    assert indexed_billing.read("src/invoice.py") == SRC
    r2 = await call("code_edit", uri=U, op="delete"); indexed_billing.write("src/invoice.py", b"x = 1\n")
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="undo", edit_id=r2["edit_id"])
    assert e.value.code == "CONFLICT"

async def test_batch_failure_restores_file(indexed_billing, call, monkeypatch):
    monkeypatch.setattr(AsyncBatchBuilder, "__aexit__", _raise_storage_busy)          # 模擬 L4 batch 失敗
    with pytest.raises(ToolError) as e: await call("code_edit", uri=U, op="delete")
    assert e.value.code == "SOURCE_UNAVAILABLE" and indexed_billing.read("src/invoice.py") == SRC

async def test_edit_uses_current_file_not_stale_index(indexed_billing, call):      # Review Focus 2
    indexed_billing.write("src/invoice.py", b"# new header\n\n" + SRC)            # 行號改變，沒有重新索引
    await call("code_edit", uri=U, op="replace_body", new_code="return 3")
    text = indexed_billing.read("src/invoice.py").decode()
    assert text.startswith("# new header") and "return 3" in text and "return fmt(self.sum())" in text

async def test_edit_preserves_crlf(indexed_billing, call):                         # Review Focus 3
    indexed_billing.write("src/invoice.py", SRC.replace(b"\n", b"\r\n"))
    await call("code_edit", uri=U, op="insert_after", new_code="def extra(self):\n    return 0")
    data = indexed_billing.read("src/invoice.py")
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n")
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: AST-based code_edit with dry run, undo, restore on failure"`

---

### Task 9: 資料庫模組

**Files:**
- Create: `modules/db/adapters.py`、`modules/db/index.py`、`modules/db/tools.py`
- Test: `tests/test_db.py`（PostgreSQL 的測試只在設了 `L3_TEST_PG_DSN` 時執行）

**Interfaces:**
- Consumes: L4 的 `batch()`、`upsert_item`、`replace_chunks`、`delete_items`。
- Produces:
  - `DBAdapter` protocol：`name: str`、`dialect: str`、`async ping() -> bool`、`async introspect() -> list[TableInfo]`（`TableInfo = {schema, name, columns: [{name, type, nullable}]}`）、`async query(q: str, max_rows: int, timeout: float) -> {columns: list[str], rows: list[list], truncated: bool}`。實作 `SqliteAdapter(name, path)`（schema 固定為 `main`）與 `PostgresAdapter(name, dsn, schemas)`（D11）。`make_adapters(cfg) -> dict[str, DBAdapter]`，dsn 從環境變數 `dsn_env` 讀取，由 server 啟動時放進 `Ctx.db`。
  - `check_readonly_sql(q: str) -> None`（D11 第 3 層，違反時 `ToolError("READONLY_VIOLATION")`）。
  - `async handle_introspect_db(ctx, payload: {source}) -> None`：一次 batch 寫入 `db://{source}` 的根 item 與每張表的 item（l0 = `"{schema}.{table}（{n} 欄）"`，l1 = 欄位清單，`metadata: {dialect}`），每張表一個 chunk（表名加欄位名）；寫入前先刪除 `db://{source}/` 下的舊 items。註冊 `HANDLERS["introspect_db"]`。
  - `db_read_l2(ctx, item) -> str`：欄位清單，加上範例查詢 `SELECT <前 5 欄> FROM {schema}.{table} LIMIT 10`。
  - 工具 `db_query(source, query, max_rows: int = 100) -> {columns, rows, truncated}`（`profiles={"agent"}`）：source 不存在時 `NOT_FOUND`；`max_rows` 不在 1..1000 之間時 `INVALID_ARGUMENT`；連線失敗時 `SOURCE_UNAVAILABLE`；超過 `tool_timeout_seconds` 時 `TIMEOUT`。
  - `index_status` 的 `databases` 欄位改用 `ping()` 的結果。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_db_query_select(sqlite_source, call):
    r = await call("db_query", source="erp", query="select id, name from orders order by id", max_rows=1)
    assert r["columns"] == ["id", "name"] and r["rows"] == [[1, "甲"]] and r["truncated"]

async def test_db_query_blocks_sneaky_writes(sqlite_source, call):                # Review Focus 4
    for q in ["with x as (delete from orders returning *) select * from x",
              "select 1; drop table orders", "/* hi */ update orders set name='x'", "insert into orders values (9,'z')"]:
        with pytest.raises(ToolError) as e: await call("db_query", source="erp", query=q)
        assert e.value.code == "READONLY_VIOLATION"
    assert (await call("db_query", source="erp", query="select count(*) from orders"))["rows"] == [[2]]

async def test_introspect_and_read(sqlite_source, ctx, call, run_jobs):
    await call("index_refresh", uri_prefix="db://erp"); await run_jobs(ctx)
    r = await call("read", uri="db://erp/main/orders", level="l2")
    assert "name" in r["content"] and "SELECT" in r["content"]
    assert (await call("search", query="orders", modules=["db"]))["hits"][0]["uri"] == "db://erp/main/orders"

async def test_unknown_source(call):
    with pytest.raises(ToolError) as e: await call("db_query", source="nope", query="select 1")
    assert e.value.code == "NOT_FOUND"
```

`sqlite_source` fixture：在 `tmp_path` 建立 sqlite 檔，表 `orders(id, name)` 內有兩列 `(1,'甲')`、`(2,'乙')`；把 `databases: [{name: erp, type: sqlite, dsn_env: L3_TEST_ERP}]` 加進 cfg，並設定環境變數。

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: read-only db module (sqlite, postgres)"`

---

### Task 10: 索引 worker 程序

**Files:**
- Create: `src/agentknow/worker.py`（`HANDLERS` 在 Task 5 已建立，這裡加上迴圈與進入點）
- Test: `tests/test_worker.py`

**Interfaces:**
- Consumes: `HANDLERS`；L4 的 `claim_job`、`complete_job`、`fail_job`、`health`。
- Produces:
  - `async run_worker(make_ctx, *, worker_id: str, stop: asyncio.Event, idle_sleep=0.5, retry_sleep=5.0) -> None`：迴圈執行 `claim_job(worker_id, kinds=list(HANDLERS))`。有工作就執行 handler，成功時 `complete_job(job_id, worker_id=worker_id)`，例外時 `fail_job(job_id, f"{type(e).__name__}: {e}", worker_id=worker_id)`（帶 worker_id，工作被判定逾時、改由別的 worker 領走後，舊 worker 的回報會被 L4 忽略）。沒有工作時睡 `idle_sleep`。遇到 `StorageUnavailableError` 時睡 `retry_sleep` 再試，不結束。
  - `main(argv) -> int`：`python -m agentknow.worker --config server.yaml`；啟動時 `health()` 拋 `StorageVersionError` 就回傳 2（D19）；`worker_id = f"{hostname}-{pid}"`。
  - 測試用的 `run_jobs(ctx)`（conftest）改為呼叫 `run_worker`，直到佇列空了才停止。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_failed_job_is_retried_then_failed(ctx, monkeypatch):
    calls = []
    monkeypatch.setitem(HANDLERS, "index_doc", lambda c, p: calls.append(p) or (_ for _ in ()).throw(RuntimeError("x")))
    await ctx.storage.enqueue_job("docs", "index_doc", {"file_id": "f"})
    await run_until_idle(ctx, skip_backoff=True)            # 測試輔助：把 run_after 往前調，略過退避等待
    assert len(calls) == 3 and (await ctx.storage.job_stats("docs"))["failed"] == 1

async def test_worker_survives_l4_restart(l4, ctx, repo_factory):
    stop = asyncio.Event(); task = asyncio.create_task(run_worker(lambda: ctx, worker_id="w", stop=stop, retry_sleep=0.1))
    l4.stop(); await asyncio.sleep(0.3); l4.start()
    await ctx.storage.enqueue_job("docs", "index_docs", {"collection": "none"})
    await wait_for(lambda: ctx.storage.job_stats("docs"), lambda s: s["queued"] == 0, timeout=5)
    stop.set(); await task
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L3: index worker loop with L4 reconnect"`

---

### Task 11: Server 進入點、CLI、工具清單、端到端

**Files:**
- Create: `src/agentknow/server.py`、`src/agentknow/cli.py`
- Modify: `src/agentknow/tools.py`（確認所有模組都已註冊）
- Test: `tests/test_server.py`、`tests/test_cli.py`

**Interfaces:**
- Consumes: Task 2 的 `build_app`、Task 3 的 `build_registry`、Task 9 的 `make_adapters`。
- Produces:
  - `main(argv) -> int`：`python -m agentknow.server --config server.yaml`。host 不是 loopback 時回傳 2；先以 `AsyncStorageClient(storage_url, embedding_dim=cfg.embedding.dim)` 呼叫一次 `health()`，`StorageVersionError` 時回傳 2，連不上時照常啟動（D19）；接著 `uvicorn.run(build_app(...), host, port)`。
  - CLI：`python -m agentknow.cli [--url http://127.0.0.1:8600/admin-mcp] list` 列出工具名稱；`python -m agentknow.cli [--url ...] call <tool> [--json '{...}'] [k=v ...]` 把 structured content 以 `json.dumps(ensure_ascii=False, indent=2)` 印出，工具錯誤時印出錯誤 JSON 並回傳 1。`k=v` 的值會先嘗試 `json.loads`，失敗時當成字串。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_tool_counts(l3_full_server):
    counts = {}
    for ep in ("mcp", "state-mcp", "admin-mcp"):
        async with Client(l3_full_server.url(ep)) as c: counts[ep] = len(await c.list_tools())
    assert counts == {"mcp": 9, "state-mcp": 14, "admin-mcp": 27}

async def test_agent_cannot_see_state_tools(l3_full_server):
    async with Client(l3_full_server.url("mcp")) as c:
        names = {t.name for t in await c.list_tools()}
    assert not any(n.startswith("state_") or n.startswith("memory_w") or n == "memory_list" for n in names)

async def test_l4_restart_recovers(l4, l3_full_server):                          # Review Focus 5
    async with Client(l3_full_server.url("state-mcp")) as c:
        l4.stop()
        r = await c.call_tool("state_session_list", {}, raise_on_error=False)
        assert r.is_error and json.loads(r.content[0].text)["code"] == "SOURCE_UNAVAILABLE"
        l4.start()
        assert not (await c.call_tool("state_session_list", {}, raise_on_error=False)).is_error

def test_server_refuses_version_mismatch(l4, tmp_path):
    assert server_main(["--config", str(write_cfg(tmp_path, storage_url=l4.url, dim=999))]) == 2

def test_cli_list_and_call(l3_full_server, capsys):
    assert cli_main(["--url", l3_full_server.url("admin-mcp"), "list"]) == 0
    assert "code_add_repo" in capsys.readouterr().out
    assert cli_main(["--url", l3_full_server.url("admin-mcp"), "call", "read", "uri=http://x"]) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "INVALID_ARGUMENT"
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行全部** `cd l3 && pytest -v`，Expected: all passed（PostgreSQL 測試顯示為 skipped） → **Step 5: Commit** `git commit -m "L3: server entrypoint, CLI, endpoint tool counts"`

---

## 完成條件

- `cd l3 && pytest -v` 全部通過。
- 手動冒煙測試：依序啟動 `python -m ctxstore`、`python -m agentknow.worker`、`python -m agentknow.server`，接著 `python -m agentknow.cli call code_add_repo name=demo path=<repo>`，等 worker 做完之後執行 `python -m agentknow.cli call search query=<函式名稱>`，第一筆命中應該就是該函式。
- 不在本計畫：MySQL、Mongo、ES、Neo4j adapter；Python 以外的語言；LLM 摘要；記憶自動整併；REST adapter。這些各自另開計畫。

## L4 實作後的修正（2026-12-27，L4 最終審查發現）

- **index_file 的 batch 不可超過 500 個 op**（L4 `batch_max_ops`）。符號很多的檔案要分批：每批最多 400 個 op；`update_file_status` 放在最後一批，前面的批次失敗時不更新狀態，下次重新索引。
- **handle_index_repo 先呼叫 `detect_changes` 再註冊檔案**：註冊會存下目前的 mtime／size／hash，之後新檔就不會出現在 `added`。順序改為：`detect_changes(current_paths)` → 對 `added`／`modified` 註冊並排 `index_file` → 對 `deleted` 刪除。另外 `list_files(status="pending")` 的檔案也要排 `index_file`，補上前次中斷的情形。
- **長時間工作會被當成失聯**：L4 超過 `requeue_stale_seconds`（600 秒）未完成的工作會被排回佇列，第三次後標成失敗。L3 的 handler 必須在 600 秒內結束；`index_repo` 只負責列檔與排 `index_file`，不在同一個 job 裡逐檔索引。
- worker 呼叫 `complete_job`／`fail_job` 時帶 `worker_id`（已改在 Task 10）。
