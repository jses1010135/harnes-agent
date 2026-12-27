# ctxstore

L4 Storage Gateway: the only code that touches the storage directory.

## Install

From the repository root, in a virtual environment (Python 3.11+):

```sh
pip install -e ctxstore-client -e "ctxstore[test]"
```

Install `ctxstore-client` first, or in the same command as above. `ctxstore` depends on
it by name, and it is not on PyPI: installing `ctxstore` alone makes pip look for
`ctxstore-client` there and fail (or install someone else's package, should one ever be
published under that name).

## Run

From `ctxstore/`:

```sh
python -m ctxstore --config storage.yaml
```

`--config` defaults to `storage.yaml`. Relative paths in the file are relative to its
directory. `listen.host` must be a loopback address (`127.0.0.1`, `::1` or `localhost`).
Check that it is up with `curl http://127.0.0.1:8650/v1/health`.

Stop it with Ctrl+C or SIGTERM; queued writes finish first. While it is still starting, a
second Ctrl+C or SIGTERM ends it at once. Logs go to stderr, with one
JSON line per request.

Only one process may use a storage directory (the gateway or a `LocalStorageClient`).

| Exit code | Meaning |
|---|---|
| 0 | stopped by a signal |
| 1 | failed while running (the traceback is logged) |
| 2 | `listen.host` is not a loopback address (also: bad command line) |
| 3 | the storage directory is in use |
| 4 | could not start: bad config (including out-of-range values), database or dictionary, or the port is taken |
| 130 | a second Ctrl+C or SIGTERM while starting: exits at once, without waiting for the storage to open |

## Client timeouts

`StorageClient` and `AsyncStorageClient` wait 15 s for an answer by default. Keep this
above the server's `call_timeout_seconds` (10 s by default), so that the server's TIMEOUT
("the write may still complete") arrives first. With a shorter client timeout the client
gives up first, and may send an idempotent call again while the first one is still
running. If you raise `call_timeout_seconds`, raise the client's too:
`StorageClient(timeout=40)`. Both clients can be used as context managers
(`with StorageClient() as client:` / `async with AsyncStorageClient() as client:`),
which close them on exit.

## Schema migrations

The schema is in `src/ctxstore/migrations/NNNN_name.sql`, shipped inside the package.
The gateway applies newer files at startup; a missing or empty migrations folder stops
startup (exit code 4).

## macOS

Some Python builds (including the one shipped with macOS) cannot load SQLite
extensions, which sqlite-vec needs. Startup then fails with "this Python's sqlite3
cannot load extensions". Use Python from python.org, Homebrew or uv.

## Traditional Chinese (optional)

jieba's default dictionary is built for Simplified Chinese. Its
[dict.txt.big](https://raw.githubusercontent.com/fxsjy/jieba/master/extra_dict/dict.txt.big)
segments Traditional Chinese better. Download it and point `storage.yaml` at it
(a relative path is relative to that file):

```yaml
tokenizer:
  dictionary: dict.txt.big
```

Indexing and querying use the same dictionary. Chunks are tokenized when they are
written, so after changing the dictionary, re-index existing content.

## Test

From `ctxstore/`: `pytest`. To include the big-dictionary test, set
`CTXSTORE_TEST_JIEBA_DICT` to the path of `dict.txt.big`.
