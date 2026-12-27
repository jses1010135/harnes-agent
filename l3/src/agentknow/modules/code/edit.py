"""code_edit: changing a symbol of a Python file in place (D17, D18), and undoing it.

Every position comes from a parse of the file's bytes as they are now, never from the index,
which may be older or newer than the file. Edits work on the bytes: tree-sitter's offsets
count a UTF-8 BOM, and splicing leaves it, and every line end not inside the change, as it
was; new code gets the file's own line end.

Order: every new content is made and parsed first; then the files are written, each
atomically; then L4 is told in one batch. If that fails, the files get their old content back.
"""

import asyncio
import difflib
import hashlib
import json
import keyword
import logging
import os
import re
import sys
import tempfile
import textwrap
import uuid
import weakref
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Literal

import tree_sitter
from pydantic import BaseModel, Field, model_validator

from agentknow.app.budget import estimate_tokens
from agentknow.app.errors import ToolError
from agentknow.app.pipeline import Ctx
from agentknow.app.registry import ToolRegistry, ToolSpec
from agentknow.core.uri import parse_uri
from agentknow.modules import generic, indexing, sources
from agentknow.modules.code import index
from agentknow.modules.code.parse import Symbol, parse_python
from ctxstore_client import StorageTimeoutError, StorageUnavailableError

log = logging.getLogger(__name__)

_PRIORITY = 0  # D15: a reindex after an edit goes first
_BOM = b"\xef\xbb\xbf"
_LINE = re.compile(r"\r\n|\r|\n")
_RENAME_RELS = ("calls", "references", "inherits")  # into the symbol; imports go into its file
_EDGES = 1000
_MAY_HAVE_COMPLETED = "the write may have completed"  # ctxstore_client's wording

Op = Literal["replace", "replace_body", "insert_before", "insert_after", "delete", "rename",
             "undo"]
_NEEDS = {"replace": "new_code", "replace_body": "new_code", "insert_before": "new_code",
          "insert_after": "new_code", "rename": "new_name", "undo": "edit_id"}

# Edits of one storage are made one at a time, so that two cannot interleave their writes.
_locks: "weakref.WeakKeyDictionary[object, asyncio.Lock]" = weakref.WeakKeyDictionary()


class CodeEditParams(BaseModel):
    uri: str
    op: Op
    new_code: str | None = None
    new_name: str | None = None
    expected_hash: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    dry_run: bool = False
    edit_id: str | None = None

    @model_validator(mode="after")
    def _arguments_of_the_op(self):
        needed = _NEEDS.get(self.op)
        for name in ("new_code", "new_name", "edit_id"):
            given = getattr(self, name) is not None
            if name == needed and not given:
                raise ValueError(f"op {self.op} needs {name}")
            if name != needed and given:
                raise ValueError(f"op {self.op} takes no {name}")
        if self.op == "undo" and self.expected_hash is not None:
            raise ValueError("undo takes no expected_hash: it checks the edit's own hashes")
        if self.new_code is not None and not self.new_code.strip():
            raise ValueError("new_code is empty")
        if self.new_name is not None and (
                not self.new_name.isidentifier() or keyword.iskeyword(self.new_name)):
            raise ValueError(f"not a Python identifier: {self.new_name!r}")
        return self


class _File:
    """One file of an edit: where it is and its content before and after."""

    def __init__(self, relative: str, path: Path, file_id: str, before: bytes, after: bytes):
        self.relative, self.path, self.file_id = relative, path, file_id
        self.before, self.after = before, after
        self.parsed: dict | None = None  # parse_python of the content L4 is told of

    @property
    def before_hash(self) -> str:
        return _sha256(self.before)

    @property
    def after_hash(self) -> str:
        return _sha256(self.after)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- where the file is ---

def _not_a_symbol(uri: str) -> ToolError:
    return ToolError("INVALID_ARGUMENT", f"not a symbol: {uri[:200]!r}",
                     "符號的 URI 形如 code://repo/path.py#Class.method")


def _split(uri: str) -> tuple[str, str, str]:
    """(repo, relative path, qualname) of a symbol URI."""
    parsed = parse_uri(uri)
    repo, _, relative = parsed.path.partition("/")
    if (parsed.scheme != "code" or not parsed.fragment or not relative
            or any(part in ("", ".", "..") for part in relative.split("/"))):
        raise _not_a_symbol(uri)
    return repo, relative, parsed.fragment


async def _editable_root(ctx: Ctx, repo: str) -> tuple[dict, Path]:
    source = next((s for s in (await sources.list_sources(ctx))["repos"] if s["name"] == repo),
                  None)
    if source is None:
        raise ToolError("NOT_FOUND", f"no repo: {repo!r}")
    if not source["editable"]:
        raise ToolError("READONLY_VIOLATION", f"repo {repo!r} is not editable",
                        "請在 repo 設定 editable: true")
    try:
        return source, indexing.source_root(ctx, source)
    except FileNotFoundError as error:
        raise ToolError("NOT_FOUND", str(error)) from None


def _path(root: Path, relative: str) -> Path:
    """The file, links followed, which must stay in the repo."""
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ToolError("INVALID_ARGUMENT", f"not in the repo: {relative!r}")
    return path


def _read(path: Path, relative: str) -> bytes:
    try:
        data = path.read_bytes()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        raise ToolError("NOT_FOUND", f"no such file: {relative}") from None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("INVALID_ARGUMENT", f"{relative} is not UTF-8",
                        "code_edit 只能修改 UTF-8 檔案") from None
    return data


async def _file_id(ctx: Ctx, repo: str, relative: str) -> str:
    """The indexed file's id: the AST and the reindex job need it."""
    item = await generic.live_item(ctx, index.code_uri(repo, relative))
    if item is None or item["file_id"] is None:
        raise ToolError("NOT_FOUND", f"{relative} is not indexed",
                        "請先用 index_refresh 索引這個 repo")
    return item["file_id"]


# --- making the new content ---

def _newline(data: bytes) -> bytes:
    """The file's line end: that of its first line."""
    end = data.find(b"\n")
    return b"\r\n" if end > 0 and data[end - 1:end] == b"\r" else b"\n"


def _line_start(data: bytes, offset: int) -> int:
    return max(data.rfind(b"\n", 0, offset) + 1, len(_BOM) if data.startswith(_BOM) else 0)


def _after_line(data: bytes, offset: int) -> int:
    """Where the line holding offset ends, its line end included."""
    end = data.find(b"\n", offset)
    return len(data) if end < 0 else end + 1


def _indent_of(data: bytes, offset: int) -> bytes:
    indent = data[_line_start(data, offset):offset]
    if indent.strip(b" \t"):
        raise ToolError("INVALID_ARGUMENT", "the symbol does not start its line")
    return indent


def _code(new_code: str, indent: bytes, newline: bytes) -> bytes:
    """new_code dedented, then indented by indent; lines joined by newline, none at the end."""
    lines = textwrap.dedent(_LINE.sub("\n", new_code)).split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return newline.join(indent + line.rstrip().encode("utf-8") if line.strip() else b""
                        for line in lines)


def _definition(tree: tree_sitter.Tree, symbol: Symbol) -> tree_sitter.Node:
    node = tree.root_node.descendant_for_byte_range(symbol["start_byte"], symbol["end_byte"])
    while node.start_byte != symbol["start_byte"] or node.end_byte != symbol["end_byte"]:
        node = node.parent
    if node.type == "decorated_definition":
        node = node.child_by_field_name("definition")
    return node


def _before_cr(data: bytes, end: int) -> int:
    """A node's end, before the \r of a CRLF: tree-sitter puts it in a trailing comment, and
    the file's own line end must stay whole."""
    while end > 0 and data[end - 1:end] == b"\r":
        end -= 1
    return end


def _splice(data: bytes, start: int, end: int, new: bytes) -> bytes:
    return data[:start] + new + data[end:]


def _edited(data: bytes, op: str, new_code: str | None, symbol: Symbol,
            tree: tree_sitter.Tree) -> bytes:
    nl = _newline(data)
    start, end = symbol["start_byte"], symbol["end_byte"]
    indent = _indent_of(data, start)
    if op == "replace":
        return _splice(data, start, _before_cr(data, end),
                       _code(new_code, indent, nl)[len(indent):])
    if op == "replace_body":
        body = _definition(tree, symbol).child_by_field_name("body")
        if data[_line_start(data, body.start_byte):body.start_byte].strip():  # f(): return 1
            inner = indent + (b"\t" if b"\t" in indent else b"    ")
            # A comment at the end of the line stays, after the colon.
            comments = []
            for child in reversed(body.named_children):
                if child.type != "comment":
                    break
                comments.insert(0, child.text.rstrip(b"\r"))
            comment = b"  " + b" ".join(comments) if comments else b""
            return _splice(data, body.prev_sibling.end_byte, _before_cr(data, body.end_byte),
                           comment + nl + _code(new_code, inner, nl))
        inner = _indent_of(data, body.start_byte)
        return _splice(data, body.start_byte, _before_cr(data, body.end_byte),
                       _code(new_code, inner, nl)[len(inner):])
    if op == "insert_before":
        at = _line_start(data, start)
        return _splice(data, at, at, _code(new_code, indent, nl) + nl + nl)
    if op == "insert_after":
        at = _after_line(data, end)
        if at == len(data) and not data.endswith(b"\n"):  # the last line has no line end
            return data + nl + nl + _code(new_code, indent, nl)
        return _splice(data, at, at, nl + _code(new_code, indent, nl) + nl)
    if op == "delete":
        first, last = _line_start(data, start), _after_line(data, end)
        following = _after_line(data, last)
        if last < len(data) and not data[last:following].strip():  # and one blank line
            last = following
        return _splice(data, first, last, b"")
    raise AssertionError(op)


def _renamed(data: bytes, tree: tree_sitter.Tree, old: str, new: str) -> bytes:
    """Every identifier node named old, named new."""
    found, stack = [], [tree.root_node]
    old_bytes = old.encode("utf-8")
    while stack:
        node = stack.pop()
        if node.type == "identifier" and node.text == old_bytes:
            found.append(node)
        stack.extend(node.children)
    for node in sorted(found, key=lambda n: n.start_byte, reverse=True):
        data = _splice(data, node.start_byte, node.end_byte, new.encode("utf-8"))
    return data


def _check_syntax(file: _File) -> None:
    """tree-sitter takes an empty block (class A: with nothing under it), so Python's own
    compiler checks too."""
    parsed = parse_python(file.after)
    problem = "a syntax error" if parsed["has_errors"] else _compile_error(file.after, file)
    if problem is not None:
        if (before := _compile_error(file.before, file)) is not None:
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            raise ToolError(
                "SYNTAX_ERROR", f"{file.relative} as it is now does not compile ({before})",
                f"檔案沒有修改；目前的檔案本身就無法以 Python {version} 編譯")
        raise ToolError("SYNTAX_ERROR", f"the edit would leave {problem} in {file.relative}",
                        "檔案沒有修改；請檢查 new_code")
    file.parsed = parsed


def _compile_error(data: bytes, file: _File) -> str | None:
    try:
        compile(data.decode("utf-8-sig"), file.relative, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        return f"{type(error).__name__}: {error}"  # IndentationError is a SyntaxError
    return None


def _diff(files: list[_File], undo: bool = False) -> str:
    """A unified diff of the change; for an undo, from after back to before."""
    parts = []
    for file in files:
        before = file.before.decode("utf-8-sig").splitlines()
        after = file.after.decode("utf-8-sig").splitlines()
        if undo:
            before, after = after, before
        parts += difflib.unified_diff(before, after, f"a/{file.relative}", f"b/{file.relative}",
                                      lineterm="")
    return "\n".join(parts) + ("\n" if parts else "")


async def _rename_files(ctx: Ctx, repo: str, relative: str, uri: str) -> list[str]:
    """The other files whose calls, references or imports lead to the symbol, by the index."""
    file_uri = index.code_uri(repo, relative)
    edges = [edge for rel in _RENAME_RELS for edge in await ctx.storage.get_neighbors(
        uri, rel=rel, direction="in", limit=_EDGES)]
    edges += await ctx.storage.get_neighbors(file_uri, rel="imports", direction="in",
                                             limit=_EDGES)
    prefix = index.code_uri(repo) + "/"
    found = []
    for src in dict.fromkeys(edge["src_uri"].partition("#")[0] for edge in edges):
        if src != file_uri and src.startswith(prefix):
            found.append(src.removeprefix(prefix))
    return found


async def _plan(ctx: Ctx, params: CodeEditParams) -> tuple[str, list[_File]]:
    """(repo, the files that change, with their new content checked)."""
    repo, relative, qualname = _split(params.uri)
    source, root = await _editable_root(ctx, repo)
    if index.language(source, relative) != "python":
        raise ToolError("INVALID_ARGUMENT", f"only Python files can be edited: {relative}")
    path = _path(root, relative)
    data = _read(path, relative)
    if params.expected_hash is not None and _sha256(data) != params.expected_hash:
        raise ToolError("CONFLICT", f"{relative} has changed (its hash is not expected_hash)",
                        "請重新讀取檔案再修改")
    parsed = parse_python(data)
    symbol = next((s for s in parsed["symbols"] if s["qualname"] == qualname), None)
    if symbol is None:
        raise ToolError("NOT_FOUND", f"no symbol {qualname!r} in {relative} as it is now")
    file_id = await _file_id(ctx, repo, relative)

    if params.op != "rename":
        after = _edited(data, params.op, params.new_code, symbol, parsed["tree"])
        return repo, [_File(relative, path, file_id, data, after)]

    old = qualname.rpartition(".")[2]
    if params.new_name == old:
        raise ToolError("INVALID_ARGUMENT", f"the symbol is already named {old!r}")
    files = [_File(relative, path, file_id,
                   data, _renamed(data, parsed["tree"], old, params.new_name))]
    for other in await _rename_files(ctx, repo, relative, params.uri):
        if index.language(source, other) != "python":
            continue
        other_path = _path(root, other)
        try:
            before = _read(other_path, other)
        except ToolError as error:
            if error.code != "NOT_FOUND":
                raise
            continue  # gone since it was indexed
        after = _renamed(before, parse_python(before)["tree"], old, params.new_name)
        if after != before:
            files.append(_File(other, other_path, await _file_id(ctx, repo, other),
                               before, after))
    return repo, files


# --- writing ---

def _write_atomic(path: Path, data: bytes) -> None:
    """A temporary file in the same folder (hidden, so no scan takes it), then os.replace;
    the file keeps its mode."""
    mode = os.stat(path).st_mode & 0o7777
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _write_all(files: list[_File], content: str) -> list[_File]:
    """Write each file's content ("before" or "after"); the other one must be there now.
    Returns the files written. On a failure, those already written are put back."""
    other = "after" if content == "before" else "before"
    for file in files:  # a file saved by someone while we worked is not overwritten
        try:
            current = file.path.read_bytes()
        except OSError:
            current = None
        if current != getattr(file, other):
            raise ToolError("CONFLICT", f"{file.relative} changed during the edit",
                            "請重新讀取檔案再修改")
    written: list[_File] = []
    try:
        for file in files:
            _write_atomic(file.path, getattr(file, content))
            written.append(file)
    except OSError as error:
        _restore(written, other)
        raise ToolError("SOURCE_UNAVAILABLE", f"cannot write {file.relative}: {error}") from None
    return written


def _restore(files: list[_File], content: str) -> list[str]:
    """Put content back in each file; returns the paths that could not be.

    Not checked against the file as it is now: a save made by someone else between our
    write and this restore (a window of one L4 round trip) is overwritten.
    """
    failed = []
    for file in files:
        try:
            _write_atomic(file.path, getattr(file, content))
        except OSError:
            log.exception("could not restore %s", file.path)
            failed.append(file.relative)
    return failed


def _l4_failed(files: list[_File], content: str, error: BaseException) -> ToolError:
    failed = _restore(files, content)
    message = f"L4 did not take the edit ({type(error).__name__}); the files were restored"
    if failed:
        message = (f"L4 did not take the edit ({type(error).__name__}); "
                   f"these files could not be restored: {', '.join(failed)}")
    return ToolError("SOURCE_UNAVAILABLE", message, "請確認 L4 Storage Gateway 已啟動")


def _enqueue_args(file: _File, content: str) -> tuple[tuple, dict]:
    """The reindex job of a file. Its key has the content's hash (Ruling L22): a job already
    running on the old bytes must not swallow it, and indexing the same bytes twice is
    harmless."""
    return (("code", "index_file", {"file_id": file.file_id}),
            {"priority": _PRIORITY,
             "dedupe_key": f"index_file:{file.file_id}:{_sha256(getattr(file, content))}"})


def _reindex_calls(batch, files: list[_File], content: str) -> None:
    for file in files:
        parsed = file.parsed
        batch.save_ast(file.file_id, "python", _sha256(getattr(file, content)), parsed["ast"],
                       has_errors=parsed["has_errors"], node_count=parsed["node_count"])
        args, kwargs = _enqueue_args(file, content)
        batch.enqueue_job(*args, **kwargs)


def _outcome_unknown(error: Exception) -> bool:
    """Whether L4 may have committed the batch although the call failed (Ruling L23)."""
    return isinstance(error, StorageTimeoutError) or (
        isinstance(error, StorageUnavailableError) and _MAY_HAVE_COMPLETED in error.message)


async def _requeue(ctx: Ctx, files: list[_File], content: str) -> str | None:
    """The reindex jobs again, outside a batch; their keys make this a no-op if they exist."""
    try:
        for file in files:
            args, kwargs = _enqueue_args(file, content)
            await ctx.storage.enqueue_job(*args, **kwargs)
    except Exception:
        log.exception("could not queue the reindex")
        return None
    return "queued"


async def _commit(ctx: Ctx, files: list[_File], written: list[_File], content: str,
                  fill: Callable, took_effect: Callable[[], Awaitable[bool]]) -> str | None:
    """Send the batch fill() makes; returns reindex. If it fails, the written files get their
    other content back, unless the failure leaves its outcome unknown and took_effect() says
    L4 has the batch after all: then the edit stands."""
    other = "before" if content == "after" else "after"
    try:
        async with ctx.storage.batch() as batch:
            fill(batch)
        return "queued"
    except Exception as error:
        applied = False
        if _outcome_unknown(error):
            try:
                applied = await took_effect()
            except Exception:
                log.exception("could not tell whether L4 took the batch; restoring the files")
            except BaseException:  # cancelled while asking: not known to be applied
                _restore(written, other)
                raise
        if applied:
            # L4 has the edit, so the files stay even if this is cancelled.
            return await _requeue(ctx, files, content)
        raise _l4_failed(written, other, error) from error
    except BaseException:  # cancelled (the tool's deadline): put the files back too
        _restore(written, other)
        raise


def _result(ctx: Ctx, edit_id: str | None, op: str, dry_run: bool, files: list[_File],
            content: str, reindex: str | None) -> dict:
    """base_hashes are of the files as they were (for an undo, as the edit left them):
    a dry run's base_hashes[file] is the expected_hash of applying it. The diff is cut to
    what the token budget leaves, and then truncated is true."""
    base = "after" if content == "before" else "before"
    result = {"edit_id": edit_id, "op": op, "dry_run": dry_run, "diff": "",
              "truncated": False, "files": [f.relative for f in files],
              "base_hashes": {f.relative: _sha256(getattr(f, base)) for f in files},
              "new_hashes": {f.relative: _sha256(getattr(f, content)) for f in files},
              "reindex": reindex}
    room = ctx.config.budget.max_tokens - estimate_tokens(json.dumps(result, ensure_ascii=False))
    diff = _diff(files, undo=content == "before")
    # Measured as it is sent: JSON escapes newlines and quotes. Each cut is in proportion,
    # and shorter than the last, until it fits.
    while diff and (size := estimate_tokens(json.dumps(diff, ensure_ascii=False))) > room:
        diff = diff[:min(len(diff) * max(room, 0) // size, len(diff) - 1)]
        result["truncated"] = True
    result["diff"] = diff
    return result


async def _edit(ctx: Ctx, params: CodeEditParams) -> dict:
    repo, files = await _plan(ctx, params)
    for file in files:
        _check_syntax(file)
    if params.dry_run:
        return _result(ctx, None, params.op, True, files, "after", None)
    edit_id = uuid.uuid4().hex
    written = _write_all(files, "after")

    def fill(batch):
        batch.record_code_edit(edit_id, repo=repo, uri=params.uri, op=params.op, files=[
            {"path": f.relative, "before_hash": f.before_hash, "after_hash": f.after_hash,
             "before_content": f.before, "diff": _diff([f])} for f in files])
        _reindex_calls(batch, files, "after")

    async def recorded():
        return await ctx.storage.get_code_edit(edit_id) is not None

    reindex = await _commit(ctx, files, written, "after", fill, recorded)
    return _result(ctx, edit_id, params.op, False, files, "after", reindex)


async def _undo(ctx: Ctx, params: CodeEditParams) -> dict:
    record = await ctx.storage.get_code_edit(params.edit_id)
    if record is None:
        raise ToolError("NOT_FOUND", f"no edit: {params.edit_id[:200]!r}")
    if record["status"] != "applied":
        raise ToolError("CONFLICT", f"edit {params.edit_id} is already undone")
    _, root = await _editable_root(ctx, record["repo"])
    files = []
    for entry in record["files"]:
        path = _path(root, entry["path"])
        try:
            current = path.read_bytes()
        except OSError:
            current = None
        if current is None or _sha256(current) != entry["after_hash"]:
            raise ToolError("CONFLICT", f"{entry['path']} has changed since the edit",
                            "檔案在修改後又被改過，無法還原")
        file = _File(entry["path"], path, await _file_id(ctx, record["repo"], entry["path"]),
                     entry["before_content"], current)
        file.parsed = parse_python(file.before)
        files.append(file)
    if params.dry_run:
        return _result(ctx, None, "undo", True, files, "before", None)

    written = _write_all(files, "before")

    def fill(batch):  # Ruling L24: the mark goes with the AST and the job
        batch.mark_code_edit_undone(params.edit_id)
        _reindex_calls(batch, files, "before")

    async def undone():
        record = await ctx.storage.get_code_edit(params.edit_id)
        return record is not None and record["status"] == "undone"

    reindex = await _commit(ctx, files, written, "before", fill, undone)
    return _result(ctx, params.edit_id, "undo", False, files, "before", reindex)


async def code_edit(ctx: Ctx, params: CodeEditParams) -> dict:
    async with _locks.setdefault(ctx.storage, asyncio.Lock()):
        return await (_undo if params.op == "undo" else _edit)(ctx, params)


def register(registry: ToolRegistry) -> None:
    registry.register(ToolSpec(
        "code_edit",
        "Change a symbol (code://repo/path.py#Qualified.name) of an editable repo: replace, "
        "replace_body, insert_before, insert_after, delete, rename (also where it is called "
        "or imported), or undo an earlier edit by edit_id. dry_run shows the diff only. "
        "expected_hash is the SHA-256 of the file as you read it: pass base_hashes[file] "
        "of the dry run (or code_symbol's file_hash), so that a file changed since is a "
        "CONFLICT, not a different edit. A diff longer than the token budget is cut "
        "(truncated true); files and new_hashes still name the whole change. rename goes "
        "by name: in the files that call or import the symbol, every identifier of that "
        "name is renamed, unrelated locals and attributes of the same name too; check with "
        "dry_run first.",
        CodeEditParams, code_edit, frozenset({"agent"}), "code"))
