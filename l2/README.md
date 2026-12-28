# agentloop

L2 of the agent harness: a REST and SSE server (FastAPI) and the agent loop (LangGraph) in one
process. It takes its tools from L3 (`agentknow`) over MCP and keeps all its state there; it
has no database of its own and listens on loopback only.

## Install

From the repository root, in a virtual environment (Python 3.11+):

```sh
pip install -e ctxstore-client -e ctxstore -e l3 -e "l2[test]"
```

## Run

Four programs, started in this order (`l3/README.md` tells more of the first three):

```sh
(cd ctxstore && python -m ctxstore --config storage.yaml)        # L4, 127.0.0.1:8650
(cd l3 && python -m agentknow.worker --config server.yaml)       # L3's indexer
(cd l3 && python -m agentknow.server --config server.yaml)       # L3, 127.0.0.1:8600
(cd l2 && python -m agentloop --config l2.yaml)                  # L2, 127.0.0.1:8700
```

L2 also starts while L3 is down: it answers 503 to what needs the state store, `/health` says
`degraded`, and it goes on by itself once L3 is there. Runs that an earlier L2 process left
unfinished are then `paused` with `pause_reason: server_restart`, to be resumed or aborted. Run
only one L2 on an L3: a second one, on another port, would take the first one's runs for left over.

Ctrl+C or SIGTERM stops it, running runs and open streams included, within 10 seconds whatever
hangs: a request under way has 2 seconds to end, and is answered 503 otherwise. A second signal
ends it at once. Exit codes: 0 stopped by a signal, 1 it cannot listen, 2 bad
config (also a `listen.host` that is not loopback, and a bad command line), 130 second signal.

## Claude credentials

Run `ant auth login` once, or set `ANTHROPIC_API_KEY`. The official SDK looks for them in
this order: `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, the profile named by
`ANTHROPIC_PROFILE`, workload identity variables, the active profile of `ant auth login`.
Credentials never go in `l2.yaml`. Without any, L2 starts, and each run pauses with
`pause_reason: llm_error` and a `detail` that says so. After `ant auth login` just resume the
run; a new environment variable needs a restart.

`claude-opus-5-6` needs 30-day data retention. In an organization with zero data retention set
`llm.model` to `claude-opus-5-5`.

## l2.yaml

Every field is optional; an unknown one is an error. The file in this folder holds the defaults.

| Field | Default | |
|---|---|---|
| `listen.host`, `listen.port` | `127.0.0.1`, `8700` | loopback only |
| `allowed_origins` | none | origins of web pages that may use L2, each exactly as the browser sends it, e.g. `http://localhost:3000`. No wildcard, no `null` |
| `llm.provider` | `anthropic` | the only one |
| `llm.model`, `llm.effort`, `llm.max_tokens` | `claude-opus-5-6`, `medium`, `64000` | `effort`: low, medium, high, xhigh, max |
| `llm.fallbacks` | `default` | server-side fallback models; `null` turns it off |
| `llm.compaction` | `true` | the API compacts long conversations |
| `limits.steps`, `.tokens`, `.time_seconds` | `50`, `500000`, `1800` | per run; at a limit the run pauses. A request can give its own |
| `max_concurrent_runs` | `4` | at least 1; more wait as `queued` |
| `subagents.max_steps` | `20` | |
| `mcp_servers.<name>.url` | `http://127.0.0.1:8600/mcp` for `l3` | required for every other server |
| `mcp_servers.<name>.transport` | `streamable_http` | the only one |
| `mcp_servers.<name>.trusted` | `false`; `true` for `l3` | |
| `mcp_servers.<name>.hidden_tools`, `.approval_required_tools` | none; for `l3` as in `l2.yaml` | tool names; `*` at the end matches any rest |
| `state_store.type`, `.url` | `l3_mcp`, `http://127.0.0.1:8600/state-mcp` | `memory` keeps nothing after the end of the process (development) |

**The L3 server must be named `l3`.** L2 asks that name for what it remembers; under another
name every run is told that memory is unavailable. An `l3` entry need only name what differs
from the defaults. `state_store.url` is set separately: change both when L3 moves.

`memory_write`, `memory_list` and `state_*` are hidden from the model on every server, and
`code_edit` always needs approval, whatever the file says. The tools of a server that is not
`trusted` all need approval.

A URL can hold credentials (`http://user:password@…`, `?key=…`, %-encoded where needed).
Answers, runs and the log show at most its scheme, host and port, and an error in the file is
told without quoting it. One exception: if a server redirects, the log can show the path of the
address it redirects to.

## Endpoints

| | |
|---|---|
| `GET /health` | `{status: ok \| degraded, mcp: {name: bool}, state: bool}` |
| `GET /loops` | the loops, with the JSON schema of their `graph_args` |
| `POST /sessions`, `GET /sessions`, `GET`, `PATCH /sessions/{id}` | `PATCH {title}` |
| `GET /sessions/{id}/messages` | what the user said |
| `POST /sessions/{id}/runs` | `{prompt, loop?, limits?, graph_args?}` → 201 `{run_id, status}`; without `loop` the Router chooses |
| `GET /runs/{id}` | `{run, children}` |
| `GET /runs/{id}/events` | SSE; replays, then goes on live |
| `POST /runs/{id}/stop` | the step under way is finished first |
| `POST /runs/{id}/resume` | `{edit_prompt?, loop?, limits?}` or no body, of a `paused` run |
| `POST /runs/{id}/edit` | `{prompt}`, of a run at work |
| `POST /runs/{id}/abort` | of a `paused` run |
| `POST /runs/{id}/approvals/{approval_id}` | `{decision: approve \| reject, reason?}` |
| `GET /events` | SSE: `session.updated`, first for every session |

Errors are `{detail}`: 400 a `Last-Event-ID` that is not a `seq`, 403 `Host` or `Origin` not
allowed, 404 no such thing, 409 not in this status, 415 a body that is not `application/json`,
422 bad arguments, 502 the state store refused the request, 503 the state store is away or L2 is
stopping. `detail` is a text, or for a field that is wrong a list of `{loc, msg, type}`, where
`loc` begins with `body` (`["body", "graph_args", "rubric"]`). A session has one active run at a
time, and a `paused` one is active: the 409 names it and its status; resume or abort it first.

`limits` are totals for the whole run, those given to `resume` too: a run paused at 50 steps goes
on with `{"limits": {"steps": 80}}` for 30 more. Without a higher limit it pauses again at once.

A session is named after the beginning of its first prompt until its first run completes, and then
gets a title made by the model. One given with `PATCH` is never replaced.

## Notes for clients

**Web pages.** L2 answers only to `127.0.0.1`, `localhost` and `[::1]` with its own port as
`Host`, so it cannot be reached through a forwarded port of another number or by another name.
A page of another origin is refused unless `allowed_origins` lists it, and `localhost` and
`127.0.0.1` are different origins. A listed one gets CORS answers, without credentials (cookies).
Clients that are not browsers need no `Origin`.

**Events** are `{seq, run_id, type, ts, data}`. `seq` is the SSE `id`; reconnect with
`Last-Event-ID` and nothing is missed or repeated. Fragments (`llm.token` and `llm.thinking`
with `final: false`) have no `seq` and are never replayed; the step's end brings the whole text
with `final: true`. A request sent again to the model streams its fragments again. A
tool call is told of as it starts: `progress` and `tool.started` are stored first, and only then is
the tool called. `tool.finished` or `tool.error` comes with the next call or the step's end. A step
that is run again, after a restart or an outage of L3, starts its calls again: a second
`tool.started` without an end of the first is right. An approved call that a stop overtakes gets
`tool.error` with code `WITHDRAWN`: it was not made. `evaluation.round` can begin at 1 again
after an edit.

**Plans.** Every `plan.updated` holds the whole plan in `plan`; the first `completed` of its steps
are done.

**Sub-agents** are child runs. Their events are in the root run's stream, numbered with it: tell
them apart by `run_id`.
- A child has no `run.result`; its answer is in `subagent.finished`.
- Once the root's `run.status` is terminal, every child is over, whatever its last event said.
- `GET /runs/{child}/events` ends when the child is over; a root's stream stays open. If a
  child's stream closes without a terminal `run.status`, read `GET /runs/{child}` and do not
  reconnect if it is over. A browser's `EventSource` reconnects by itself: close it.
- Stop, resume and the like go to the root (409 for a child). When the root is stopped, edited
  or restarted, its children are aborted.

**Approvals.** `approval.requested` holds the arguments and, for `code_edit`, a `preview` with
the diff. The edit is bound to the file as it was previewed: if the file changes meanwhile, the
tool fails with `CONFLICT` and nothing is written. A rename is bound to the file in `uri` only: the
other files are searched again when it is applied, and one that has changed or appeared meanwhile
is written without having been shown. `preview.truncated: true` says that the diff is not
complete. Stopping, editing or restarting voids every
approval not used yet (`approval.resolved`, `decision: void`), even one already given; the run
asks again with a new `approval_id`, and the old one gives 409.

**Switching loops.** `resume` can switch to `react`, `plan_execute` or `auto` (the Router), but
not into a graph, which would need `graph_args`: start a new run for that.

**Tools.** A conversation keeps the tools it began with, as the model's thinking is bound to them:
a server that comes up or changes later is seen by the next run, a sub-agent started afterwards,
or after a switch of the loop. A server that is down when a run begins is tried once more first.
If a tool goes away, calls to it fail and the model is told so. What is hidden or needs approval
always goes by the present configuration.

**What the token limit counts.** The input sent anew or written to the model's cache, and the
output; not the input read from the cache. Every step sends the whole conversation again, so
counting that would stop a long run for what it hardly pays for. `usage.tokens` is the same sum,
sub-agents and answers that were discarded and asked for again included.

**Stopping waits for the model.** A stop acts when the request under way has been answered. A
request fails when nothing can be reached for 10 seconds or nothing is heard for 120, and is tried
twice more, so with a dead connection it can take some minutes. `abort` needs a run at rest.

**Cut-off answers.** An answer that stopped at `llm.max_tokens` or at the end of the context
window is no result: the run pauses with `pause_reason: llm_error` and `detail: output truncated
(…)`, and `resume` asks for it again. If that ends the same way, raise `llm.max_tokens` or ask
for less with `edit_prompt`. The fragments seen are not in the log.

**Memory.** What the user says and a summary of each completed run's result (its first 2,000
characters) are kept in L3's memory of the session. A run gets what is known when it begins; later
additions reach the next run. `memory.error` says that something was not kept: with
`user_message_lost: true` one of the user's texts, else a result, and that one can come after
`run.status: completed`. A summary cut off by an outage or the end of the process is written at
the next start, if its session is among the 50 last used.

**Known limits.**
- If L2 or L3 ends in the middle of a turn with several tool calls, the finished ones may run
  again on resume (or the model is told that their outcome is unknown). Edits are asked for again.
- One commit to L3 is at most 24 MiB, about 18 MB of checkpoint. A run that outgrows it ends as
  `failed`, `detail: state too large`. The user's own texts count twice.
- There is no login. The checks of `Host` and `Origin` keep web pages out, not programs: every
  program and user on this machine, and whoever a port is forwarded to, can approve edits. So can
  every page of a listed origin.

## Tests

From `l2/`:

```sh
pytest                  # without L3, L4 or Claude
pytest -m integration   # starts a real L4 and L3 on free ports, in temporary folders
```

No test calls the Claude API.
