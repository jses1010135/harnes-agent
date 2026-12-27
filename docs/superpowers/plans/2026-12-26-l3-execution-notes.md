# L3 執行紀錄：實作時的裁決與延後項目

來源：subagent-driven-development 帳本（2026-12-27）。這些裁決修正或補充了 2026-12-26-l3-agent-knowledge.md；規格書為 repo 根目錄的 2026-12-21-system-spec.md（v3.1）。L3 最終狀態：595 passed、5 skipped（PostgreSQL 測試，需 L3_TEST_PG_DSN），commits 91103b5..8c2c77a。

## 帳本原文

Spec: 2026-12-21-system-spec.md (v3.1). L4 interfaces verified against the implemented ctxstore (all 63 methods the plan consumes exist; signatures checked: save_message, list_messages, get_neighbors, save_ast, update_file_status, register_external_file, detect_changes, delete_items, fail_job, client embedding_dim check, AsyncBatchBuilder.__aexit__). fastmcp 4.2.11, tree-sitter 0.27.0, tree-sitter-python 0.25.0 on PyPI.

## Pre-flight scan
| Rows | Produces vs consumes / self-check | Finding |
|---|---|---|
| T1 self | test builds StorageNotFoundError("NOT_FOUND","x") but coded errors take (message, op_index) | Ruling L1 |
| T1 ↔ T4/T10/T11 | `l4` fixture stop()/start() used mid-test | Ruling L2 |
| T1 ↔ all | `call`, `ctx`, `cfg` fixtures; Ctx.db filled in T9 | consistent (T9 adds to cfg/ctx) |
| T2 self | wrapper signature from params model; tests check default 10 and JSON error | consistent |
| T3 self | bad base64 with unknown run must be INVALID_ARGUMENT → validation before any L4 call | consistent (param model validates base64) |
| T3 ↔ L4 | commit_run_state/get_run unknown → StorageNotFoundError | verified in state.py |
| T3 ↔ T4 | memory_write (save_message/save_fact) feeds memory_context (list_messages + get_facts) | consistent |
| T4 self | test_search_hybrid_and_scope scope → L4 uri_prefix (FR2 fixed in SQL) | consistent |
| T5 ↔ T6 | sources.py + HANDLERS (worker.py created in T5) used by T6, T10 | Ruling L3 |
| T5 self | handle_index_docs: detect_changes vs registration order (same trap as code) | Ruling L4 |
| T5/T6 ↔ L4 | delete_items(uri_prefix) is a prefix match: "doc://c/a.md" also hits "doc://c/a.md.bak" | Ruling L5 |
| T5/T6 ↔ L4 | save_file/save_json/delete_file/claim_job not batchable (R7) | Ruling L6 |
| T6 self | index_file batch ≤ 400 ops; detect-before-register (plan amendment 2026-12-27) | amendment binds |
| T6 ↔ T7/T8 | item uris, edges rel names (contains/imports/calls), file_id on items | consistent |
| T8 ↔ L4 | batch of record_code_edit, save_ast, enqueue_job; AsyncBatchBuilder exported | consistent |
| T9 ↔ T4 | db_read_l2 registered by T9, read() dispatches by module | consistent |
| T10 self | skip_backoff needs to move run_after, but L3 may not write SQL and L4 has no method | Ruling L7 |
| T11 self | dim=999 → client StorageVersionError → exit 2 | verified (client checks embedding_dim) |
| T11 ↔ T2/T3/T9 | build_app, build_registry, make_adapters | consistent |

Rulings:
- Ruling L1: tests construct coded L4 errors with the message only, e.g. StorageNotFoundError("x"), StorageUnavailableError("x") — the plan's two-argument form puts "x" into op_index — cost if wrong: none (test-only).
- Ruling L2: the `l4` fixture is function-scoped; stop() shuts the uvicorn server but keeps root and port; start() serves the same root on the same port again — cost if wrong: restart tests flaky if the port is taken in between (retry bind a few times).
- Ruling L3: Task 5 creates agentknow/worker.py holding only HANDLERS (and a run_jobs helper in conftest that runs HANDLERS until the queue is empty); Task 10 adds run_worker/main to the same file — cost if wrong: none.
- Ruling L4: handle_index_docs uses the same order as the code amendment: detect_changes(collection, current_paths) → register_external_file for added/modified → enqueue index_doc; also enqueue list_files(status="pending") files; deleted → delete items + delete_file — cost if wrong: new docs never indexed.
- Ruling L5: when removing one file's items, L3 deletes with prefixes that cannot hit a sibling: the file item's own fragments `uri + "#"` and the file item itself via a prefix that equals the uri only if no other item shares it — implementers must test a sibling-name case (a.md and a.md.bak) — cost if wrong: deleting one file removes another's items.
- Ruling L6: L3 never puts save_file, save_json, delete_file or claim_job inside batch() (L4 R7 refuses them) — call them before/after the batch — cost if wrong: batch rejected with INVALID_ARGUMENT.
- Ruling L7: Task 10's run_until_idle waits for real backoff (L4 fail_job: 2 s then 4 s) instead of moving run_after; the test is allowed ~10 s — cost if wrong: one slow test.
Task 1 impl: 91103b5..2cb3c0b (46 tests).
- Ruling L8: embedder failures (Ollama unreachable/HTTP error/wrong dim) → ToolError SOURCE_UNAVAILABLE, hint "請確認 Ollama 已啟動且 model 為 bge-m3" — a dependency being down is not an L3 bug — cost if wrong: none. Folded into Task 2 extras.
- Ruling L9: fit_list always keeps at least the first item (truncated=True if more remain) so a cursor always advances — cost if wrong: one response may exceed max_tokens by one item. Folded into Task 2 extras.
- Ruling L10: accept the implementer's D3 extension (VERSION_MISMATCH/INIT_FAILED → SOURCE_UNAVAILABLE; unknown L4 code → INTERNAL).
Task 1: complete (commits 91103b5..2cb3c0b, review clean). Owed: entry points (server/worker/CLI, Tasks 10–11) configure INFO logging.
Task 2 impl: 2cb3c0b..6880849 (fb84bf4 A1–A6, 6880849 adapter). 82 tests.
- Ruling L11: generic tools (search, read, browse, index_status, memory_context, index_refresh, source_remove) use module "core", which is always enabled and cannot be switched off; code_add_repo → "code", docs_add → "docs", db_query → "db", memory_* → "memory", state_* → "state". A5's allowlist gains "core". — cost if wrong: none. Folded into Task 3 extras.
- Ruling L12: accept adapter deviations: a Tool subclass carrying the params JSON schema (so validation happens in run_tool and returns INVALID_ARGUMENT JSON), unknown argument names rejected as INVALID_ARGUMENT, host_origin_protection on — cost if wrong: strict clients sending extra fields get an error instead of silent ignore.
Task 2: complete (commits 2cb3c0b..6880849, review clean). Owed to L2 plan: smoke test listing/calling L3 tools through langchain-mcp-adapters.
Task 3 impl: 6880849..aed529a (c4d15e3 B1–B3, 14aba3f test fix, aed529a state tools). 136 tests.
- Ruling L13: state_* tools and memory_list return no budget truncation — checkpoints/events are machine data that truncation would corrupt; size is bounded by their limit parameters — cost if wrong: very large responses to L2.
- Ruling L14: memory_write(kind="fact") drops metadata (L4 save_fact has no metadata column) — owed to L2 plan: user instructions are written with kind="event" and metadata.source="user", never as facts.
- Ruling L15: state_events_read on an unknown run returns NOT_FOUND (check get_run first) — consistent with state_run_get. Folded into Task 4 extras, with a lone-surrogate test.
Task 3: complete (commits 6880849..aed529a, review clean).
Task 4 impl: aed529a..5de82b3 (8f1906b C1–C5, 5de82b3 generic tools). 189 tests.
- Ruling L16: accept browse(uri=None, cursor=None) (spec lists browse(uri?) but returns next_cursor — the cursor argument is needed to use it; an additive optional arg), search limit 1..100, memory_write(kind="fact") keeps non-empty scope (L4 save_fact refuses ""), index_status carries truncated — cost if wrong: one extra optional argument L2 can ignore.
- Contracts for later tasks (from Task 4): code item span = {start_line, end_line} 1-based inclusive; top-level source items parent_uri None, children parent_uri set; Task 9 registers generic.L2_READERS["db"] = async (ctx, item) -> str; sources JSON = {repos:[{name,...}], docs:[{collection,...}]}.
Task 4: complete (commits aed529a..5de82b3, review clean). Deferred minor: memory_context reads all user messages of the session each call (L4 lists oldest first only; L4 order="desc" would fix).
- Contracts added: Task 6 stores span 1-based (tree-sitter rows +1; AST stays 0-based); register_external_file collection = repo name (code) / collection name (docs); top-level items (repo, doc collection, db source) and facts have parent_uri None; Task 9 ping() returns bool and never raises.
Task 5 impl: 5de82b3..880e92e (6586e77 E1–E6, 880e92e sources+docs). 236 tests.
- Ruling L17: when a prefix delete would hit a sibling, the item is overwritten as kind "removed" (tombstone) instead — accepted only if tombstones are invisible to search, browse, read, code_overview and index_status (reviewer checks); Task 6 reuses sources.delete_node — cost if wrong: dead entries in results.
- Ruling L18: a document that fails to parse fails its job and keeps its previous sections (stale but consistent) — cost if wrong: outdated content until fixed. Deferred minor: source_remove does not coordinate with a running job for that source (a job finishing after removal can re-create items).
- Contract: Task 6 filters detect_changes/list_files by category "code".
Task 5 review: Needs fixes (round 1 sent): tombstone keeps own chunks (Important); multi-batch doc keeps old sections; pending re-queue test; narrow raises. Deferred minors: tombstones never cleaned up; markdown CommonMark edge cases (bare '#', indented fences); code_add_repo default languages ['python'] (accepted under D8).
Task 5: complete (commits 5de82b3..e01a898, 1 fix round, review clean). Deferred minor: a mid-batch failure on a large doc can show a mix of new and old sections until the job is retried.
Task 6 impl: e01a898..31b8850. 270 tests.
- Ruling L19: accept modules/indexing.py (shared scan/batch helpers moved from docs), ParsedFile extra keys imported_names/doc, symbol tombstones for prefix-sibling symbol URIs, folder items only for folders with parsable files, unsupported files without items, per-node chunking without duplicated lines — cost if wrong: in the rare a.py / a.py.py case a removed import's edge lingers until the file is deleted (deferred minor).
Task 6: complete (commits e01a898..31b8850, review clean). Owed to Task 7: code_overview hides tombstones (kind "removed"). Owed to Task 8: symbol start_byte/end_byte are raw tree-sitter offsets (include a UTF-8 BOM).
Task 7 impl: 31b8850..43c0d4f (096daf7 G1–G6, 43c0d4f tools). 296 tests.
- Ruling L20: code_symbol relations "imports" for a symbol = the imports out-edges of its containing file (Task 6 writes imports on files only; an always-empty list is useless) — cost if wrong: agents see file-level imports under a symbol. Folded into Task 8 extras. references/inherits stay empty until something writes those edges (deferred: no references/inherits extraction in this version).
Task 7: complete (commits 31b8850..43c0d4f, review clean).
- Ruling L21: keep the file's own chunks in the final index_file batch (consistency over batch size) — cost if wrong: a huge module-level file plus AST could exceed L4's 32 MB body and fail every retry (deferred minor).
Task 8 impl: 43c0d4f..3009d2c (c18105e H1–H5, 3009d2c code_edit). 363 tests. Pre-review rulings sent to the implementer:
- Ruling L22: code_edit reindex dedupe_key index_file:{file_id}:{after_hash} — deviates from D15's f"{kind}:{主鍵}" so a running job on old bytes cannot swallow the reindex — cost if wrong: occasional duplicate reindex of identical content.
- Ruling L23: on an outcome-unknown batch error, code_edit checks get_code_edit(edit_id) before restoring; record present → edit stands — cost if wrong: one extra read on failures.
- Ruling L24: mark_code_edit_undone inside the undo batch (atomic with save_ast/enqueue_job).
- Ruling L25: rename by identifier name (D17) accepted; limitation documented in the tool description — cost if wrong: unrelated same-named identifiers in importing files are renamed (dry_run shows it).
- Ruling L26: inapplicable arguments → INVALID_ARGUMENT; not-yet-indexed file → NOT_FOUND; L4 records carry before_content + hashes only.
Task 8 rulings applied: c5552d0. 373 tests.
- Ruling L27: if L4 is unreachable even for the L23 outcome check, restore the files and return SOURCE_UNAVAILABLE (the global constraint's default) — cost if wrong: a dead 'applied' record whose undo gets CONFLICT (safe).
Task 8 review: Needs fixes (round 1 sent): cancel during L23 check skips restore; empty blocks pass tree-sitter. Deferred minors: new code not converted to tab indentation (mixed indent in tab files; multi-line string literals in new_code re-indented); \r-only line endings treated as one line. Owed to Task 11: the server's ctx factory must reuse one long-lived AsyncStorageClient (code_edit's per-storage lock relies on it).
Task 8 re-review round 1: fixes 1–5 addressed; new Important from fix 3 (CRLF one-liner comment gets stray \r) → round 2 sent (+ RecursionError, clearer message when the current file already fails compile).
Task 8: complete (commits 43c0d4f..d713dff, 2 fix rounds, review clean). 387 tests.
Task 9 impl: d713dff..c3b08b6. 436 passed + 4 PG-skipped (440 with L3_TEST_PG_DSN).
- Ruling L28: refused db statements → READONLY_VIOLATION (D11/Review Focus 4 win over my dispatch's INVALID_ARGUMENT); EXPLAIN/SHOW allowed per D11.
- Ruling L29: removed tables/columns are deleted (not tombstoned) — a db re-introspection rewrites the whole source, so deletion is invisible too (L17's aim) — cost if wrong: none expected; review checks edges/chunks go with them.
- Ruling L30: PostgreSQL read-only transactions don't stop side-effect functions; the unprivileged read-only account (D11) is a deployment requirement → owed to L3 README/Task 11 docs.
- Owed to Task 10/11: worker and server build Ctx with db=make_adapters(cfg).
- Deferred: a db removed from server.yaml keeps its items until source_remove; schemas > 199 tables span batches (failed later batch leaves tables missing until retry).
Task 9 review: Needs fixes (round 1 sent): dialect-blind SQL gate bypass on SQLite; unbounded cell size. Note: task-brief output carries no amendment section (it is only at the plan's end); the amendment rules were in the dispatch.
Task 9 fix round 1: 341fbe6 (471 with PG). Deferred: memory bound is per value (a wide row of ~1 MB values, or ~10 large PG rows, is held before cutting); SQLite printf() past the length limit returns NULL silently.
Task 9: complete (commits d713dff..341fbe6, 1 fix round, review clean). Minors folded into Task 10 extras (J1–J3).
Task 10 impl: 341fbe6..695d3c9 (065f0e4 J1–J3, 695d3c9 worker). 519 tests with PG. Controller ran test_worker.py 3× serially: 25 passed each.
- Ruling L31: a StorageVersionError at any time (not only startup) makes the worker exit 2 — a mismatched L4 means this worker's code is stale; retrying forever hides it — cost if wrong: a supervisor restart loop during a rolling upgrade. Folded into Task 10 fix round / Task 11 extras.
- Deferred: the 540 s job timeout cannot interrupt synchronous parsing on the event loop.
Task 10 review: Needs fixes (round 1 sent): L31 unmet (version mismatch after startup retried forever); minors: L4Server join timeout, unbounded readline, handler-raised CancelledError, no DSN test.
Task 10 fix round 1: 06ae983 (528 with PG). Deferred: an L4 swapped between two successful polls (no failed call) is not re-checked until a call fails.
Task 10: complete (commits 341fbe6..06ae983, 1 fix round, review clean). Minors folded into Task 11 extras (K1–K2).
Task 11 impl: 06ae983..73d46fe (390ba3b K1–K2, 73d46fe server/CLI/README/e2e). 554 passed + 5 PG-skipped. Smoke test: first hit code://demo/billing.py#compute_invoice_total; all three exited 0 on SIGTERM.
- Ruling L32: the server uses uvicorn.Server.serve() (one loop, one client for the startup health check and serving) instead of the brief's uvicorn.run — cost if wrong: none expected.
- Ruling L33: a running server does not exit on a later L4 version change (tools answer SOURCE_UNAVAILABLE); L31 is worker-only — cost if wrong: agents see unavailability instead of a crash; recorded as deferred.
Task 11: complete (commits 06ae983..73d46fe, review clean). Minors carried to the final fix wave: startup signals before serve(); CLI Ctrl+C → 130; BrokenPipe in CLI; non-JSON error labelled NOT_FOUND; README note for localhost/::1; server second-signal test; long line worker.py:556.
Final review (91103b5..73d46fe, Opus): With fixes — 4 Important, 8 Minor. Spec is at repo root 2026-12-21-system-spec.md.
- Ruling L34: fix wave covers Important 1–4, CLI Ctrl+C/BrokenPipe/INTERNAL label, server startup signals, minors 6 (diff within budget), 8 (db ping without L4), 9 (search falls back to full-text when the embedder is down, flagged in the result), 10 (validate repo/docs names). Deferred: 5 (source_remove vs running job), 7 (failed-job listing owed to L4), 11 (sync parse on the loop), 12 (source_remove timeout on huge repos; retry safe).
- Correction: the earlier deferred note "a db removed from server.yaml keeps its items until source_remove" was wrong — source_remove answered NOT_FOUND; Important 3 fixes it.
Final fix wave: 73d46fe..8c2c77a (9 commits). 595 passed + 5 PG-skipped; smoke test incl. configured repo, inherits, dry_run→expected_hash apply.
- Ruling L35: dropped sources are removed via source_remove on their root URI (code://old, doc://old, db://old), never automatically at worker start — a wrong server.yaml can't delete an index — cost if wrong: an operator must clean up by hand.
- Ruling L36: search results gain a `degraded` key (null or "embedder unavailable: full-text results only"), not in the spec's table — cost if wrong: L2 sees one extra field.
- Deferred: introspect_db re-reads every configured database's schema at each worker start; a dropped source whose top-level item was never written keeps its registered files.
Final fix wave re-review: all 10 addressed, no new Critical/Important. L3 complete.
- Deferred (residual): worker on_ready retries a permanent queue_configured failure forever; stop not re-checked after on_ready before the first claim; inherits from a sibling nested class unresolved; expected_hash guards only the primary file of a multi-file rename; README long line; tool-added repo may take a configured db's name; `degraded` not counted in fit_list; truncated code_edit diff cannot be fetched whole.
