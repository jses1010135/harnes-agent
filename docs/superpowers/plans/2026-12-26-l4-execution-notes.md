# L4 執行紀錄：實作時的裁決與延後項目

來源：subagent-driven-development 帳本（2026-12-27）。這些裁決修正或補充了 2026-12-26-l4-storage-gateway.md。

## 裁決
| T1 self | test uses DEFAULT_MIGRATIONS not in Interfaces | Ruling R1 |
| T1 self | async tests across plan need pytest-asyncio mode | Ruling R2 |
| T4 self | test uses drain() undefined | Ruling R3 |
| T4/T7 ↔ T9/T12 | store_factory with multiple LocalStorageClient on same root → lock refuses second | Ruling R4 |
| T3/T4/T8 ↔ T12 | tests use store.root / backdate on http/async clients (no root) | Ruling R5 |
| T10/T11 self | T11 monkeypatches StorageManager.job_stats after app build | Ruling R6 |
- Ruling R7: methods with filesystem side effects (`save_json`, `save_file`, `delete_file`) are `batchable=False` — an SQLite rollback cannot undo a file write, and the "batch rolls back all" constraint must hold. Plan edited: Task 10 batch test now uses save_message/upsert_item, reject-list adds save_json/save_file/delete_file; Task 12 batch-builder test uses save_message. — Cost if wrong: L3 cannot batch these (L3 plan never batches them).
- Ruling R8: `execute_query` wraps `sqlite3.Error` into `ValueError` (→ INVALID_ARGUMENT); json writes use `allow_nan=False`; `get_messages` rejects `limit < 1` with ValueError. Folded into Task 3 as extras.
- Ruling R9 (Task 3): accept tokenize() also emitting single CJK characters for words missing from jieba's dictionary — jieba splits context-dependently (「請假」 alone vs inside 「員工請假…」), so plain shared tokenization still misses; character fallback restores recall and BM25 ranks exact-word hits higher — cost if wrong: lower precision / larger FTS index; swap for a Traditional Chinese dictionary later. Traditional dictionary deferred (final report).
- Ruling R10: requeue_stale_jobs increments attempts; a stale job whose attempts reach max_attempts becomes failed (with error "stale: worker lost") instead of queued — a poison job otherwise loops forever — cost: one extra column write.
- Ruling R11: complete_job/fail_job get optional `worker_id: str | None = None`; when given and it differs from the job's claimed worker (or the job is not running), the call does nothing — stops a late worker acting on a re-claimed job — L3 worker should pass it (L3 plan Task 10, note there).
- Ruling R12: add `idx_jobs_claim ON jobs(status, priority, id)` to 0001 (nothing deployed). Purging done jobs: not added (YAGNI; job_stats counts them) — revisit if the table grows.
- Ruling R15: argument type checks are done once, centrally, in Task 9's MethodRegistry dispatch: before calling a handler, bind args with inspect.signature (unknown/missing arg → ValueError) and check each value against the parameter annotation's basic type (str/int/float/bool/bytes/list/dict, Optional, Literal; bool is not int) → ValueError. Per-method isinstance checks stay where already written. — avoids repeating checks in ~60 methods — cost: annotations must be accurate.
- Ruling R16: commit_run_state rejects `session_id` in run_fields (ValueError) — runs never move sessions; create_run bumps the session's updated_at — a new run surfaces its session; a commit_id replay whose stored run_id differs → StorageConflictError (CONFLICT) — catches id collisions. Folded into Task 8 extras.
- Ruling R17 (Task 10): executor maps sqlite3.IntegrityError — UNIQUE/PRIMARY KEY → CONFLICT, other constraint (NOT NULL/CHECK/FK) → INVALID_ARGUMENT; backup runs on its own thread/connection, paged (pages=256), with progress= deadline (default 300 s, config backup_timeout_seconds) raising → STORAGE_BUSY on a locked destination; exempt from the 10 s call timeout and does not use a reader-pool slot.
- Ruling R18: codec packs `$f32` only at known vector positions (search_vector.embedding, replace_chunks.chunks[].embedding, save_fact.fact.embedding, and the same fields in results), not every key named "embedding" — otherwise user metadata/json with an "embedding" key is silently rewritten to float32 — cost: codec needs per-method position knowledge. Task 10 extra.
- Ruling R19 (amends R17): backup uses pages=-1 (one step) on its own connection — paged backup restarts on every concurrent commit and never finishes under steady writes (reviewer measured: 256 pages failed a 3 s deadline on 200 MB with 100 commits/s; -1 finished in 0.2 s); WAL keeps writers running; deadline still covers a locked destination. A destination file created by a failed backup is removed. Folded into Task 11 extras.
- Ruling R20: POST /v1/* requires Content-Type application/json (415 otherwise); Host header must be 127.0.0.1/localhost/[::1] with the listen port (403 otherwise); no CORS headers — blocks browser cross-origin writes and DNS rebinding — cost: clients must send JSON content type (StorageClient does).
- Ruling R21: R20 refusals keep code INVALID_ARGUMENT with HTTP 403/415; clients decide by the body's error code, never the status — the client (Task 12) must map from `error.code`, with the status only as fallback when the body is not JSON. Add a comment at the refusal site.
- Ruling R22: client default timeout = server call timeout + 5 s (15 s), so the server's TIMEOUT (with "the write may still complete") normally arrives first; client-side timeout still raises StorageTimeoutError. Folded into Task 13 extras.
- Ruling R23: accept hashing on the writer thread (FR4 only shortens the SQLite lock; gateway writes are single-threaded by design) — cost if wrong: one huge external file delays queued writes; fix later by hashing in the HTTP/local layer before enqueueing.
- Ruling R24: vector scoped search ceiling 4096 neighbours, documented — cost if wrong: very sparse scopes in a big index miss vector hits (FTS half of hybrid still finds them).
- Ruling R25: second-signal force exit skips cleanup; SQLite WAL recovery on next open is relied on — cost if wrong: a stale -wal file, recovered automatically by SQLite.
Rulings:
- R1: `ctxstore.db.DEFAULT_MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"` (repo `ctxstore/migrations`); StorageManager defaults to it. — plan used the name without defining it — wrong path → T1 test fails loudly.
- R2: `[tool.pytest.ini_options] asyncio_mode = "auto"` in both pyprojects. — plan's async tests have no markers — cost: none.
- R3: `drain(client, worker_id) -> list[int]`: loop claim_job until None, complete_job each, return claimed ids; `run_two_threads(fn) -> list` runs fn("w1"), fn("w2") in threads and concatenates results. — undefined helper — cheap to change.
- R4: `store_factory` for the `local` param returns the same LocalStorageClient instance each call (its write lock serializes); manager param returns new StorageManager on same root; http/async return new clients to same gateway. — lock forbids two locals — tests still exercise concurrency via threads.
- R5: every `store` fixture variant exposes `.root: Path` (StorageManager attribute; conftest facade attribute for clients); `backdate` uses it. — plan assumed root — none.
- R6: Executor/HTTP dispatch resolves handler at call time via `getattr(manager, name)`, never caches bound functions. — makes monkeypatch tests valid — none.


## 延後的小問題
Task 1: complete (commits 0035dc5..af8bc9f, review clean). Deferred minors: gitignore ctxstore/storage/ + _write() rollback test → folded into Task 2; listen-host loopback check → Task 13 (main refuses); malformed-section error, duplicate migration numbers, client path dep → final review. ⚠️ macOS enable_load_extension: cannot verify in this Linux container — note for final report.
- Deferred minors (final review): Windows os.replace PermissionError retry; mkstemp 0600 mode; direct query_only test; messages(session_id) index.
- Ruling R9 (Task 3): accept tokenize() also emitting single CJK characters for words missing from jieba's dictionary — jieba splits context-dependently (「請假」 alone vs inside 「員工請假…」), so plain shared tokenization still misses; character fallback restores recall and BM25 ranks exact-word hits higher — cost if wrong: lower precision / larger FTS index; swap for a Traditional Chinese dictionary later. Traditional dictionary deferred (final report).
User asked (2026-12-27) to fix the deferred findings → fix wave F1–F15 in fixes-1-3.md (supersedes the "final review" deferrals above).
Fix wave: complete (commits 1199683..c299b14, review + 1 fix round clean). Open minor: tokenizer get_dict_file instance override returns a closed handle if initialize() ever re-runs (not reachable today) → final review.
- Deferred to final review: LocalStorageClient close() vs concurrent call race (tests only).
- Deferred: large-body JSON parsing on the event loop (acceptable; revisit if latency matters).
Task 13: complete (commits b0c93f1..b50b5f2, 1 fix round, review clean). Deferred minor: a second SIGINT during slow init should force-exit.
- 最終複審：search_vector 的 WITH ... AS MATERIALIZED 需要 SQLite 3.35 以上，未檢查也未記載
- 最終複審：uvicorn 啟動失敗且先前收到兩次訊號時，會以 130 結束而非 4（極窄的時間窗）
