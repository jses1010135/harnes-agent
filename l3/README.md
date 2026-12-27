# agentknow

L3 Agent Knowledge Gateway: code, documents, databases and memory as MCP tools. It keeps
everything in L4 (`ctxstore`) and listens on loopback only.

## Install

From the repository root, in a virtual environment (Python 3.11+):

```sh
pip install -e ctxstore-client -e ctxstore -e "l3[test]"
```

## Run

Four programs, started in this order:

```sh
(cd ctxstore && python -m ctxstore --config storage.yaml)   # L4, 127.0.0.1:8650
cd l3
python -m agentknow.worker --config server.yaml             # indexes server.yaml's sources and what is added
python -m agentknow.server --config server.yaml             # MCP, 127.0.0.1:8600
python -m agentknow.cli call code_add_repo name=myapp path=/path/to/myapp
python -m agentknow.cli call search query=my_function
```

Edit `server.yaml` first. The repos, docs folders and databases listed there are indexed
without anything more: each time the worker starts, once L4 answers, it queues one indexing
job for each of them whose module is on (a job already queued or running is not queued
twice). To pick up later changes on disk, call `index_refresh`, e.g.
`cli call index_refresh uri_prefix=code://` (or `doc://`, `db://`). A source taken out of
`server.yaml` keeps its index until you remove it: `cli call source_remove
uri_prefix=code://old` (or `doc://…`, `db://…`, the source's root URI). `code_add_repo` and `docs_add` accept paths under `allowed_roots`
only, and it is empty by default. `embedding.dim` must equal L4's `embedding_dim`. The
default embedder is Ollama with `bge-m3`; `provider: hash` needs no model, for trying out.

The server has three endpoints: `/mcp` (9 tools, for agents), `/state-mcp` (14) and
`/admin-mcp` (all 27). The CLI talks to `/admin-mcp`; `--url` names another. `list` shows
the tools; `call <tool> [--json '{...}'] [k=v ...]` calls one, where a value is read as
JSON if it can be and as a string otherwise. `--url` goes before `list` or `call`.

The server and the worker stop on Ctrl+C or SIGTERM; a second signal ends them at once
(the worker finishes its current job after the first). The server starts even if L4 is
down (tools then give `SOURCE_UNAVAILABLE`), and the worker waits for it.

## Exit codes

| Code | server | worker | cli |
|---|---|---|---|
| 0 | stopped by a signal | stopped by a signal | done |
| 1 | bad config, or cannot listen | bad config, or a `host` that is not loopback | the tool gave an error (its JSON is printed; text that is not a tool's JSON is shown as `INTERNAL`, or `NOT_FOUND` for an unknown tool) |
| 2 | `host` is not loopback, or L4 is of another version at startup (also: bad command line) | L4 is of another version, at any time (also: bad command line) | usage error, or the server cannot be reached |
| 130 | second signal | second signal | interrupted (Ctrl+C) |
| 141 | | | stdout was closed, as by `cli list \| head` (nothing is printed) |

## Databases

**Give every database source an unprivileged account that can only read.** `db_query`
refuses statements that are not reads and opens read-only connections, but that does not
make a privileged account safe: a PostgreSQL read-only transaction does not stop functions
with side effects, such as `pg_terminate_backend`, `dblink` or `pg_read_file`, called from
a `SELECT`. The connection string goes in the environment variable named by `dsn_env`, for
both the server and the worker.

## code_edit

Only repos with `editable: true` (or added with `editable=true`) can be changed.
`op=rename` goes by name: in the defining file and in the files that call or import the
symbol, every identifier with that name is renamed, unrelated locals and attributes too.
Run it with `dry_run=true` first and read the diff.

## Tests

From `l3/`: `pytest`. The PostgreSQL tests are skipped unless `L3_TEST_PG_DSN` is set.
