# L4 Storage Gateway 實作計畫

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 做出 L4：一個獨立程序 L4 Storage Gateway（HTTP `/v1`，127.0.0.1:8650），內含 StorageManager（SQLite + FTS5 + sqlite-vec、檔案、JSON），以及給 L3 用的 `ctxstore-client`（`StorageClient`、`AsyncStorageClient`），外加測試用的 `LocalStorageClient`。

**Architecture:** `StorageManager` 實作規格 3.3 表中的所有方法，每個方法以 decorator 標上類別（讀／寫／冪等）。`MethodRegistry` 從這些標記產生方法清單，HTTP adapter、`LocalStorageClient` 共用它。寫入全部排進單一寫入執行緒，讀取走連線池。用戶端套件只依賴 httpx 和 pydantic，自己帶一份方法類別表，由測試確保它與 registry 一致。

**Tech Stack:** Python 3.11+、SQLite 3.35+（WAL、FTS5）、sqlite-vec 0.1.9、jieba 0.42.1、FastAPI + uvicorn、httpx、pydantic 2、PyYAML、filelock、pytest + pytest-asyncio。

**Spec:** `2026-12-21-system-spec.md`（v3.1 精簡版）的 §1（L4 列）、§2 循序圖中 L4 的參與者、§3.3 全節。精簡版沒寫的細節以本計畫的「補充決定」為準。

## Global Constraints

- 只聽 `127.0.0.1:8650`，路徑前綴 `/v1`；L4 不主動連任何層。
- 回應格式固定：`{"ok": true, "result": ..., "request_id": "..."}` / `{"ok": false, "error": {"code": ..., "message": ...}, "request_id": "..."}`。
- header `X-Request-Id`：有帶就沿用，沒帶由 L4 產生（uuid4 hex）。
- bytes ↔ `{"$b64": "..."}`；向量 ↔ `{"$f32": "<base64 little-endian float32>"}` 或數字陣列；時間 ISO 8601 UTC。
- `batch` 最多 500 個 op，只能放寫入方法，任一失敗全部回滾。
- 錯誤碼與 HTTP 狀態：`NOT_FOUND` 404、`INVALID_ARGUMENT` 400、`READONLY_VIOLATION` 403、`CONFLICT` 409、`STORAGE_BUSY` 503、`TIMEOUT` 504、`INTERNAL` 500（訊息不含堆疊）。
- `execute_query` 只允許單一 SELECT。
- `backup` 只能經 `POST /v1/admin/backup` 呼叫，不能經 `/v1/call/backup`。
- 方法名稱、類別完全依規格 §3.3 方法表；不得新增對外方法。
- 文字一律 UTF-8，JSON 輸出 `ensure_ascii=False`。
- 路徑一律 `pathlib.Path`；要能在 Windows 與 macOS 執行。

## 補充決定（精簡版未規定，本計畫補上）

| # | 決定 |
|---|---|
| D1 | 目錄：`storage/db/agent_system.db`、`storage/files/{doc,code}/`、`storage/json/{name}.json`、`storage/backups/`、`storage/.gateway.lock`。 |
| D2 | 時間一律存成 `YYYY-MM-DDTHH:MM:SS.sssZ`（SQL：`strftime('%Y-%m-%dT%H:%M:%fZ','now')`；Python：`ctxstore.timeutil.now_iso()`），字串排序等於時間排序。 |
| D3 | 斷詞：`tokenize(text)` = jieba `cut_for_search` 的結果，加上 ASCII 識別字的 camelCase／snake_case 拆分與小寫全名（`getUserName` → `get user name getusername`），全部小寫、以空白連接。索引與查詢用同一個函式。查詢時把每個詞加雙引號（內部的 `"` 改成 `""`）並以 ` OR ` 連接，由 BM25 排序。實測 jieba 會把「請假」切成「請」「假」，所以兩邊必須同一套斷詞。 |
| D4 | 向量維度來自 `storage.yaml` 的 `embedding_dim`（預設 1024）。啟動時從 `sqlite_master` 中 `chunks_vec` 的 `float[N]` 讀出 N 比對，不同就拒絕啟動。 |
| D5 | 分數一律越大越好：`search_fts` 的 `score = -bm25()`；`search_vector` 的 `score = -distance`。 |
| D6 | 回傳形狀：`Hit = {chunk_id, item_uri, score, text, span}`；`Page = {items: list[dict], next_cursor: str \| None}`；`ChangeSet = {added: list[str], modified: list[{file_id, path}], deleted: list[{file_id, path}]}`；`Edge = {src_uri, dst_uri, rel, metadata}`。 |
| D7 | 設定預設值：`writer.queue_max=1000`、`readers.pool_size=4`、`call_timeout_seconds=10`、`batch_max_ops=500`、`max_body_mb=32`、`jobs.requeue_stale_seconds=600`、`jobs.requeue_interval_seconds=60`。 |
| D8 | `api_version = "1.0"`；`schema_version` 從 1 開始。用戶端在 `api_version` 主版本不同或 `embedding_dim` 不符時拋 `StorageVersionError`。 |
| D9 | 用戶端只在連線失敗、`STORAGE_BUSY`、`TIMEOUT` 時重試，而且只限「讀」與「冪等」方法：預設 `retries=2`，退避 0.2 s、0.4 s。 |
| D10 | 獨佔鎖用 `filelock.FileLock(root/".gateway.lock")`，以 `acquire(timeout=0)` 取得；Gateway 與 `LocalStorageClient` 都要取得。 |
| D11 | URI 前綴比對一律用 `substr(uri, 1, length(?)) = ?`，不用 LIKE，避免 `%`、`_` 被當成萬用字元。 |
| D12 | `memory_write` 對應：`kind="fact"` → `save_fact`，其他 → `save_message`（這是 L3 的事，L4 只提供兩個方法）。`purge_messages` 永不刪除 `metadata.source == "user"` 的訊息。 |
| D13 | 遷移檔 `migrations/NNNN_name.sql`，裡面的 `{embedding_dim}` 在執行前替換；`schema_version(version INTEGER)` 記錄已執行到第幾號。 |

### 資料表（D14，`migrations/0001_init.sql`）

| 表 | 欄位（PK 粗體） |
|---|---|
| `conversations` | **session_id**、title、meta(JSON)、created_at、updated_at |
| `messages` | **id**(autoinc)、session_id、role、content、scope、kind、consolidated(0/1)、metadata(JSON)、created_at；索引 (scope, id)、(consolidated, session_id) |
| `file_registry` | **file_id**、category、file_name、file_path、source_type(`copied`/`external`)、collection、content_hash、size_bytes、mtime、index_status(預設 `pending`)、created_at、updated_at；UNIQUE(collection, file_path) |
| `items` | **uri**、module、kind、parent_uri、title、l0、l1、file_id、span(JSON)、content_hash、metadata(JSON)、updated_at；索引 parent_uri、(module, kind) |
| `contents` | **uri**、body |
| `chunks` | **id**、item_uri、module、ord、text、tokens、span(JSON) |
| `chunks_fts` | `fts5(tokens, content='chunks', content_rowid='id', tokenize='unicode61')` |
| `chunks_vec` | `vec0(embedding float[{embedding_dim}], module text)`，rowid = chunks.id |
| `edges` | **(src_uri, rel, dst_uri)**、metadata；索引 (dst_uri, rel) |
| `memory_facts` | **uri**、scope、statement、entities(JSON)、valid_from、invalid_at、source_message_ids(JSON)、confidence、created_at |
| `jobs` | **id**、module、kind、payload(JSON)、priority(預設 100)、status、attempts、dedupe_key、claimed_by、run_after、error、created_at、updated_at；部分唯一索引 dedupe_key WHERE status IN ('queued','running') |
| `checkpoints` | **(thread_id, checkpoint_ns, checkpoint_id)**、parent_checkpoint_id、type、checkpoint(BLOB)、metadata(JSON)、created_at |
| `checkpoint_writes` | **(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)**、task_path、channel、type、value(BLOB) |
| `code_edits` | **(edit_id, path)**、repo、uri、op、before_hash、after_hash、before_content(BLOB)、diff、status(`applied`/`undone`)、created_at、undone_at |
| `file_asts` | **file_id**(FK file_registry ON DELETE CASCADE)、language、content_hash、ast_format、ast_blob(zlib)、has_errors、node_count、updated_at |
| `runs` | **run_id**、session_id、parent_run_id、status、pause_reason、loop、pending_approvals、data(JSON)、created_at、updated_at |
| `run_events` | **(run_id, seq)**、type、ts、data(JSON) |
| `state_commits` | **commit_id**、run_id、seqs(JSON)、created_at |
| `schema_version` | version |

## Review Focus

1. **一般句子當查詢**：`search_fts("請問年假要怎麼申請")` 必須有結果；若改成把所有詞 AND 起來會查不到。由 Task 3 的 `test_fts_natural_sentence_query` 鎖住。
2. **查詢含 FTS5 語法字元**：`"`、`*`、`-`、`AND`、`(`、`NEAR` 不得造成 SQL 錯誤，空字串回傳 `[]`。由 Task 3 的 `test_fts_query_with_syntax_chars` 鎖住。
3. **向量維度錯誤**：`replace_chunks` 的 embedding 長度 ≠ `embedding_dim` 時要回 `INVALID_ARGUMENT`，不能寫一半。由 Task 3 的 `test_replace_chunks_wrong_dim_rolls_back` 鎖住。
4. **URI 前綴含 `%` 或 `_`**：`delete_items("code://a_b/")` 不能刪到 `code://axb/`。由 Task 3 的 `test_delete_items_prefix_is_literal` 鎖住。
5. **寫入逾時後重試**：寫入逾時時可能已經提交；用戶端重試 `commit_run_state` 不得產生重複事件，對 `create_run` 則不重試。由 Task 12 的 `test_retry_only_idempotent` 鎖住。

---

## 檔案結構

```
ctxstore/                         # L4 主套件（Gateway + StorageManager）
├─ pyproject.toml                 # 依賴 ctxstore-client（路徑依賴）、sqlite-vec、jieba、fastapi、uvicorn、pyyaml、filelock
├─ storage.yaml                   # 預設設定（D7）
├─ migrations/0001_init.sql       # D14
├─ src/ctxstore/
│  ├─ __main__.py                 # python -m ctxstore [--config storage.yaml]
│  ├─ config.py                   # StorageConfig（pydantic）+ load_config(path)
│  ├─ errors.py                   # 例外與錯誤碼對應
│  ├─ timeutil.py                 # now_iso()、days_ago_iso(n)
│  ├─ db.py                       # open_connection()、migrate()、tx 管理
│  ├─ tokenize.py                 # tokenize()、fts_query()
│  ├─ registry.py                 # @method decorator、MethodSpec、MethodRegistry
│  ├─ manager/
│  │  ├─ __init__.py              # StorageManager（組合下列 mixin）
│  │  ├─ messages.py  files.py  index.py  search.py  graph.py
│  │  ├─ memory.py  jobs.py  jsonstore.py  checkpoints.py
│  │  ├─ code_edits.py  state.py  ast.py  admin.py
│  ├─ executor.py                 # WriterThread、ReaderPool、Executor
│  ├─ http.py                     # FastAPI app factory
│  └─ local.py                    # LocalStorageClient
└─ tests/
   ├─ conftest.py                 # store fixture（之後參數化為 4 種用戶端）
   ├─ manager/test_*.py           # 各類方法
   └─ gateway/test_*.py           # HTTP、執行器、用戶端、程序
ctxstore-client/                  # 獨立小套件，只依賴 httpx、pydantic
├─ pyproject.toml
└─ src/ctxstore_client/
   ├─ __init__.py                 # 匯出 StorageClient、AsyncStorageClient、例外
   ├─ methods.py                  # METHODS: dict[str, Kind]
   ├─ codec.py                    # encode()、decode()
   ├─ errors.py                   # StorageError 與子類別（Gateway 與用戶端共用）
   └─ client.py                   # StorageClient、AsyncStorageClient、BatchBuilder
```

`ctxstore` 依賴 `ctxstore-client`（共用 codec、errors、methods），反過來不行。

---

### Task 1: 專案骨架、設定、例外、遷移

**Files:**
- Create: `ctxstore/pyproject.toml`、`ctxstore-client/pyproject.toml`、`ctxstore/storage.yaml`、`ctxstore/src/ctxstore/migrations/0001_init.sql`
- Create: `ctxstore-client/src/ctxstore_client/errors.py`、`ctxstore/src/ctxstore/{config,errors,timeutil,db}.py`、`ctxstore/src/ctxstore/manager/__init__.py`
- Test: `ctxstore/tests/manager/test_init.py`、`ctxstore/tests/conftest.py`

**Interfaces:**
- Produces:
  - `ctxstore_client.errors`：`StorageError(code: str, message: str, op_index: int | None = None)`，以及子類別 `StorageNotFoundError`（`NOT_FOUND`）、`StorageInvalidArgument`（`INVALID_ARGUMENT`）、`StorageReadOnlyViolation`（`READONLY_VIOLATION`）、`StorageConflictError`（`CONFLICT`）、`StorageBusyError`（`STORAGE_BUSY`）、`StorageTimeoutError`（`TIMEOUT`）、`StorageInternalError`（`INTERNAL`）、`StorageUnavailableError`（只在用戶端：連不上）、`StorageVersionError`、`StorageInitError`。`ERROR_HTTP_STATUS: dict[str, int]`。`error_from_code(code, message, op_index=None) -> StorageError`。
  - `ctxstore.config.StorageConfig`：欄位 `host="127.0.0.1"`、`port=8650`、`root: Path`、`embedding_dim=1024`、`queue_max`、`pool_size`、`call_timeout_seconds`、`batch_max_ops`、`max_body_mb`、`requeue_stale_seconds`、`requeue_interval_seconds`（D7 預設值）；`load_config(path: Path) -> StorageConfig` 讀 `storage.yaml` 的巢狀結構（`listen.host` 等）。
  - `ctxstore.db`：`open_connection(db_path: Path) -> sqlite3.Connection`（WAL、`busy_timeout=5000`、`foreign_keys=ON`、`synchronous=NORMAL`、載入 sqlite-vec、`row_factory=sqlite3.Row`、`isolation_level=None`）；`migrate(conn, migrations_dir: Path, embedding_dim: int) -> int`（回傳目前版本）；`vec_dim(conn) -> int | None`。
  - `ctxstore.manager.StorageManager(root: Path, embedding_dim: int = 1024, migrations_dir: Path | None = None)`：建立 D1 目錄、遷移、檢查維度（不符拋 `StorageInitError`）；`close()`。內部 `self._conn()` 回傳本執行緒的連線（`threading.local`），`self._write()` 是 context manager：外層沒有交易時以 `BEGIN IMMEDIATE` 開始、正常結束時 COMMIT、例外時 ROLLBACK；已在交易內（batch）就直接執行。

- [ ] **Step 1: 寫失敗的測試** `tests/manager/test_init.py`

```python
def test_empty_root_creates_layout(tmp_path):
    sm = StorageManager(tmp_path / "storage", embedding_dim=4)
    for d in ["db", "files/doc", "files/code", "json", "backups"]:
        assert (tmp_path / "storage" / d).is_dir()
    tables = {r[0] for r in sm._conn().execute("select name from sqlite_master")}
    assert {"conversations", "messages", "items", "chunks", "chunks_fts", "chunks_vec",
            "runs", "run_events", "state_commits", "file_asts", "code_edits"} <= tables
    assert sm._conn().execute("select max(version) from schema_version").fetchone()[0] == 1

def test_dim_mismatch_refuses(tmp_path):
    StorageManager(tmp_path / "s", embedding_dim=4).close()
    with pytest.raises(StorageInitError):
        StorageManager(tmp_path / "s", embedding_dim=8)

def test_migration_keeps_old_data(tmp_path):
    mig = tmp_path / "mig"; mig.mkdir()
    shutil.copy(DEFAULT_MIGRATIONS / "0001_init.sql", mig)
    sm = StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=mig)
    sm._conn().execute("insert into conversations(session_id, title, meta) values ('s1','t','{}')")
    sm.close()
    (mig / "0002_add_col.sql").write_text("ALTER TABLE conversations ADD COLUMN extra TEXT;")
    sm = StorageManager(tmp_path / "s", embedding_dim=4, migrations_dir=mig)
    assert sm._conn().execute("select title from conversations").fetchone()[0] == "t"
    assert sm._conn().execute("select max(version) from schema_version").fetchone()[0] == 2

def test_load_config_defaults(tmp_path):
    p = tmp_path / "storage.yaml"; p.write_text("root: ./storage\n")
    c = load_config(p)
    assert (c.host, c.port, c.queue_max, c.pool_size, c.batch_max_ops) == ("127.0.0.1", 8650, 1000, 4, 500)
```

`conftest.py` 提供 `store` fixture：`StorageManager(tmp_path / "storage", embedding_dim=4)`，測試結束時 `close()`。後續所有 manager 測試的 embedding 維度都用 4。

- [ ] **Step 2: 執行，確認失敗**

Run: `cd ctxstore && pip install -e ../ctxstore-client -e .[test] && pytest tests/manager/test_init.py -v`
Expected: FAIL（`ModuleNotFoundError: ctxstore.manager`）

- [ ] **Step 3: 實作**上面 Interfaces 列出的檔案。`0001_init.sql` 依 D14 建表，外加 `CREATE TABLE schema_version(version INTEGER NOT NULL)`。`migrate` 依檔名排序執行版本號大於目前版本的檔案，每個檔案在一個交易內用 `executescript` 執行並寫入版本號。

- [ ] **Step 4: 執行，確認通過**

Run: `pytest tests/manager/test_init.py -v`
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add ctxstore ctxstore-client
git commit -m "L4: project skeleton, config, errors, migrations"
```

---

### Task 2: 方法標記、訊息與 JSON

**Files:**
- Create: `ctxstore/src/ctxstore/registry.py`、`manager/messages.py`、`manager/jsonstore.py`
- Test: `ctxstore/tests/manager/test_messages.py`、`tests/manager/test_json.py`

**Interfaces:**
- Consumes: Task 1 的 `StorageManager._conn()`、`_write()`。
- Produces:
  - `ctxstore.registry`：`Kind = Literal["read", "write", "idempotent"]`；decorator `method(kind: Kind, *, batchable: bool = True, http: bool = True)`，會在函式上設 `__storage_method__ = MethodSpec(name, kind, batchable, http, fn)`。後續所有 Task 的公開方法都要加這個 decorator，類別依規格 §3.3。`enqueue_job` 標 `write`（有 `dedupe_key` 才冪等，用戶端特別處理，見 Task 12）。
  - `save_message(session_id: str | None, role: str, content: str, *, scope: str | None = None, kind: str = "message", metadata: dict | None = None) -> int`（寫）。`scope` 為 None 時用 `f"session:{session_id}"`。
  - `get_messages(session_id: str, limit: int = 20) -> list[dict]`（讀）：該 session 最新的 `limit` 筆，依 id 由舊到新。
  - `execute_query(sql: str, params: list = []) -> list[dict]`（讀）：去掉前後空白與結尾分號後必須以 `select`（不分大小寫）開頭且不含其他 `;`，否則拋 `StorageReadOnlyViolation`。執行用 `PRAGMA query_only=ON` 的連線。
  - `save_json(name: str, data: dict | list) -> str`（冪等，回傳 name）；`load_json(name: str) -> dict | list | None`（讀）。`name` 必須符合 `^[A-Za-z0-9_-]+$`，否則 `ValueError`。寫入時先寫暫存檔，再用 `os.replace` 換上。
  - 訊息的 dict 欄位：`{id, session_id, role, content, scope, kind, consolidated, metadata, created_at}`，其中 `metadata` 是 dict。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_message_roundtrip_unicode(store):
    text = "中文 emoji🙂\r\nTAB\t控制\x07"
    mid = store.save_message("s1", "user", text, metadata={"source": "user"})
    [m] = store.get_messages("s1")
    assert (m["id"], m["content"], m["scope"], m["metadata"]) == (mid, text, "session:s1", {"source": "user"})

def test_get_messages_returns_latest_in_order(store):
    for i in range(5): store.save_message("s1", "user", f"m{i}")
    assert [m["content"] for m in store.get_messages("s1", limit=2)] == ["m3", "m4"]

@pytest.mark.parametrize("sql", ["delete from messages", "select 1; drop table items", "pragma user_version=3"])
def test_execute_query_rejects_non_select(store, sql):
    with pytest.raises(StorageReadOnlyViolation): store.execute_query(sql)

def test_execute_query_select(store):
    store.save_message("s1", "user", "x")
    assert store.execute_query("select count(*) as n from messages")[0]["n"] == 1

def test_json_roundtrip_and_name_rule(store):
    store.save_json("sources", {"repos": ["計費"]})
    assert store.load_json("sources") == {"repos": ["計費"]}
    assert store.load_json("missing") is None
    with pytest.raises(ValueError): store.save_json("../x", {})
```

- [ ] **Step 2: 執行，確認失敗** — Run: `pytest tests/manager/test_messages.py tests/manager/test_json.py -v`，Expected: FAIL（`AttributeError: save_message`）
- [ ] **Step 3: 實作**上面列出的方法，並把 mixin 組進 `StorageManager`。
- [ ] **Step 4: 執行，確認通過** — Expected: 7 passed
- [ ] **Step 5: Commit** — `git commit -m "L4: method registry decorator, messages, json"`

---

### Task 3: 檔案、索引物件、檢索

**Files:**
- Create: `ctxstore/src/ctxstore/tokenize.py`、`manager/files.py`、`manager/index.py`、`manager/search.py`
- Test: `tests/manager/test_tokenize.py`、`test_files.py`、`test_index.py`、`test_search.py`

**Interfaces:**
- Consumes: Task 2 的 `@method`。
- Produces:
  - `tokenize(text: str) -> str`、`fts_query(text: str) -> str | None`（沒有詞時回 None）（D3）。
  - 檔案：`save_file(category: str, file_name: str, content: bytes) -> str`（寫；存到 `files/{category}/{file_id}_{file_name}`，`file_id = "f_" + uuid4().hex[:12]`）；`read_file(file_id) -> bytes`（讀；不存在拋 `StorageNotFoundError`）；`delete_file(file_id) -> bool`（冪等；copied 才刪實體檔，external 只刪登記；`file_asts` 經 FK cascade 一併刪除）；`register_external_file(category, collection, abs_path: str) -> str`（冪等）；`get_file_info(file_id) -> dict | None`；`list_files(collection, *, status=None) -> list[dict]`；`detect_changes(collection, current_paths: list[str]) -> ChangeSet`（先比 mtime 與 size，不同才算 SHA-256，再跟 `content_hash` 比）；`update_file_status(file_id, index_status, content_hash=None) -> None`（冪等；有給 hash 時一併更新 size 與 mtime）。
  - 索引物件：`upsert_item(item: dict) -> None`（必要鍵 `uri, module, kind`）；`get_item(uri) -> dict | None`；`list_children(parent_uri: str | None, *, limit=100, cursor: str | None = None) -> Page`（依 uri 排序；cursor 為上一頁最後一個 uri）；`delete_items(uri_prefix) -> int`（冪等；同一交易內刪除前綴下的 items、contents、chunks 及其 FTS／向量列，以及 src 或 dst 在前綴下的 edges；回傳刪除的 item 數）；`save_content(uri, body) -> None`；`read_content(uri, *, offset=0, length=None) -> str`（以字元計）。
  - 檢索：`replace_chunks(item_uri, chunks: list[{text, span, embedding}]) -> None`（冪等；item 必須存在，否則 `StorageNotFoundError`；先用 FTS 的 `'delete'` 指令刪舊列並刪 vec 列，再寫入新列，`module` 取自 item；embedding 長度不符就 `ValueError`）；`search_fts(query, *, module=None, uri_prefix=None, limit=50) -> list[Hit]`；`search_vector(embedding: list[float], *, module=None, uri_prefix=None, limit=50) -> list[Hit]`。有 `uri_prefix` 時先取 `limit*4` 筆，再在 L4 內過濾前綴，最後截成 `limit`。

- [ ] **Step 1: 寫失敗的測試**（向量維度 4）

```python
def test_tokenize_identifier():
    assert set("get user name getusername".split()) <= set(tokenize("getUserName").split())

def test_external_file_not_copied_and_idempotent(store, tmp_path):
    f = tmp_path / "a.py"; f.write_text("x=1")
    a = store.register_external_file("code", "billing", str(f))
    assert store.register_external_file("code", "billing", str(f)) == a
    assert not any((store.root / "files/code").iterdir())
    store.delete_file(a); assert f.exists()

def test_detect_changes(store, tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"; a.write_text("1"); b.write_text("2")
    fa = store.register_external_file("code", "r", str(a)); fb = store.register_external_file("code", "r", str(b))
    for fid, p in [(fa, a), (fb, b)]: store.update_file_status(fid, "indexed", sha256_file(p))
    a.write_text("changed"); c = tmp_path / "c.py"; c.write_text("3")
    cs = store.detect_changes("r", [str(a), str(c)])
    assert cs["added"] == [str(c)]
    assert cs["modified"] == [{"file_id": fa, "path": str(a)}]
    assert cs["deleted"] == [{"file_id": fb, "path": str(b)}]

def test_copied_file_bytes_roundtrip(store):
    data = "中文\r\n".encode() + b"\x00\xff"
    assert store.read_file(store.save_file("doc", "x.bin", data)) == data

def test_list_children_paging(store):
    for i in range(3): store.upsert_item({"uri": f"doc://c/{i}", "module": "docs", "kind": "doc", "parent_uri": "doc://c"})
    p1 = store.list_children("doc://c", limit=2)
    p2 = store.list_children("doc://c", limit=2, cursor=p1["next_cursor"])
    assert [i["uri"] for i in p1["items"] + p2["items"]] == ["doc://c/0", "doc://c/1", "doc://c/2"]
    assert p2["next_cursor"] is None

def test_fts_chinese_two_char_word(store):
    _item(store, "doc://hr/leave", "員工請假需提前三天申請")
    assert [h["item_uri"] for h in store.search_fts("請假")] == ["doc://hr/leave"]

def test_fts_identifier(store):
    _item(store, "code://r/a.py#f", "def getUserName(): pass", module="code")
    assert store.search_fts("user name")[0]["item_uri"] == "code://r/a.py#f"

def test_fts_natural_sentence_query(store):           # Review Focus 1
    _item(store, "doc://hr/annual", "年假申請流程：填寫表單")
    assert store.search_fts("請問年假要怎麼申請")

@pytest.mark.parametrize("q", ['"', "*", "a -b", "AND", "(x", "NEAR(", ""])
def test_fts_query_with_syntax_chars(store, q):       # Review Focus 2
    assert isinstance(store.search_fts(q), list)

def test_vector_order_and_module_filter(store):
    _item(store, "code://r/x", "x", module="code", emb=[1, 0, 0, 0])
    _item(store, "doc://d/y", "y", module="docs", emb=[0.9, 0.1, 0, 0])
    _item(store, "doc://d/z", "z", module="docs", emb=[0, 1, 0, 0])
    assert [h["item_uri"] for h in store.search_vector([1, 0, 0, 0])] == ["code://r/x", "doc://d/y", "doc://d/z"]
    assert [h["item_uri"] for h in store.search_vector([1, 0, 0, 0], module="docs")] == ["doc://d/y", "doc://d/z"]

def test_replace_and_delete_keep_indexes_consistent(store):
    _item(store, "doc://d/a", "one", n_chunks=3); _item(store, "doc://d/a", "two", n_chunks=1)
    assert _counts(store) == (1, 1, 1)
    store.delete_items("doc://d/")
    assert _counts(store) == (0, 0, 0)

def test_replace_chunks_wrong_dim_rolls_back(store):  # Review Focus 3
    _item(store, "doc://d/a", "keep")
    with pytest.raises(ValueError):
        store.replace_chunks("doc://d/a", [{"text": "new", "span": None, "embedding": [1, 2]}])
    assert store.search_fts("keep")

def test_delete_items_prefix_is_literal(store):       # Review Focus 4
    _item(store, "code://axb/f", "x"); _item(store, "code://a_b/f", "y")
    assert store.delete_items("code://a_b/") == 1
    assert store.get_item("code://axb/f")
```

測試輔助函式 `_item(store, uri, text, module="docs", emb=None, n_chunks=1)`：先 `upsert_item`，再以 `replace_chunks` 寫入 `n_chunks` 個 chunk，embedding 預設 `[0.1, 0.2, 0.3, 0.4]`。`_counts(store)` 回傳 `chunks`、`chunks_fts`、`chunks_vec` 三者的筆數。`sha256_file(path)` 由 `ctxstore.manager.files` 匯出。

- [ ] **Step 2: 執行，確認失敗** — Run: `pytest tests/manager/test_tokenize.py tests/manager/test_files.py tests/manager/test_index.py tests/manager/test_search.py -v`，Expected: FAIL
- [ ] **Step 3: 實作**上面列出的方法。向量以 `struct.pack(f"{n}f", *v)` 寫入。KNN 用 `WHERE embedding MATCH ? AND k = ?`；有 module 時加 `AND module = ?`。
- [ ] **Step 4: 執行，確認通過** — Expected: all passed
- [ ] **Step 5: Commit** — `git commit -m "L4: files, items, FTS and vector search"`

---

### Task 4: 關係圖與工作佇列

**Files:**
- Create: `manager/graph.py`、`manager/jobs.py`
- Test: `tests/manager/test_graph.py`、`tests/manager/test_jobs.py`

**Interfaces:**
- Produces:
  - `add_edges(edges: list[Edge]) -> None`（冪等；主鍵重複時覆寫 metadata）；`replace_edges_from(src_uri_prefix, edges) -> None`（冪等；先刪除前綴下的出邊）；`get_neighbors(uri, *, rel=None, direction: Literal["out", "in", "both"] = "out", depth=1, limit=100) -> list[Edge]`（depth 用遞迴 CTE，上限 3，超過就 `ValueError`）。
  - `enqueue_job(module, kind, payload: dict, *, priority=100, dedupe_key=None) -> int | None`（同 `dedupe_key` 已有 queued／running 的工作時回 None）；`claim_job(worker_id, *, kinds: list[str] | None = None) -> dict | None`（`batchable=False`；以單一 `UPDATE jobs SET status='running', claimed_by=?, attempts=attempts+1, updated_at=? WHERE id = (SELECT id ... WHERE status='queued' AND (run_after IS NULL OR run_after <= now) ORDER BY priority, id LIMIT 1) RETURNING *` 取得）；`complete_job(job_id) -> None`；`fail_job(job_id, error, *, max_attempts=3) -> None`（未達上限時改回 queued，`run_after = now + 2**attempts` 秒；達上限時 failed）；`requeue_stale_jobs(timeout_seconds=600) -> int`；`job_stats(module=None) -> dict[str, int]`（鍵為 `queued`、`running`、`done`、`failed`，沒有的填 0）。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_neighbors_in_out_depth(store):
    store.add_edges([_e("a", "b", "calls"), _e("b", "c", "calls")])
    assert [e["dst_uri"] for e in store.get_neighbors("a")] == ["b"]
    assert {e["dst_uri"] for e in store.get_neighbors("a", depth=2)} == {"b", "c"}
    assert [e["src_uri"] for e in store.get_neighbors("b", direction="in")] == ["a"]
    with pytest.raises(ValueError): store.get_neighbors("a", depth=4)

def test_replace_edges_from(store):
    store.add_edges([_e("f#1", "x", "calls")]); store.replace_edges_from("f#", [_e("f#2", "y", "calls")])
    assert [e["src_uri"] for e in store.get_neighbors("x", direction="in")] == []

def test_dedupe(store):
    assert store.enqueue_job("code", "index_file", {}, dedupe_key="k") is not None
    assert store.enqueue_job("code", "index_file", {}, dedupe_key="k") is None

def test_two_workers_claim_each_job_once(store_factory):
    s = store_factory()
    for i in range(1000): s.enqueue_job("code", "index_file", {"i": i})
    got = run_two_threads(lambda w: drain(store_factory(), w))   # 兩個執行緒各自開用戶端、領到空為止
    assert sorted(got) == list(range(1, 1001))

def test_requeue_stale(store):
    jid = store.enqueue_job("code", "k", {}); store.claim_job("w1")
    backdate(store, "jobs", "updated_at", seconds=601, where=f"id={jid}")
    assert store.requeue_stale_jobs(600) == 1
    assert store.job_stats()["queued"] == 1

def test_fail_backoff_then_failed(store):
    jid = store.enqueue_job("code", "k", {})
    for _ in range(3):
        backdate(store, "jobs", "run_after", seconds=100, where=f"id={jid}")   # 跳過退避等待
        assert store.claim_job("w")["id"] == jid
        store.fail_job(jid, "boom")
    assert store.job_stats()["failed"] == 1
```

`tests/helpers.py`：`backdate(store, table, column, *, seconds=0, days=0, where)` 直接以 sqlite3 開啟 `store.root/"db/agent_system.db"`，把欄位改成那麼久以前（D2 格式）。`store_factory` fixture 回傳可以重複呼叫、指向同一個 root 的用戶端建構函式。

- [ ] **Step 2: 執行，確認失敗** — Expected: FAIL
- [ ] **Step 3: 實作**上面列出的方法。
- [ ] **Step 4: 執行，確認通過** — Expected: all passed
- [ ] **Step 5: Commit** — `git commit -m "L4: graph edges and job queue"`

---

### Task 5: 記憶

**Files:**
- Create: `manager/memory.py`
- Test: `tests/manager/test_memory.py`

**Interfaces:**
- Consumes: Task 3 的 `upsert_item`、`replace_chunks`（在同一個交易內呼叫）。
- Produces:
  - `get_unconsolidated_messages(session_id=None, *, limit=100) -> list[dict]`；`mark_consolidated(message_ids: list[int]) -> None`。
  - `save_fact(fact: dict) -> str`（寫）：必要鍵 `scope`、`statement`；選用鍵 `entities`、`valid_from`（預設現在）、`source_message_ids`、`confidence`、`embedding`。產生 `uri = f"mem://{scope}/f_{uuid4().hex[:12]}"`。同一個交易內寫入 `memory_facts`、`items`（`module="memory"`、`kind="fact"`、`l0=statement`）與一個 chunk（`text=statement`；沒有 embedding 時用零向量）。
  - `invalidate_fact(uri, *, at=None, superseded_by=None) -> None`（冪等）：設定 `invalid_at`；有 `superseded_by` 時加一條 `(superseded_by, "supersedes", uri)` 邊。
  - `get_facts(scope, *, include_invalid=False, limit=100) -> list[dict]`。
  - `purge_messages(older_than_days: int) -> int`（冪等）：只刪除 `consolidated=1`、建立時間早於該天數、且 `json_extract(metadata,'$.source')` 不是 `'user'` 的訊息。
  - `list_messages(scope, *, kind=None, metadata_filter: dict | None = None, after_id: int | None = None, limit=100) -> list[dict]`：依 id 遞增；`metadata_filter` 的每個鍵都必須符合 `^[A-Za-z0-9_]+$`，否則 `ValueError`；比對方式為 `json_extract(metadata, '$.' || key) = value`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_invalidate_hides_fact(store):
    uri = store.save_fact({"scope": "project:billing", "statement": "發票用 UTC"})
    store.invalidate_fact(uri)
    assert store.get_facts("project:billing") == []
    assert [f["uri"] for f in store.get_facts("project:billing", include_invalid=True)] == [uri]

def test_fact_is_searchable(store):
    store.save_fact({"scope": "user:u1", "statement": "偏好繁體中文"})
    assert store.search_fts("繁體中文", module="memory")[0]["item_uri"].startswith("mem://user:u1/")

def test_purge_keeps_user_instructions(store):
    u = store.save_message("s1", "user", "請用繁中", kind="event", metadata={"source": "user"})
    s = store.save_message("s1", "assistant", "step 摘要", kind="event", metadata={"source": "step"})
    store.mark_consolidated([u, s]); backdate(store, "messages", "created_at", days=40, where="1=1")
    assert store.purge_messages(30) == 1
    assert [m["id"] for m in store.list_messages("session:s1", metadata_filter={"source": "user"})] == [u]

def test_list_messages_after_id_and_bad_key(store):
    ids = [store.save_message("s1", "user", str(i)) for i in range(3)]
    assert [m["id"] for m in store.list_messages("session:s1", after_id=ids[0])] == ids[1:]
    with pytest.raises(ValueError): store.list_messages("session:s1", metadata_filter={"a') or 1=1 --": 1})
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L4: memory facts and message retention"`

---

### Task 6: Checkpoint

**Files:**
- Create: `manager/checkpoints.py`
- Test: `tests/manager/test_checkpoints.py`

**Interfaces:**
- Produces:
  - `put_checkpoint(thread_id, checkpoint_ns, checkpoint_id, *, parent_checkpoint_id: str | None, type: str | None, checkpoint: bytes, metadata: dict) -> None`（冪等；同主鍵覆寫）。
  - `put_checkpoint_writes(thread_id, checkpoint_ns, checkpoint_id, task_id, writes: list[{idx, channel, type, value: bytes}], *, task_path="") -> None`（冪等；`idx < 0` 用 INSERT OR REPLACE，`idx >= 0` 用 INSERT OR IGNORE）。
  - `get_checkpoint(thread_id, checkpoint_ns="", checkpoint_id=None) -> dict | None`：沒給 id 時取 `checkpoint_id` 字串最大的一筆。回傳 `{thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata, created_at, pending_writes: [{task_id, task_path, idx, channel, type, value}]}`，writes 依 `task_id, idx` 排序。
  - `list_checkpoints(thread_id=None, *, checkpoint_ns=None, before: str | None = None, filter: dict | None = None, limit: int | None = None) -> list[dict]`：新到舊、不含 pending_writes；`filter` 對 metadata 做鍵值相等比對（鍵規則同 Task 5）。
  - `delete_checkpoint_thread(thread_id) -> int`（冪等；回傳刪除的 checkpoint 數）。
  - 內部函式 `_write_checkpoint(conn, cp: dict)`、`_write_writes(conn, ...)` 給 Task 7 的 `commit_run_state` 重用。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_latest_specific_and_branch(store):
    blob = b"\x00\x01\r\n" + "中".encode()
    for cid, parent in [("cp1", None), ("cp2", "cp1"), ("cp3", "cp2")]:
        store.put_checkpoint("t", "", cid, parent_checkpoint_id=parent, type="msgpack", checkpoint=blob, metadata={"step": cid})
    assert store.get_checkpoint("t")["checkpoint_id"] == "cp3"
    assert store.get_checkpoint("t", "", "cp1")["checkpoint"] == blob
    store.put_checkpoint("t", "", "cp2b", parent_checkpoint_id="cp1", type="msgpack", checkpoint=blob, metadata={})
    parents = {c["checkpoint_id"]: c["parent_checkpoint_id"] for c in store.list_checkpoints("t")}
    assert parents == {"cp1": None, "cp2": "cp1", "cp3": "cp2", "cp2b": "cp1"}
    assert [c["checkpoint_id"] for c in store.list_checkpoints("t", before="cp3", limit=1)] == ["cp2b"]

def test_writes_idx_rules_and_delete(store):
    store.put_checkpoint("t", "", "c", parent_checkpoint_id=None, type=None, checkpoint=b"x", metadata={})
    store.put_checkpoint("u", "", "c", parent_checkpoint_id=None, type=None, checkpoint=b"x", metadata={})
    w = lambda idx, v: [{"idx": idx, "channel": "ch", "type": None, "value": v}]
    store.put_checkpoint_writes("t", "", "c", "task", w(0, b"a")); store.put_checkpoint_writes("t", "", "c", "task", w(0, b"b"))
    store.put_checkpoint_writes("t", "", "c", "task", w(-1, b"a")); store.put_checkpoint_writes("t", "", "c", "task", w(-1, b"b"))
    vals = {pw["idx"]: pw["value"] for pw in store.get_checkpoint("t")["pending_writes"]}
    assert vals == {0: b"a", -1: b"b"}
    assert store.delete_checkpoint_thread("t") == 1
    assert store.get_checkpoint("t") is None and store.get_checkpoint("u") is not None
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L4: checkpoints and pending writes"`

---

### Task 7: State（session、run、事件、commit）

**Files:**
- Create: `manager/state.py`
- Test: `tests/manager/test_state.py`

**Interfaces:**
- Consumes: Task 6 的 `_write_checkpoint`、`_write_writes`。
- Produces:
  - `create_session(meta: dict) -> str`（寫；uuid4 字串；`title = meta.get("title")`）；`get_session(session_id) -> dict | None`：`{session_id, meta, created_at, updated_at}`；`update_session(session_id, meta) -> None`（冪等；取代 meta，同步更新 title 與 updated_at；不存在時 `StorageNotFoundError`）。
  - `list_sessions() -> list[dict]`：依 updated_at 新到舊；每筆加上 `title`、`latest_run: {run_id, status, pause_reason, loop} | None`（該 session 最新的**主** run，也就是 `parent_run_id IS NULL`）、`pending_approvals: int`（該 session 所有 run 的加總，含子 run）。
  - `RUN_COLUMNS = ("session_id", "parent_run_id", "status", "pause_reason", "loop", "pending_approvals")`。`create_run(run: dict) -> str`（寫；`session_id`、`status` 必要；session 不存在時 `StorageNotFoundError`；不屬於 `RUN_COLUMNS` 的鍵放進 `data`）；`get_run(run_id) -> dict | None`（欄位與 data 合併，加上 `run_id, created_at, updated_at`）；`list_runs(*, session_id=None, status: str | list[str] | None = None) -> list[dict]`（依 created_at 由舊到新）。
  - `commit_run_state(commit_id, run_id, *, run_fields: dict | None = None, events: list[{type, ts, data}] = [], checkpoint: dict | None = None, writes: list[dict] = []) -> list[int]`（冪等），在**同一個交易**內依序：(1) `commit_id` 已存在就回傳當時的 seqs；(2) run 不存在就 `StorageNotFoundError`；(3) 更新 run 欄位，其他鍵合併進 data，並更新 run 與 session 的 updated_at；(4) 事件的 seq 從 `max(seq)+1` 起依序編號；(5) 有 `checkpoint` 時寫入（鍵同 `put_checkpoint` 的參數）；`writes` 每筆含 `thread_id, checkpoint_ns, checkpoint_id, task_id, task_path?, idx, channel, type, value`；(6) 寫入 `state_commits`；回傳 seqs。
  - `read_run_events(run_id, after_seq=0, limit=500) -> list[{seq, type, ts, data}]`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_commit_idempotent(store):
    sid = store.create_session({"title": "t"}); rid = store.create_run({"session_id": sid, "status": "running"})
    ev = [{"type": "progress", "ts": "2026-12-26T00:00:00Z", "data": {"current": 1}}]
    assert store.commit_run_state("c1", rid, events=ev) == [1]
    assert store.commit_run_state("c1", rid, events=ev) == [1]
    assert len(store.read_run_events(rid)) == 1

def test_commit_rolls_back_on_checkpoint_error(store):
    sid = store.create_session({}); rid = store.create_run({"session_id": sid, "status": "running"})
    with pytest.raises(Exception):
        store.commit_run_state("c2", rid, run_fields={"status": "paused"},
                               events=[{"type": "x", "ts": "t", "data": {}}],
                               checkpoint={"thread_id": "t"})          # 缺必要欄位 → 例外
    assert store.get_run(rid)["status"] == "running" and store.read_run_events(rid) == []

def test_concurrent_commits_contiguous(store_factory):
    s = store_factory(); sid = s.create_session({}); rid = s.create_run({"session_id": sid, "status": "running"})
    run_two_threads(lambda w: [store_factory().commit_run_state(f"{w}-{i}", rid, events=[{"type": "x", "ts": "t", "data": {}}]) for i in range(100)])
    assert [e["seq"] for e in s.read_run_events(rid)] == list(range(1, 201))

def test_list_sessions_summary(store):
    sid = store.create_session({"title": "a"})
    main = store.create_run({"session_id": sid, "status": "paused", "pause_reason": "user_stop", "loop": "react"})
    for _ in range(2): store.create_run({"session_id": sid, "status": "awaiting_approval", "parent_run_id": main, "pending_approvals": 1})
    [s] = store.list_sessions()
    assert s["latest_run"]["status"] == "paused" and s["pending_approvals"] == 2
    store.update_session(sid, {"title": "新標題", "title_source": "user"})
    assert store.list_sessions()[0]["title"] == store.get_session(sid)["meta"]["title"] == "新標題"

def test_unknown_run_and_extra_fields(store):
    with pytest.raises(StorageNotFoundError): store.commit_run_state("c", "nope")
    sid = store.create_session({}); rid = store.create_run({"session_id": sid, "status": "queued", "limits": {"steps": 5}})
    assert store.get_run(rid)["limits"] == {"steps": 5}
    assert store.list_runs(session_id=sid, status=["queued", "running"])[0]["run_id"] == rid
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L4: sessions, runs, events, idempotent commit"`

---

### Task 8: 程式碼修改紀錄與 AST

**Files:**
- Create: `manager/code_edits.py`、`manager/ast.py`、`manager/admin.py`
- Test: `tests/manager/test_code_edits.py`、`tests/manager/test_ast.py`、`tests/manager/test_admin.py`

**Interfaces:**
- Produces:
  - `record_code_edit(edit_id, *, repo, uri, op, files: list[{path, before_hash, after_hash, before_content: bytes, diff}]) -> None`（寫；`edit_id` 已存在時拋 `StorageConflictError`）；`get_code_edit(edit_id) -> dict | None`：`{edit_id, repo, uri, op, status, created_at, undone_at, files: [...]}`；`mark_code_edit_undone(edit_id) -> bool`（寫）；`list_code_edits(*, repo=None, path=None, limit=50) -> list[dict]`（新到舊，每個 edit_id 一筆，含 `paths`，不含 `before_content`）；`purge_code_edits(older_than_days=30) -> int`（冪等；回傳刪除的 edit_id 數）。
  - `save_ast(file_id, language, content_hash, ast_data: dict | str, *, ast_format="json_zlib", has_errors=False, node_count=None) -> None`（冪等；dict 以 `json.dumps(ensure_ascii=False)` 序列化，UTF-8 後用 `zlib.compress` 壓縮）；`get_ast(file_id, *, expected_hash=None) -> dict | None`（hash 不符時回 None）；`delete_ast(file_id) -> bool`；`list_ast_errors(collection=None) -> list[{file_id, file_path, language}]`。
  - `health() -> dict`：`{status: "ok", api_version: "1.0", schema_version, embedding_dim, writer_queue_depth}`。`writer_queue_depth` 由 Task 10 注入，manager 單獨使用時為 0。
  - `backup(dest_path: str) -> None`（`write`、`batchable=False`、`http=False`）：目的地必須在 `root/"backups"` 底下，否則 `ValueError`；用 `sqlite3.Connection.backup`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_code_edit_lifecycle(store):
    content = "中文\r\nline\r\n".encode()
    files = [{"path": p, "before_hash": "h0", "after_hash": "h1", "before_content": content, "diff": "-a\n+b"} for p in ("/r/a.py", "/r/b.py")]
    store.record_code_edit("e1", repo="r", uri="code://r/a.py#f", op="replace", files=files)
    got = store.get_code_edit("e1")
    assert [f["before_content"] for f in got["files"]] == [content, content]
    with pytest.raises(StorageConflictError): store.record_code_edit("e1", repo="r", uri="u", op="replace", files=files)
    assert store.mark_code_edit_undone("e1") is True and store.mark_code_edit_undone("e1") is False
    store.record_code_edit("e2", repo="r", uri="u", op="delete", files=files[1:])
    assert [e["edit_id"] for e in store.list_code_edits(path="/r/a.py")] == ["e1"]
    backdate(store, "code_edits", "created_at", days=31, where="edit_id='e1'")
    assert store.purge_code_edits(30) == 1

def test_ast_roundtrip_and_cascade(store, tmp_path):
    f = tmp_path / "a.py"; f.write_text("x")
    fid = store.register_external_file("code", "r", str(f))
    big = {"type": "module", "children": [{"type": "identifier", "text": "變數"}] * 5000}
    store.save_ast(fid, "python", "h1", big, node_count=5001)
    assert store.get_ast(fid)["ast_data"] == big
    raw = store.execute_query("select length(ast_blob) as n from file_asts")[0]["n"]
    assert raw < len(json.dumps(big, ensure_ascii=False).encode()) / 5
    assert store.get_ast(fid, expected_hash="other") is None
    store.delete_file(fid); assert store.get_ast(fid) is None

def test_backup_location(store):
    store.backup(str(store.root / "backups" / "b.db"))
    assert (store.root / "backups" / "b.db").stat().st_size > 0
    with pytest.raises(ValueError): store.backup(str(store.root / "elsewhere.db"))

def test_health(store):
    h = store.health()
    assert (h["status"], h["api_version"], h["embedding_dim"]) == ("ok", "1.0", 4)
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L4: code edit records, AST storage, health, backup"`

---

### Task 9: MethodRegistry、編碼、LocalStorageClient

**Files:**
- Modify: `ctxstore/src/ctxstore/registry.py`
- Create: `ctxstore-client/src/ctxstore_client/{methods,codec}.py`、`ctxstore/src/ctxstore/local.py`
- Modify: `ctxstore/tests/conftest.py`（`store` 參數化為 `manager`、`local`）
- Test: `tests/gateway/test_registry.py`、`tests/gateway/test_codec.py`

**Interfaces:**
- Consumes: Tasks 2–8 所有加了 `@method` 的方法。
- Produces:
  - `MethodRegistry.from_manager(cls=StorageManager) -> MethodRegistry`：`.get(name) -> MethodSpec`（找不到拋 `StorageNotFoundError`）、`.names()`、`.describe() -> list[{name, kind, batchable, schema}]`，其中 `schema` 是 `pydantic.TypeAdapter` 依函式簽名產生的 JSON Schema（略過 `self`）。`MethodSpec.validate(args: dict) -> dict`：以 `pydantic.validate_call` 的規則檢查參數，失敗時拋 `StorageInvalidArgument`（訊息列出出錯的欄位）。
  - `ctxstore_client.methods.METHODS: dict[str, Kind]`：手寫的表，內容與規格 §3.3 方法表相同（含 `backup: "write"`）；`IDEMPOTENT_WHEN = {"enqueue_job": "dedupe_key"}`。
  - `ctxstore_client.codec`：`encode(obj) -> JSON 可序列化物件`（bytes → `{"$b64"}`；鍵為 `embedding` 且值為數字陣列 → `{"$f32"}`；datetime → ISO UTC 字串；tuple → list）；`decode(obj)`：遞迴把 `{"$b64"}` 轉成 bytes、`{"$f32"}` 轉成 `list[float]`。
  - `LocalStorageClient(root: Path, embedding_dim: int = 1024)`：取得 D10 的鎖（被持有時拋 `StorageInitError`）；方法清單與 registry 相同，每次呼叫前先 `encode` 再 `decode` 參數與回傳值，確保跟 HTTP 走同一套編碼；所有寫入用同一把 `threading.Lock` 串行化；`batch()` 回傳與 Task 12 相同介面的 `BatchBuilder`；`close()` 會釋放鎖。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_client_table_matches_registry():
    reg = MethodRegistry.from_manager()
    assert {n: reg.get(n).kind for n in reg.names()} == METHODS

def test_validate_rejects_bad_args():
    with pytest.raises(StorageInvalidArgument): MethodRegistry.from_manager().get("get_messages").validate({"limit": "x"})

def test_backup_not_batchable_not_http():
    s = MethodRegistry.from_manager().get("backup"); assert (s.batchable, s.http) == (False, False)

def test_codec_roundtrip():
    v = {"b": "中\r\n".encode() + b"\x00", "embedding": [0.5] * 1024, "t": (1, 2)}
    out = decode(json.loads(json.dumps(encode(v))))
    assert out == {"b": v["b"], "embedding": [0.5] * 1024, "t": [1, 2]}

def test_local_client_refuses_when_locked(tmp_path):
    a = LocalStorageClient(tmp_path / "s", embedding_dim=4)
    with pytest.raises(StorageInitError): LocalStorageClient(tmp_path / "s", embedding_dim=4)
    a.close()
```

`conftest.py`：`store` 改為 `@pytest.fixture(params=["manager", "local"])`，Tasks 2–8 的所有測試都會對兩種用戶端各跑一次。

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行全部** `pytest -v`，Expected: 每個 manager 測試都有 `[manager]`、`[local]` 兩次，全數通過 → **Step 5: Commit** `git commit -m "L4: method registry, codec, LocalStorageClient"`

---

### Task 10: 執行器：單一寫入執行緒、讀取池、逾時、佇列滿

**Files:**
- Create: `ctxstore/src/ctxstore/executor.py`
- Test: `tests/gateway/test_executor.py`

**Interfaces:**
- Consumes: Task 9 的 `MethodRegistry`、`MethodSpec`。
- Produces:
  - `Executor(manager: StorageManager, registry: MethodRegistry, *, queue_max=1000, pool_size=4, timeout=10.0)`：
    - `async call(name: str, args: dict) -> Any`：讀取方法送進 `ThreadPoolExecutor(pool_size)`（每個執行緒有自己的連線）；寫入方法放進 `queue.Queue(maxsize=queue_max)`，滿了就立刻拋 `StorageBusyError`。以 `asyncio.wait_for(asyncio.wrap_future(fut), timeout)` 等候（計時含排隊時間），超時拋 `StorageTimeoutError`；已經開始執行的寫入照常做完或回滾。
    - `async batch(ops: list[{method, args}], max_ops=500) -> list[Any]`：先檢查（op 數量、全部都是 `kind != "read"` 且 `batchable`，否則 `StorageInvalidArgument`），然後當成一個寫入工作；寫入執行緒在一個 `BEGIN IMMEDIATE` 內依序呼叫，第 i 個失敗時回滾並拋出同類別的例外，並設定 `op_index=i`。
    - `queue_depth() -> int`；`start()`；`stop()`（排空佇列後結束）；另有每 `requeue_interval_seconds` 秒對 `requeue_stale_jobs(requeue_stale_seconds)` 排一次寫入的計時器。
  - `StorageManager.health()` 改為讀取 `Executor.queue_depth()`。

- [ ] **Step 1: 寫失敗的測試**

```python
async def test_batch_rolls_back_and_reports_index(executor):
    ops = [{"method": "save_message", "args": {"session_id": "s1", "role": "user", "content": f"m{i}"}} for i in range(3)]
    ops += [{"method": "upsert_item", "args": {"item": {"module": "docs"}}},          # 缺 uri → ValueError
            {"method": "save_message", "args": {"session_id": "s1", "role": "user", "content": "m9"}}]
    with pytest.raises(StorageInvalidArgument) as e: await executor.batch(ops)
    assert e.value.op_index == 3
    assert await executor.call("get_messages", {"session_id": "s1"}) == []

@pytest.mark.parametrize("m", ["get_item", "claim_job", "save_json", "save_file", "delete_file"])
async def test_batch_rejects_read_and_claim(executor, m):
    with pytest.raises(StorageInvalidArgument): await executor.batch([{"method": m, "args": {}}])

async def test_batch_max_ops(executor):
    with pytest.raises(StorageInvalidArgument): await executor.batch([{"method": "complete_job", "args": {"job_id": 1}}] * 501)

async def test_queue_full_busy_while_reads_work(slow_executor):   # queue_max=10，寫入執行緒被測試用的 Event 卡住
    results = await asyncio.gather(*[slow_executor.call("save_json", {"name": f"n{i}", "data": {}}) for i in range(50)], return_exceptions=True)
    assert sum(isinstance(r, StorageBusyError) for r in results) >= 39
    assert (await slow_executor.call("health", {}))["status"] == "ok"

async def test_timeout(slow_executor_timeout_01):
    with pytest.raises(StorageTimeoutError): await slow_executor_timeout_01.call("save_json", {"name": "x", "data": {}})
```

`slow_executor` fixture：用 monkeypatch 讓寫入執行緒在處理第一個工作時等待 `threading.Event`；測試結束時 set 這個 Event。

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L4: single-writer executor, reader pool, batch, timeouts"`

---

### Task 11: HTTP adapter

**Files:**
- Create: `ctxstore/src/ctxstore/http.py`
- Test: `tests/gateway/test_http.py`

**Interfaces:**
- Consumes: Task 10 的 `Executor`；`ctxstore_client.codec`、`errors.ERROR_HTTP_STATUS`。
- Produces: `create_app(executor: Executor, config: StorageConfig) -> FastAPI`，提供以下端點：
  - `POST /v1/call/{method}`：方法不存在或 `http=False`（例如 backup）時回 404 `NOT_FOUND`；body 先 `decode`，再 `validate`，再呼叫，結果 `encode`。
  - `POST /v1/batch`：body `{ops}`；失敗時 `error` 多一個 `op_index`。
  - `GET /v1/methods`：`registry.describe()`，但排除 `http=False` 的方法。
  - `GET /v1/health`：直接呼叫 `manager.health()`，不經寫入佇列。
  - `POST /v1/admin/backup`：body `{dest_path}`，排進寫入佇列。
  - Middleware：讀取或產生 `X-Request-Id`，並放進回應的 header 與 body；body 超過 `max_body_mb` 時回 400 `INVALID_ARGUMENT`；每個請求寫一行 JSON log `{request_id, method, kind, queued_ms, run_ms, code}`。
  - 例外處理：`StorageError` 依 `ERROR_HTTP_STATUS` 對應；其他例外一律 500 `INTERNAL`，訊息固定為 `"internal error"`，堆疊只寫進 log。JSON 回應用 `ensure_ascii=False`。

- [ ] **Step 1: 寫失敗的測試**（用 `httpx.AsyncClient(transport=ASGITransport(app))`）

```python
async def test_call_ok_and_request_id(api):
    r = await api.post("/v1/call/create_session", json={"meta": {"title": "中文"}}, headers={"X-Request-Id": "rq1"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["request_id"] == "rq1"

@pytest.mark.parametrize("path,body,code,status", [
    ("/v1/call/nope", {}, "NOT_FOUND", 404),
    ("/v1/call/backup", {"dest_path": "x"}, "NOT_FOUND", 404),
    ("/v1/call/get_messages", {"session_id": "s", "limit": "x"}, "INVALID_ARGUMENT", 400),
    ("/v1/call/execute_query", {"sql": "delete from items"}, "READONLY_VIOLATION", 403),
    ("/v1/call/update_session", {"session_id": "missing", "meta": {}}, "NOT_FOUND", 404),
])
async def test_error_mapping(api, path, body, code, status):
    r = await api.post(path, json=body)
    assert (r.status_code, r.json()["error"]["code"]) == (status, code)

async def test_conflict_and_internal(api, monkeypatch):
    f = {"path": "/r/a.py", "before_hash": "h0", "after_hash": "h1", "before_content": {"$b64": b64(b"x")}, "diff": ""}
    args = {"edit_id": "e", "repo": "r", "uri": "u", "op": "replace", "files": [f]}
    await api.post("/v1/call/record_code_edit", json=args)
    assert (await api.post("/v1/call/record_code_edit", json=args)).status_code == 409
    monkeypatch.setattr(StorageManager, "job_stats", lambda *a, **k: 1 / 0)
    r = await api.post("/v1/call/job_stats", json={})
    assert r.status_code == 500 and "Traceback" not in r.text
    assert (await api.get("/v1/health")).status_code == 200          # 程序沒掛

async def test_bytes_and_vectors_over_http(api):
    data = "中\r\n".encode() + b"\x00"
    fid = (await api.post("/v1/call/save_file", json={"category": "doc", "file_name": "a", "content": {"$b64": b64(data)}})).json()["result"]
    got = (await api.post("/v1/call/read_file", json={"file_id": fid})).json()["result"]
    assert base64.b64decode(got["$b64"]) == data

async def test_body_limit(api_small_body):        # max_body_mb=1
    r = await api_small_body.post("/v1/call/save_json", content=b"{" + b" " * (2 * 1024 * 1024) + b"}")
    assert r.json()["error"]["code"] == "INVALID_ARGUMENT"

async def test_methods_listing(api):
    names = {m["name"] for m in (await api.get("/v1/methods")).json()["result"]}
    assert "commit_run_state" in names and "backup" not in names
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行，確認通過** → **Step 5: Commit** `git commit -m "L4: HTTP adapter, error mapping, request id"`

---

### Task 12: StorageClient 與 AsyncStorageClient

**Files:**
- Create: `ctxstore-client/src/ctxstore_client/client.py`
- Modify: `ctxstore/tests/conftest.py`（`store` 參數再加上 `http`、`async`，全部跑在真的 uvicorn 上，root 在 `tmp_path`、隨機 port）
- Test: `tests/gateway/test_client.py`

**Interfaces:**
- Consumes: Task 11 的 HTTP API；`METHODS`、`IDEMPOTENT_WHEN`、codec、errors。
- Produces:
  - `StorageClient(base_url="http://127.0.0.1:8650/v1", *, timeout=10.0, retries=2, embedding_dim: int | None = None)`：`METHODS` 裡每個方法都是同名的實例方法，以 `__getattr__` 產生，名稱不在表內就拋 `AttributeError`；位置參數依 `/v1/methods` 的 schema 順序對應到參數名稱（第一次呼叫時取得並快取）。使用 `httpx.Client` 的 keep-alive。`health()` 會檢查版本（D8）。`batch() -> BatchBuilder`，用法是 `with client.batch() as b: b.upsert_item(...)`，離開區塊時送出 `/v1/batch`，結果放在 `b.results`；區塊內發生例外時不送出。`close()`。
  - `AsyncStorageClient`：同上，但每個方法都是 `async`，用 `httpx.AsyncClient`；`batch()` 回傳 `AsyncBatchBuilder`，用 `async with`（`__aexit__` 送出 `/v1/batch`）。
  - 重試（D9）：重試條件是 `httpx.ConnectError`、`httpx.ReadError`、`RemoteProtocolError`、`STORAGE_BUSY`、`TIMEOUT`，而且方法是 `read`、`idempotent`，或 `IDEMPOTENT_WHEN` 中指定的參數有值。重試用盡後拋原本的錯誤；連線類錯誤包成 `StorageUnavailableError("請確認 L4 Storage Gateway 已啟動")`。
  - `ctxstore_client.request_id_var: contextvars.ContextVar[str | None]`（預設 None）：有值時每個請求都帶 `X-Request-Id: <值>`。L3 應用層在每次工具呼叫時設定它，L3 與 L4 的 log 因此用同一個 id。
  - 版本檢查：第一次呼叫前先呼叫 `health()`（連不上時略過，等下一次呼叫再試）；`api_version` 主版本 ≠ `"1"`，或建構時給了 `embedding_dim` 而與伺服器不同，就拋 `StorageVersionError`。

- [ ] **Step 1: 寫失敗的測試**

```python
def test_retry_only_idempotent(gateway, flaky_proxy):     # Review Focus 5；flaky_proxy 會在第一個回應送出前切斷連線
    c = StorageClient(flaky_proxy.url, retries=2)
    sid = StorageClient(gateway.url).create_session({}); rid = StorageClient(gateway.url).create_run({"session_id": sid, "status": "running"})
    assert c.commit_run_state("c1", rid, events=[{"type": "x", "ts": "t", "data": {}}]) == [1]
    assert len(StorageClient(gateway.url).read_run_events(rid)) == 1
    flaky_proxy.reset()
    with pytest.raises(StorageUnavailableError): c.create_run({"session_id": sid, "status": "queued"})
    assert flaky_proxy.forwarded("create_run") == 1

def test_version_mismatch(gateway):
    with pytest.raises(StorageVersionError): StorageClient(gateway.url, embedding_dim=999).health()

def test_unreachable_is_unavailable():
    with pytest.raises(StorageUnavailableError): StorageClient("http://127.0.0.1:9/v1", retries=0).get_item("x")

def test_request_id_header_propagates(gateway, caplog_gateway):
    token = request_id_var.set("rq-42")
    try: StorageClient(gateway.url).job_stats()
    finally: request_id_var.reset(token)
    assert any(rec["request_id"] == "rq-42" for rec in caplog_gateway.records())

def test_batch_builder(gateway):
    c = StorageClient(gateway.url)
    with c.batch() as b:
        b.save_message("s1", "user", "a"); b.save_message("s1", "user", "b")
    assert len(b.results) == 2 and all(isinstance(r, int) for r in b.results)

async def test_async_client_parity(gateway):
    c = AsyncStorageClient(gateway.url); sid = await c.create_session({"title": "x"})
    assert (await c.get_session(sid))["meta"]["title"] == "x"
```

`caplog_gateway` fixture：測試用 gateway 的 JSON log 寫到一個 `io.StringIO`，`records()` 把每一行解析成 dict 回傳。

`flaky_proxy` fixture：一個小的 asyncio TCP 代理，對每個方法名稱只在「第一次」轉送請求後、轉回應前關閉連線，並記錄每個方法實際轉送了幾次。

`conftest.py`：`store` 參數改成 `["manager", "local", "http", "async"]`；`async` 以 `SyncFacade(AsyncStorageClient)` 包裝，在背景事件迴圈上執行，讓 Tasks 2–8 的同步測試可以直接使用。

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行全部** `pytest -v`，Expected: 所有 manager 測試在 4 種用戶端都通過 → **Step 5: Commit** `git commit -m "L4: sync/async StorageClient with retries, version check, batch"`

---

### Task 13: 程序進入點、獨佔、只聽本機、重啟、並行

**Files:**
- Create: `ctxstore/src/ctxstore/__main__.py`
- Test: `tests/gateway/test_process.py`

**Interfaces:**
- Consumes: Tasks 1、10、11。
- Produces: `python -m ctxstore --config storage.yaml`。啟動順序：讀設定 → host 不是 `127.0.0.1`、`localhost` 或 `::1` 時印出原因並以代碼 2 結束 → 取得鎖（D10，失敗時代碼 3）→ 建立 `StorageManager`（擴充、維度、遷移；失敗時代碼 4）→ `Executor.start()` → `uvicorn.run(create_app(...), host, port)`。收到 SIGINT／SIGTERM 時先停止 executor，再釋放鎖。另有 `ctxstore.__main__.main(argv) -> int` 方便測試。

- [ ] **Step 1: 寫失敗的測試**（以 `subprocess.Popen([sys.executable, "-m", "ctxstore", "--config", cfg])` 啟動，再輪詢 `/v1/health`）

```python
def test_refuses_non_loopback(tmp_path):
    assert run_main(tmp_path, host="0.0.0.0").returncode == 2

def test_second_gateway_and_local_client_refused(gateway_proc, tmp_path):
    assert run_main(gateway_proc.root, port=free_port()).returncode == 3
    with pytest.raises(StorageInitError): LocalStorageClient(gateway_proc.root, embedding_dim=4)

def test_restart_keeps_data_and_client_recovers(gateway_proc):
    c = StorageClient(gateway_proc.url, retries=0); sid = c.create_session({"title": "持久"})
    gateway_proc.stop()
    with pytest.raises(StorageUnavailableError): c.get_session(sid)
    gateway_proc.start()
    assert c.get_session(sid)["meta"]["title"] == "持久"

def test_reads_not_blocked_by_writes(gateway_proc):
    # 一個執行緒持續 save_message（目標每秒數百筆）5 秒，同時另一個執行緒做 search_fts
    lat, errors = read_latency_under_write_load(gateway_proc.url, seconds=5)
    assert not errors and percentile(lat, 95) < 0.5
```

- [ ] **Step 2: 執行，確認失敗** → **Step 3: 實作** → **Step 4: 執行全部** `pytest -v`，Expected: all passed → **Step 5: Commit** `git commit -m "L4: gateway entrypoint, exclusive lock, loopback-only"`

---

## 完成條件

- `cd ctxstore && pytest -v` 全部通過；Tasks 2–8 的每個測試都在 manager、local、http、async 四種用戶端各跑過一次。
- `python -m ctxstore --config storage.yaml` 啟動後，`curl http://127.0.0.1:8650/v1/health` 回 `{"ok": true, "result": {"status": "ok", "api_version": "1.0", ...}}`。
- 跨平台：本計畫只要求在 Linux 開發機上通過；Windows／macOS 的 CI matrix 等 L3 計畫完成後再補（路徑一律用 `pathlib`，鎖用 filelock，兩者都支援這兩個平台）。
