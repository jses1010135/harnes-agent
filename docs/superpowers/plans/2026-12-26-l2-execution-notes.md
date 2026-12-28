# L2 執行紀錄：實作時的裁決與延後項目

來源：subagent-driven-development 帳本（2026-12-28）。這些裁決修正或補充了 2026-12-26-l2-agent-loop.md；規格書為 repo 根目錄的 2026-12-21-system-spec.md（v3.1）。L2 最終狀態：1269 passed，接真的 L3 與 L4 的整合測試 54 passed，commits f363092..HEAD。

## 尚未驗證

這裡沒有 Claude 憑證，以下都只對假的 Claude 測過，正式使用前要做一次 `l2/README.md` 的手動冒煙測試：

- 用真的 Claude 執行需要 `code_edit` 的任務：核准請求、核准後檔案改變。
- 計畫、重新規劃、Router、評分與反思的輸出格式是否被 API 接受。
- 提示快取與對話壓縮、`fallbacks` 一起使用。
- 固定的工具清單與系統提示是否真的避免 thinking block 的 400，以及 `drop_block` 重試。

## 延後項目（整體審查後仍開放）

- 停止時取消進行中的 LLM 呼叫（P45）；連線完全中斷時，停止最多晚約 6 分鐘。
- L3 的 `state_run_list` 沒有筆數或欄位限制，單一 session 有上萬個 run 時很慢。
- 從 plan_execute 換成別的 loop 時，只帶上最後的答案。
- `end_turn` 但沒有文字的回答會是 completed、結果為空。
- 工具伺服器沒有回應時，每個 run 或子 agent 開始前最多多等 15 秒。
- thinking 前綴 400 之後，同一段對話的每次請求都先付一次被拒絕的請求。
- 剛用掉的核准若遇到當機，紀錄可能寫成 void；子 agent 的結束事件被 L3 連續拒絕時不會補上（P39）。
- `meta.title_provisional` 沒有寫在 README；run 執行中 `session.updated` 的 `updated_at` 會落後。
- 多檔 rename 的 `expected_hash` 只保護主檔案（README 有寫）。
- L2 沒有登入：本機任何程式都能核准（README 有寫）。

## 帳本原文

Spec: 2026-12-21-system-spec.md (repo root, v3.1). L3/L4 implemented (see 2026-12-26-l3-execution-notes.md); real L3 shapes checked: state tools (state.py), memory_context returns {facts:[{uri,scope,statement}], instructions:[str], truncated}, code_edit dry run returns diff/files/base_hashes keyed by repo-relative path. PyPI: langgraph 1.3.6, langgraph-checkpoint 4.4.2, anthropic 2.25.0, sse-starlette 4.0.4, httpx-sse 0.4.3, jsonschema 4.26.0, fastmcp 4.2.11.
Base before Task 1: 3a6c35c (plus the plan amendment commit made at preflight).

## Pre-flight scan
| Rows | Produces vs consumes / self-check | Finding |
|---|---|---|
| T1 self | config defaults/loopback test vs L2Config; Services dataclass filled later | consistent |
| T2 self | contract tests run on memory + fake /state-mcp; fake forwards to InMemory | fake may drift from real L3 schemas → Ruling P2 |
| T2 ↔ L3 | L3StateStore param names/base64 fields vs l3 state.py | Ruling P2 |
| T3 ↔ T2 | EventHub uses events_read/run_get/session_list | consistent |
| T3 ↔ T9/D9 | child-run subscription filters root stream | consistent (T10 produces child events) |
| T4 self | test asserts k["fallbacks"], k["betas"], context_management passed to beta.messages.stream | SDK may not accept them as kwargs → Ruling P3 |
| T4 ↔ T6/T9/T11 | FakeTurn json/compacted/usage keys used by later tests (compacted in T12 test not in FakeTurn list) | Ruling P4 |
| T5 self | fake_mcp tools; needs_approval; truncation | consistent |
| T5 ↔ T8 | fake_mcp.calls("code_edit") counted 0 before approval, but spec §2.2 has L2 dry-run first | Ruling P1 |
| T6 self | auto_title in background consumes FakeLLM/gated turns, racing the agent's calls (scripts put the title turn last) | Ruling P5 |
| T6 ↔ T7 | gated_llm, slow_llm, full_semaphore helpers defined in T6 conftest | consistent |
| T7 self | edit text appended to last user message (tool_result message) as a text block | Ruling P6 |
| T7 ↔ T8 | stop during awaiting_approval voids approvals | consistent |
| T8 self | approve node interrupt per call; restart test resumes and re-asks | consistent with D10/D16 |
| T8 ↔ spec §2.2 | L2 must dry-run first and send expected_hash | Ruling P1 |
| T9 ↔ T4 | route/planner/replan use output_schema (no tools) | consistent |
| T10 ↔ T8 | child tools exclude approval tools; spawn hidden from child | consistent |
| T11 ↔ T6 | LoopRegistry.register args_model; 422 on graph_args | consistent |
| T12 ↔ L3 | memory_context shape {facts, instructions} matches real L3 (+truncated) | consistent |
| T13 ↔ L3/L4 | integration starts real L4/L3; amendment adds /mcp 9-tool listing | consistent |

Rulings:
- Ruling P1: spec §2.2 binds over D10's plain interrupt: for an approval-required code_edit(dry_run=false) the approve node first calls code_edit with dry_run=true (side-effect free), puts diff/files/base_hashes into approval.requested data.preview (args stay complete), and on approve the tools node calls dry_run=false adding expected_hash=base_hashes[path of uri] when the model gave none; a failing dry run skips approval and returns the error as the tool result. Tests count only dry_run=false calls (fake_mcp.calls(tool, dry_run=False) or an equivalent helper); the dry run is not re-run on approve — cost if wrong: one extra MCP call per edit.
- Ruling P2: L3StateStore and the Task 2 fake /state-mcp use the real L3 tool names and parameter names (l3/src/agentknow/modules/state.py, memory.py), base64 fields as there; Task 13's integration suite runs the same StateStore contract tests against the real L3 — cost if wrong: none.
- Ruling P3: Task 4 inspects the installed anthropic SDK; parameters the beta stream call does not accept as keyword arguments are passed via extra_body, and test_anthropic_request_shape asserts them where they actually go (kwargs or extra_body) — the plan's intent (values) is binding, the transport is not — cost if wrong: none.
- Ruling P4: FakeTurn also accepts compacted: bool (Task 12's test uses it) and returns it in LLMResponse.compacted.
- Ruling P5: auto_title (D14) runs once, in the background, after the session's first root run reaches completed (not at creation), only while title_source="auto"; any failure (LLM error, FakeLLM script exhausted) is logged and ignored; Services.shutdown cancels it — deterministic tests (title turn is last in every script) — cost if wrong: a session whose first run never completes keeps "新對話" until a later run completes.
- Ruling P6: user text added mid-run (edit, resume edit_prompt) after a tools step is appended as a text block to that same user message (after the tool_result blocks), since consecutive user messages are not allowed; otherwise as a new user message — cost if wrong: none.
Task 1 dispatched at base f363092.
Task 1 impl: f363092..7c6faa2. 23 tests.
- Ruling P7: EVENT_TYPES holds the 20 distinct names of spec §3.1's 17 rows (tool.* = 3, subagent.* = 2); "17 種" in the plan means the table rows — cost if wrong: none.
- Ruling P8: EditIn.prompt and ResumeIn.edit_prompt require min_length=1 (an empty edit is meaningless) — folded into Task 2 extras.
- Note: after installing L2, two L3 signal/timing tests failed once and passed on rerun (load-sensitive). Watch at the end; deferred.
Task 1: complete (commits f363092..7c6faa2, review clean). Minors folded into Task 2 extras (A1–A4).
Task 2 impl: 7c6faa2..6c0a4c1 (5bcd7b4 A1–A4, 6c0a4c1 StateStore). 100 tests; contract tests also passed against real L3+L4 (scratch). StateNotFound/StateUnavailable subclass StateError(code, message, hint). tests/fake_state_mcp.py: FakeStateServer.
- Ruling P9: L3's MCP request limit (~4 MiB, the MCP/fastmcp default) is too small for long-run checkpoints; raise L3's request body limit to 24 MiB (under L4's 32 MB JSON body, base64 overhead included) as a small L3 change in Task 6 extras, then L2's _MAX_REQUEST to match — cost if wrong: a very long run still hits TOO_LARGE.
- Ruling P10: StateError("TOO_LARGE") is not retryable: StepCommitter (Task 6) marks the run failed with run.status data.detail "state too large" instead of state_unavailable — cost if wrong: such a run cannot be resumed (it could not have been saved anyway).
- Accepted: l2 declares mcp>=2,<3 (imported directly).
Task 2: complete (commits 7c6faa2..6c0a4c1, review clean). Minors folded into Task 3 extras (B1–B4). Owed to Task 13: commit the real-L3 StateStore contract run (P2).
- Ruling P11: Last-Event-ID that is not a non-negative integer → 400 (not silently 0) — cost if wrong: a client sending junk must reconnect without the header.
Task 3 impl: 6c0a4c1..1ca2795 (c8e3e07 B1–B4, 1ca2795 hub+SSE). 137 tests.
- Ruling P12: a child run's id is stored in the reserved event key data["_run_id"] (L3/L4 events keep only {seq,type,ts,data}); events.to_stored(root, ev) writes it, replay restores ev["run_id"], and the key never reaches SSE clients (reviewer checks) — cost if wrong: a tool result containing "_run_id" in data would be misread.
- Ruling P13: SSE tests use a real loopback uvicorn server (ASGITransport cannot read endless streams).
- Owed to Task 6: evict a run's hub cache once it is terminal and has no subscribers. Deferred minor: a transient fragment queued during a long replay can arrive after that step's final=true text.
Task 3: complete (commits 6c0a4c1..1ca2795, review clean). Minors folded into Task 4 extras (C1–C6).
- Owed to Task 6: GET /sessions items have exactly the shape of the session.updated data (spec §3.1: data is one GET /sessions item) — change both together; all events are committed through events.to_stored() before hub.publish(); hub cache eviction for terminal runs.
Task 4 impl: 1ca2795..02816c0 (85c3a49 C1–C6, 02816c0 LLM). 168 tests. SDK 2.25.0 accepts all D3 fields as kwargs (no extra_body).
- Ruling P14: MCP JSON-RPC error replies (invalid params, method not found) raise StateError(code) — not StateUnavailable — so the committer does not retry them as an outage (Task 5 extras).
- Ruling P15: usage counted toward limits includes discarded (schema_enforcement_failed) responses, and uses usage.iterations totals when the SDK reports them (compaction/fallback) (Task 5 extras). Deferred: resent requests re-stream deltas (UI sees repeated text; final text is correct); a committed-but-unpublished event past the latest published seq appears only after the next publish (only after a crash between commit and publish).
Task 4 review r1: 1 Critical (fallback block from_ alias), 2 Important (truncated tool input repaired silently; early EOF returned as success). Fix round 1 dispatched (resume implementer).
Task 4: minor (deferred → Task 5 extras D-list): except ValueError too broad; failed compaction (content null) sets compacted; output_schema + max_tokens hides truncation as "not JSON"; "API error 200" for mid-stream errors; tests lack real-SDK text/compaction delta round trip.
Owed to Task 5/6 (from review ⚠️): run tools only when stop_reason == "tool_use"; a max_tokens turn with a partial tool_use block must get handling in history (tool_result error or drop per guide); blocks before a turn's final fallback block that the SDK says to omit are omitted and their tool_use never executed (read the SDK's beta_fallback_block_param.py docstring).
Task 4: fix round 1/5 (3 addressed, 0 open; commits 02816c0..cce2de3)
Task 4: complete (commits 1ca2795..cce2de3, review clean after 1 fix round). Minors folded into Task 5 extras (E1–E7).
- Ruling P16: the gateway enforces L3's hidden set {memory_write, memory_list, state_*} and approval set {code_edit} even if config lists less (approval lifted only by trusted: true; hiding never lifted) — cost if wrong: an operator cannot expose memory_write to the agent without a code change.
Task 5 impl: cce2de3..f97dc0f (3a359c4 E1–E7, f97dc0f gateway). 200 tests. Added mcp/connection.py (shared connection handling; accepted).
- Ruling P17 (amends P16): on the l3 server code_edit approval is never lifted, trusted: true included (spec §2.2 requires approval for writes); trusted lifts approval only for other servers' tools — cost if wrong: no way to auto-approve edits.
- Ruling P18: L3 tool errors use the brief's text format `錯誤 {code}: {message}（{hint}）` with the parsed JSON in ToolResult.error (brief wins over my dispatch).
- Ruling P19: the dry_run=true approval exemption (D10) applies only to l3's code_edit (whose dry run is known side-effect free), not to any untrusted server's tool that declares dry_run — Task 6 extras.
- Owed to Task 12: context.compacted data.after must be the context size (last iteration's input tokens), not the summed usage (E2 sums iterations for billing/limits).
Task 5 review r1: 2 Important (no rediscovery of a server down at startup; L3 hidden set keyed on the name "l3"). Fix round 1 dispatched (resume implementer), with P19 and three cheap minors.
- Ruling P20: L3's hidden set and code_edit approval rule apply to every configured server regardless of its name (an alias of L3 must not expose them) — cost if wrong: a third-party server's own tool named memory_write/state_* cannot be used.
Task 5: minor (deferred): fnmatchcase also interprets ? and [..] (doc says trailing *); a hung connection (every call times out) is never replaced (note for Task 13); discarded-response usage lost when LLMError is finally raised (LLMError could carry usage).
- Ruling P21 (refines P19/P20): the dry_run exemption holds only for code_edit on l3 or a trusted server; an untrusted alias's code_edit needs approval even with dry_run (stricter) — accepted. Task 8 previews by dry run only when the tool's approval mode is "unless_dry_run".
- Owed to Task 6: the agent node awaits gateway.refresh() before reading tools() each step (tools() is sync and only starts background rediscovery).
Task 5: fix round 1/5 (2 addressed + P19 + 3 minors, 1 open — call_raw marks never-listed server up; commits f97dc0f..0d58a69). Owed to Task 6: tools() must be called from async code (it may create_task). Round 2 dispatched.
Task 5: fix round 2/5 (1 addressed + 1 minor, 0 open; commits 0d58a69..51fc11e)
Task 5: complete (commits cce2de3..51fc11e, review clean after 2 fix rounds). Task 5: minor (deferred → Task 6 extras F5): connect() ignores unexpected _discover task exceptions.
- Ruling P22: a turn that stopped with max_tokens (or another non-tool_use reason) holding tool_use blocks is appended, each tool_use gets an is_error tool_result "工具呼叫未完成（輸出被截斷）" without executing, and the loop continues as a step — cost if wrong: one wasted step. Task 6 dispatched on Opus at base 51fc11e.
Task 6 impl: 51fc11e..d73306b (4828265 F1/F5, d73306b loop). Implementer hit the usage limit after committing and writing its report (no hand-back). Controller re-ran l2: 255 passed; tree clean. Review dispatched 2026-12-27 16:50 UTC.
Owed: T7 LLM errors → paused/llm_error (D4), reset state["final"]; T8 new approval_id after a void, dry-run preview (P1), services_factory is sync; T10/11 checkpointer refuses checkpoint_ns != "".
Task 6 review r1: 5 Important (outage during final commit; probe stops after second outage; refused kept commit only logged; cached chunk counted as step; P5 title tied to oldest run). Tools never lost/re-run in crash probes; approval guard, history, commit-before-publish hold. Fix round 1 dispatched with minors 6, 7.
Task 6: minor (deferred → final review / user): tool.started and progress are stored+published only when the tools node ends (plan-mandated D7/D8), so a slow tool shows nothing live; a text-only turn cut by max_tokens reads as a normal completed answer; per-session locks never pruned; conftest imports private _from_stored.
Owed to Task 7: resume with no checkpoint yet (crash during the first LLM call) → astream(None) raises EmptyInputError; fall back to _first_input(record["prompt"]). Owed to Task 13: check 24 MiB L3 limit against real L4 body limit. Known limit: a crash partway through a multi-call tools node re-runs that turn's finished calls (node = commit unit).
Task 6 fix r1 implemented: d73306b..69bdffd, 268 tests. Re-review dispatched.
- Ruling P23: a kept commit that fails 3 times with an unexpected (non-StateError) error counts as refused → that run fails — cost if wrong: one run lost to a transient bug instead of L2 refusing runs forever.
Owed to Task 7: a resume first commits `running` (as _drive does). Owed to Task 10: committer recovery looks runs up by the commit's run_id; child runs commit under two ids → extend.
- Ruling P24: task-7-decisions.md 1–13 bind Task 7 (gaps in D4/D11/D13/D16: resume without a checkpoint, edits racing the final answer, unexecuted tool_use blocks closed with is_error results) — cost if wrong: behaviour of rare stop/edit races.
Task 6: fix round 1/5 (7 addressed, 0 open; commits d73306b..69bdffd)
Task 6: complete (commits 51fc11e..69bdffd, review clean after 1 fix round). Two minors → Task 7 decision 14.
Task 7 dispatched (Opus) at base 69bdffd.
Task 7 impl: 69bdffd..7670a8d (4c38c1a item 14, 7670a8d control). 331 tests. Review dispatched.
- Ruling P25: edit while `pausing` after a stop overrides the stop (the brief allows edit in pausing; new text = wish to continue) — cost if wrong: user must press stop again.
- Ruling P26: when the tools node may have been interrupted by a crash, the closing tool_result says the outcome is unknown ("伺服器中斷，工具可能已執行，請先確認結果"), not "未執行" (Task 8 extras) — telling the model a side effect did not happen when it may have is worse.
Owed to Task 8: new approval_id after a void, Command(resume=...) into _stream. Owed to Task 10: stop/abort/thread_delete for child runs. manager.py is 810 lines (final review: consider split).
Task 7: complete (commits 69bdffd..7670a8d, review clean; 719 random seeds, 0 violations). Minors → Task 8 A2–A4.
- Ruling P27: a stop/edit/restart voids approvals already given but not yet used, too; resume asks again (spec's approval intent over D10's "pending only") — cost if wrong: the user approves the same edit twice after a stop.
- Ruling P28: approvals of a turn are collected and sent to the graph once, bound to a round (task-8-decisions B1/B2), because persisted __resume__ writes let an unapproved code_edit run (reproduced in review).
Task 8 dispatched (Opus) at base 7670a8d.
Task 8 impl: 7670a8d..7930399 (929c14b part A, 7930399 approvals). 373 tests; 1000-seed probe clean. Round held only in memory (runs/approvals.py, accepted new file). Review dispatched.
Accepted: a stop during approved edits lets the current one finish; unstarted ones error 「核准已作廢，工具未執行」. Owed: T9–11 one approval-asking node at a time; T10 refuse approval tools named by a child's model; T13 real code_edit preview.
- Ruling P29: plan_execute and built-in graphs reuse react's nodes flat in the parent graph instead of nested subgraphs (per-node commits, approvals and control keep working) — cost if wrong: graph code less modular. Details task-9-decisions.md.
- Ruling P30: the router runs inside the run (not in POST), stored with loop.selected — cost if wrong: loop is unknown in the 201 response.
Task 8 review r1: 0 Critical; 2 Important (approval without preview when L3 is unlisted; edit sent after an accepted stop during relisting). No way found to run an unapproved call. Fix round 1 dispatched with 3 minors.
- Ruling P31: approved calls not yet begun when a stop lands in the tools node get 「核准已作廢，工具未執行」 and are not asked again (keeps the results already obtained; the model may repeat them) — cost if wrong: the model must re-propose the edit.
Task 8 fix r1 implemented: 7930399..743441d, 386 tests. Re-review dispatched. Owed T10: test that a child's call to an approval tool gets NOT_FOUND.
Task 8: fix round 1/5 (5 addressed, 0 open; commits 7930399..743441d)
Task 8: complete (commits 7670a8d..743441d, review clean after 1 fix round). One minor → Task 9 decision 0.
Task 9 dispatched (Opus) at base 743441d.
- Ruling P32 (T10): on parent stop/edit/restart a child is aborted, not paused; the model may spawn again — cost if wrong: the child's work is lost on a stop.
- Ruling P33 (T12): the system prompt (with memory context) is frozen per thread — cost if wrong: memories added mid-run are seen only by the next run.
Decisions for Tasks 10–13 written: task-N-decisions.md.
Task 9 impl: 743441d..4fe6286 (307d872 item 0, 4fe6286 router+plan). 514 tests, 600-seed probe clean. Review dispatched. Accepted: loop null until routed; invalid plans re-asked twice then llm_error; graph_args without a named loop → 422; new loop/structured.py.
- Ruling P34: if an edit is pending and replan returns done=false with no plan and nothing remains, the edit text becomes the next step (an accepted edit must reach the agent) — amends task-9 decision 3; Task 10 carry-over unless a fix round comes first.
Deferred: loop switch from plan_execute hands over only the last answer; tokens of a call ending in LLMError uncounted; manager.py 1008 lines → split candidate at final review.
Task 9 review r1: 1 Important (graph_args skipped when resuming an unrouted run with a named graph). Fix round 1 dispatched with P34, P35 and a pure split of runs/manager.py.
- Ruling P35: a failed Router on resume(loop="auto") keeps the run's current loop (amends decision 9) — cost if wrong: the user retries to switch.
Accepted: P34 done here, so task-10 decision 0 is void. Owed T13/manual: one real structured call to check PLAN/REPLAN/Router schemas if credentials exist. Deferred: replan prompt unbounded for very high step limits.
Task 9 fix r1 implemented: 4fe6286..5b4796d (8e3a5b2 fixes, 5b4796d split into run/commits/threads/driver/manager). 523 tests. P34 reading accepted: an edit already seen in a step's conversation is not made a step again. Re-review dispatched.
Task 9: fix round 1/5 (4 addressed, 0 open; commits 4fe6286..5b4796d)
Task 9: complete (commits 743441d..5b4796d, review clean after 1 fix round).
Task 10 dispatched (Opus) at base 5b4796d.
Task 10 impl: 5b4796d..c34df5a (runs/children.py, loop/subagent.py). 602 tests; 5,700 probe seeds clean. Review dispatched.
- Ruling P36: recover() also writes the missing root-stream events of an aborted child (its run.status aborted and subagent.finished), so clients and child streams see the end (fix round or Task 11 carry-over) — cost if wrong: two extra events after a restart.
Accepted: child stream ends when the child ends while root streams stay open (note for L1: check run_id; close on the child's last run.status); children emit no run.result; a child stopped on its final answer is aborted.
Known limit (tell the user): after a crash during a child, earlier finished tool calls of that same turn run again on resume; approval-needing ones are asked again first.
Task 10 review r1: security holds (no way for a child to reach an approval/hidden/spawn tool). 1 Important (outage in a child → applied edit described as not executed). P36 widened to children whose end commit was lost. Fix round 1 dispatched with 4 minors.
Task 10 fix r1 implemented: c34df5a..e48081d, 632 tests. Re-review dispatched. Real-Claude smoke test: no credentials here (api.anthropic.com reachable); asked the user.
Task 10: fix round 1/5 (6 addressed, 0 open; commits c34df5a..e48081d)
Task 10: complete (commits 5b4796d..e48081d, review clean after 1 fix round). 3 new minors → Task 11 decision 0.
Task 11 dispatched (Opus) at base e48081d.
Owed T13: run a child against the real stack, including run_create with status aborted.
Task 11 impl: e48081d..d834047 (7314d2c item 0, d834047 graphs). 909 tests; 800-seed probe clean. Review dispatched.
- Ruling P37: the scores schema sent to the model uses short ASCII keys (c1, c2, …) with the criterion text in `description`/prompt; L2 maps them back, so stored state and evaluation events keep the brief's shape keyed by criterion — the API restricts property names in tool schemas and may here too — cost if wrong: a small mapping. To do in the fix round / next carry-over.
- Ruling P38: resuming with another, valid loop named must not fail because the OLD loop's stored graph_args are invalid; switch normally. Only a resume that keeps the bad loop fails — cost if wrong: small. Same.
Accepted: fresh max_rounds after an edit that follows a finished check; resume into a graph → 422 (no graph_args on resume; tell the user).
Task 11 review: approved, no Critical/Important. Fix round 1 dispatched: P37, P38 and 6 minors (task-11-findings-r1.md).
Task 11 fix r1 implemented: d834047..7908b68, 952 tests, 800-seed graph probe clean. Pre-existing (Task 10): child record aborted while root log says running when the store refuses the child's end more than once (1–3 in 16k children); reviewer asked to assess. Re-review dispatched.
Task 11: fix round 1/5 (7 addressed, 0 open; commits d834047..7908b68)
Task 11: complete (commits e48081d..7908b68, review clean after 1 fix round).
- Ruling P39: a child end refused by the store ≥2–3 times stays missing from the root log; no code change, clients follow the rule in the README; revisit at final review — cost if wrong: a finished sub-agent shown as working in a log view after repeated store refusals.
Task 12 dispatched (Opus) at base 7908b68.
Task 12 implementer cut off by the usage limit (only decision 0 half done, uncommitted); resumed 2026-12-28 05:03 UTC, same agent.
Task 12 impl: 7908b68..02be8f0 (6351506 item 0, 02be8f0 memory/compaction/summaries). 1024 tests. Review dispatched. Concerns for the reviewer: recover() lists every completed run; a recovery commit refused by the store leaves a root unrecovered until the next request.
Task 12 review r1: 1 Important (unbounded listing of completed runs in recover()). Fix round 1 dispatched with 6 minors (task-12-findings-r1.md).
- Ruling P40: only the 50 most recently updated sessions are searched for unwritten summaries — cost if wrong: a crash-interrupted summary in an older session is never written.
Task 12 fix r1 implemented: 02be8f0..54652ff, 1043 tests; recover() 0.02 s, background pass 1.0 s/600 MB at 10k runs over 1,000 sessions. Accepted: a single session with ~10k runs stays costly (needs an L3 list limit; deferred). Re-review dispatched.
Task 12: fix round 1/5 (7 addressed, 0 open; commits 02be8f0..54652ff)
Task 12: complete (commits 7908b68..54652ff, review clean after 1 fix round). 2 minors → Task 13 decision 12. Deferred: limit/field filter on L3 state_run_list.
Task 13 dispatched (Opus) at base 54652ff.
Task 13 impl: 54652ff..f646f12 (29d6f96 item 12, 72a91f0 L3 tools found again, f646f12 entrypoint+integration+README). l2 1074, integration 54 (76 s), l3 596/5 skipped, ctxstore 1514/1 skipped. Review dispatched.
- Ruling P41: L2 checks Host and Origin like L3 and L4 (loopback names only; foreign Origin refused, no CORS opened) — a web page could otherwise approve a code_edit through DNS rebinding or a cross-site POST; to do in Task 13's fix round — cost if wrong: L1 on another origin needs a config entry.
Accepted: prompts over ~9 MB fail (README); one L2 per L3 (README).
Task 13 review r1: 1 Important (state_store.url with credentials in 503s and logs). Integration suite re-run by the reviewer: 54 passed. Fix round 1 dispatched: P41 + 6 (task-13-findings-r1.md).
Task 13 fix r1 implemented: f646f12..46eb672 (d1812cf Host/Origin, 46eb672 rest). l2 1192, integration 54. Re-review dispatched, incl. a real-browser check with Chromium. Tell the user: no login; any local program can approve.
Task 13: fix round 1/5 (7 addressed, 0 open; commits f646f12..46eb672; real-browser attack check clean)
Task 13: complete (commits 54652ff..46eb672, review clean after 1 fix round).
minor (deferred, final fix wave): SDK logger prints redirect URL path (mcp.client.streamable_http); mcp/urls.py leaves part of a non-%-encoded password when a server echoes the URL; same-site GET without Origin gets 200 (unreadable, no action).
ALL 13 TASKS COMPLETE. Next: plan closing sections, final review.
Closing sections: at 46eb672 l2 1192 passed (21 files), integration run by the controller (see next line). Manual smoke test with real Claude: BLOCKED, no credentials. Final review dispatched (f363092..46eb672, Opus).
Integration at 46eb672 run by the controller: 54 passed.
Final review: Ready with fixes; 0 Critical, 5 Important, 11 Minor (final-review.md). ONE fix wave dispatched (Opus, base 46eb672): final-fix.md.
- Ruling P42: tool definitions are frozen per conversation (like the system prompt) — a changed tools array makes the API refuse replayed thinking — cost if wrong: a server that comes up mid-run is seen only by the next run.
- Ruling P43: an answer cut off without tool calls pauses the run (llm_error) instead of completing — cost if wrong: the user must resume or raise max tokens to get a long answer.
- Ruling P44: tool.started is published before the call for tools without approval (amends D7/D8) — cost if wrong: one more small commit per call.
- Ruling P45: LLM read timeout 120 s; stop still waits for the call; cancelling an LLM call on stop deferred — cost if wrong: Stop takes effect late.
- Ruling P46: prompt caching on; the token limit does not count cache reads — cost if wrong: the limit is looser than the user expects.
Final fix wave implemented: 46eb672..b220a59 (5 commits). l2 1267 passed + 1 flaky failure (test_session_updated_data_is_a_sessions_item, 5/30 at 46eb672 too: updated_at 1 ms off); integration 54. The one scoped re-review dispatched.
minor (deferred): after a thinking-prefix 400 each later request pays one refused request; end_turn with no text completes with an empty result; dead LLM connection delays a stop up to ~6 min; a hanging MCP server delays a run/sub-agent start up to 15 s.
Final re-review (46eb672..b220a59): all addressed, no Critical/Important. Residuals fixed by the controller in ae69c64: session.updated published in order (per-session lock), flaky sessions test ignores updated_at. l2 1269 passed.
minor (deferred): an approval used just before a crash can be logged as void; meta.title_provisional undocumented; session.updated's updated_at lags during a run.

## 整體審查（46eb672，之後以 1f192fe..b220a59 修正）


Paths are under l2/src/agentloop/ unless they say otherwise. "Reproduced" means a probe in
/tmp/claude-0/s/736577986314/scratchpad/final-review (test_probe.py, test_approval.py). The full suites were not re-run.

### Strengths

- **The approval guarantee holds.** Approvals live only in memory, for one round. They are bound to id, tool and arguments, and used as the request is sent. A new end-to-end probe over HTTP covered all five loop choices, sub-agents, repeated tool ids, stop, edit, resume, loop switch and restart. In 235 seeds there were 187 real edits against 237 approvals, and every edit matched an unused approval of the same uri, op and code. The probe did not cover an outage; for that I rely on the code and the existing suite.
- **No run was stuck in that probe.** All 235 runs could be ended through the public API, and each session then took a new run.
- Events are published only after they are stored, under one numbering per root run. Outage and recovery logic is in one place and explained.
- The layers inside runs/ are clean since the split. Config and URL errors do not quote secrets. The Host/Origin guard is plain and strict.

### Issues

#### Critical
None.

#### Important

**I1. The `tools` array changes inside a conversation; the default model answers that with a 400, and resuming does not help.** Must fix.
- Where: loop/react.py:149-151 (refresh, then the live list, before every LLM call); llm/client.py:101 (no `block_binding`).
- What: every step sends whatever tools are listed at that moment, while earlier thinking blocks are sent back. Claude ties each thinking block to `system`, `tools` and the earlier messages. On `claude-opus-5-6`, the default here, a mismatch is a 400 (platform.claude.com, "Prefix checks on thinking blocks"). P33 froze the system prompt; the tools were missed.
- When: a configured MCP server that was down when the run began comes up; L2 restarts while such a server is down; a server's tools or descriptions change; a server is added to l2.yaml while a run is paused. With only `l3` configured it is rare (an L3 upgrade, or a failed first listing).
- Effect: the run pauses as `llm_error`, and every resume fails again while the list differs. The way out is to abort, or to switch loop, which starts a new thread; nothing tells the user so.
- Reproduced: the change of the array, 8 -> 15 tools in one run with thinking replayed, and 15 -> 8 after a restart. The 400 itself comes from the documentation; there are no credentials here.
- Fix: store the tool definitions with the thread, as `system_prompt` is, and send that copy. A tool that is away already gives an error result; new tools reach the next thread. For threads that are already broken, retry once with `thinking.block_binding.prefix_mismatch_behavior: "drop_block"` (beta `thinking-binding-controls-2026-08-01`; the installed SDK has the type). Test: the array is identical across a server coming up and across a restart.

**I2. An answer that was cut off is reported as completed, even when it is empty.** Must fix.
- Where: loop/react.py:180-181. The stop reason is looked at only if there are tool calls.
- Reproduced: `max_tokens` after thinking only -> `completed`, `run.result {"text": ""}`. `max_tokens` or `model_context_window_exceeded` in mid-text -> `completed` with the fragment.
- Effect: the user gets nothing, or half an answer, marked as done. It is also what the graphs check, what a sub-agent returns, and (if not empty) what goes into memory. Structured calls already raise "output truncated at max_tokens" (client.py:268), so the two paths disagree.
- Fix: without tool calls, and with a stop reason other than `end_turn` or `stop_sequence`, raise LLMError("output truncated (<reason>)"). The run then pauses as `llm_error` with a clear detail and can be resumed.

**I3. While a tool runs, the client is told the wrong thing.** Fix now, or at the latest before L1 is built.
- Where: loop/react.py:173, 323-326, 355; plan D7/D8.
- Reproduced: with a tool blocked, the log and `GET /runs/{id}` say `progress: 思考中`, and nothing names the tool. `tool.started` and "執行 …" arrive when the tool is over. One call can take 60 s, and a turn can hold several.
- Effect: a slow query looks like a model that thinks for a minute. `tool.started` carries no information that `tool.finished` does not. This is a plan decision, but it defeats the purpose of the event.
- Fix: before a call that needs no approval, emit progress and `tool.started`, and commit the pending events at once without a checkpoint, as children.py:94 does for a spawn. An outage there must set `tools_broken_off`. Leave approved calls alone: nothing may be awaited between using an approval and sending.

**I4. Stop does nothing while the model is answering, and a dead connection holds the run for minutes.** The timeout is a small fix now; cancelling can follow.
- Where: runs/manager.py:176-190; llm/client.py:142 (SDK defaults: 600 s read timeout, 2 retries).
- Reproduced with a model that does not answer: stop -> `pausing`; then stop, abort, resume and a new run in the session are all 409.
- Effect: generation goes on, billed, up to 64,000 tokens after the user pressed Stop. After a network change or sleep the run hangs until TCP keepalive (about 6 minutes by the SDK's settings) or the read timeout. Only a restart of L2 is quicker. The plan says a stop waits for the step, and the README says so.
- Fix: a read timeout of about 120 s, since the API sends keepalive events while it thinks. Later, let a stop cancel the LLM call: it has no side effect, and the thread is as the last commit left it.

**I5. No prompt caching is requested.** Fix now, small, with one decision by the owner.
- Where: llm/client.py:96-113 has no `cache_control`; runs/driver.py:16 speaks of "the cached prefix", which does not exist. Plan D3 leaves it out. Found by reading.
- Effect: each step pays the full price for the whole history. Estimate at $4 per million input and $0.20 for cache reads, for 20 LLM calls that each add 4,000 tokens: about $3.4 without caching, about $0.6 with it. The same sum reaches the default 500,000-token limit after about 15 such calls, so ordinary runs will pause as `limit_tokens`, and compaction (at 150,000) will rarely be reached.
- Fix: `cache_control={"type": "ephemeral"}` on the request (the SDK takes it). Decision: `input_tokens` leaves cached tokens out, so D11's count would become much looser. Say whether the limit means tokens processed or tokens at full price. I1 has to be fixed too, or a changed tool list also misses the cache.

#### Minor

- **M1. README.md:130-132 promises too much for rename.** Only the file in `uri` is bound by hash (l3 edit.py:342). Other files of a rename are read and searched again when it is applied, so one that changed or appeared meanwhile is written without having been shown. The plan accepts this; the README says "nothing is written". Say so, and that `preview.truncated` means the diff is not complete. Read, not reproduced.
- **M2. `POST /runs/{id}/resume` without a body is 422 "Field required"** (web/app.py:94), although every field is optional in the spec. Reproduced. Give the body a default.
- **M3. `plan.updated` after a replan holds only the steps left** (loop/plan_execute.py:174); the spec says the complete plan. Reproduced: [a, b], then [c, d] with progress 1 of 3. A client that replaces its list loses the finished steps. Add `completed`, or document it.
- **M4. `max_concurrent_runs: 0` is accepted** (config.py:523) and every run stays `queued` for ever. It is there for a test fixture. Require at least 1 and let the fixture set the attribute, as it does.
- **M5. A session is "新對話" until its first run completes** (P5); if that run pauses, fails or is aborted, it stays so. Use the start of the prompt as a provisional title.
- **M6. The 409 "the session has an active run" names no run** and does not say that it may be paused (runs/manager.py:82). Add the run id and status.
- **M7. 422 details have three shapes**: a list with `body` in `loc`, a list without it (graph_args), and a string. Reproduced. Document it, or prefix graph_args errors with ["body", "graph_args"].
- **M8. The title is at `meta.title` in `POST /sessions` and `GET /sessions/{id}`, but at `title` in `GET /sessions`.** Reproduced. Add `title` to the former.
- **M9. README does not say that limits given to resume are totals**, nor that a resume without a higher limit pauses again at once.
- **M10. Structure.** loop/deps.py:8 imports runs/approvals.py while runs/ imports loop/; Approvals belongs in loop/. The UTC timestamp is formatted in three places (sessions.py, web/sse.py, mcp/state_store.py). Each status change reads the whole session list to publish one summary (sessions.py:196), which grows with the number of sessions.
- **M11. Tests that depend on timing.** About 70 real sleeps in l2/tests. test_main.py:148 (< 2 s) and :184 (between 3 and 8 s) can fail on a loaded machine.

### Spec coverage

All 16 endpoints exist, with the stated codes 409, 503, 422 and 404. All 20 event type names, 8 statuses and 8 pause reasons exist and no others are used. Deviations:

| Deviation | Covered by |
|---|---|
| `plan.updated` is not the complete plan after a replan | nothing: M3 |
| resume needs a body | nothing: M2 |
| `loop` is null in the 201 and until routed | P30 |
| `approval.requested` has an extra `preview`; `run.status` an extra `detail` | P1/plan; D4 |
| fragments have no `seq` | D8 |
| tool events come after the tool | D7/D8: I3 |
| `session.updated` has `seq` null, and `run_id` null without a run | not ruled; harmless |
| resume cannot switch into a graph (422) | accepted, README |
| extra codes 400, 403, 415, 502 | P11, P41, README |
| automatic title only after a completed run | P5: M5 |

### Triage

| Item | Verdict | Reason |
|---|---|---|
| Text cut off by max_tokens reads as completed | **must fix before merge** | I2: worse than recorded, the result can be empty |
| P33 (system prompt frozen) | **must fix before merge**: extend to tools | I1 |
| tool.started/progress only at the end of the node | fix now, small | I3: today the label is wrong, not just late |
| P5 title after the first completed run | fix now, small | M5: the ruling served the tests, not the user |
| Hung connection never replaced | fix now for the LLM (timeout); leave for MCP | I4; MCP is loopback and each call is bounded at 60 s |
| P39 child end missing after repeated refusals | leave | needs 2-3 refusals of one commit; the record is right and the README gives the rule |
| T13: SDK logger prints a redirect URL's path | leave | needs a configured server that redirects to a URL with a secret in its path; the log is local |
| T13: part of a non-%-encoded password left | leave | needs a wrongly written URL and a server that echoes it; the README asks for encoding |
| T13: same-site GET without Origin gets 200 | leave | the page cannot read it and a GET changes nothing |
| Real-Claude smoke test; real PLAN/REPLAN/Router/check schemas | leave the code; do it before anyone relies on L2 | blocked by credentials; I1 is the kind of fault only this finds |
| Conftest imports private `_from_stored` | leave | tests only |
| Per-session locks never pruned | closed | they are weak references now |
| manager.py too long | closed | split, 443 lines |
| Transient fragment after its final text | leave | the client has `step_id` and `final`; rare |
| A resent request streams its text again | leave | README; the final text is right |
| Event committed but not published before a crash | leave | shown on the next event or reconnect |
| P12 `_run_id` reserved in event data | leave | L2 builds the event data itself |
| `?` and `[...]` also work in tool patterns | leave | a tool name cannot hold them |
| Usage of a call that ends in LLMError is not counted | leave | small undercount, and the run pauses anyway |
| Finished calls of a turn run again after a crash (also with a child) | leave | README; edits are asked for again |
| P22 cut-off tool calls become error results | leave | right; I2 is its missing half |
| P25 edit overrides a stop | leave | newest intent wins |
| P26 outcome unknown after a crash | leave | honest to the model |
| P27, P31 stop voids given approvals | leave | safe; at worst one more click |
| P32 child aborted on a stop | leave | loses work, not data |
| P34, P35 replan and Router fallbacks | leave | sound |
| P37, P38 graph score keys, bad old args | leave | sound |
| P16, P17, P20, P21 L3's rules on every server; edits never auto-approved | leave | matches the spec's intent |
| P19 dry-run exemption only for a trusted code_edit | leave | sound |
| P9, P10 24 MiB per commit, else `failed` | leave | README; clear detail |
| P23 three odd failures count as a refusal | leave | better than refusing runs for ever |
| Loop switch from plan_execute hands over only the last answer | leave | finished steps' results are lost to the new loop; worth a follow-up |
| Replan prompt unbounded for high step limits | leave | bounded by the default limits |
| Fresh max_rounds after an edit | leave | README mentions the round numbers |
| Resume into a graph gives 422 | leave | README |
| P40 only the 50 latest sessions are searched for summaries | leave | bounded cost, small loss |
| Session with ~10k runs is costly; L3 run list has no limit or field filter | leave | L3 follow-up; also helps M10 |
| Refused recovery commit leaves a root unrecovered until the next request | leave | the next request to that run settles it |
| Child stream closes while the root's stays open | leave | README |
| Prompts over ~9 MB fail; one L2 per L3; no login | leave | README; tell the user about the login |
| P41 Host/Origin checks | leave | right |
| P30 router inside the run | leave | POST answers at once |
| Two L3 signal tests failed once under load | leave | outside this branch's code; see M11 |

Rulings not listed had nothing left open.

### Declined to judge

- What the real API does with these requests (fallback blocks left out by `sendable`, structured schemas, compaction): no credentials.
- Quality of the prompts and of the Router's choices: needs a real model and an evaluation.
- Windows and macOS: only Linux was available, though the spec names both.
- Browser attacks on the guard: checked with Chromium in Task 13; I only read the code.
- L3's own edit logic: outside this branch, read only for M1.
- The default limits: a product choice, but see I5.

### Assessment

**Ready to merge? With fixes.**

The core promises hold: no write without its approval, and no lost or stuck run in the probes. I1 and I2 should be fixed first: one can break a run on the default model so that resuming does not help, the other presents an empty or half answer as finished. I3, the timeout of I4, and I5 are small and best done in the same wave. One smoke test with real Claude should follow before anyone relies on this.
