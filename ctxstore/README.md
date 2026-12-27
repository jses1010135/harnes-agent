# ctxstore

L4 Storage Gateway: the only code that touches the storage directory.

## Install

From the repository root, in a virtual environment (Python 3.11+):

```sh
pip install -e ctxstore-client -e "ctxstore[test]"
```

## Run

From `ctxstore/`:

```sh
python -m ctxstore --config storage.yaml
```

This entry point is not implemented yet (it arrives in Task 13 of the L4 plan).

`listen.host` must be a loopback address (`127.0.0.1`, `::1` or `localhost`).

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
