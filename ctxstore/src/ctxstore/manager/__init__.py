"""StorageManager: the only code that touches the storage directory."""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ctxstore.db import DEFAULT_MIGRATIONS, migrate, open_connection, vec_dim
from ctxstore.errors import StorageInitError
from ctxstore.manager.admin import AdminMixin
from ctxstore.manager.ast import AstMixin
from ctxstore.manager.checkpoints import CheckpointsMixin
from ctxstore.manager.code_edits import CodeEditsMixin
from ctxstore.manager.files import FilesMixin
from ctxstore.manager.graph import GraphMixin
from ctxstore.manager.index import IndexMixin
from ctxstore.manager.jobs import JobsMixin
from ctxstore.manager.jsonstore import JsonStoreMixin
from ctxstore.manager.memory import MemoryMixin
from ctxstore.manager.messages import MessagesMixin
from ctxstore.manager.search import SearchMixin
from ctxstore.manager.state import StateMixin
from ctxstore.tokenize import make_tokenizer

_DIRS = ("db", "files/doc", "files/code", "json", "backups")


class StorageManager(
    MessagesMixin, MemoryMixin, FilesMixin, IndexMixin, SearchMixin, GraphMixin, JobsMixin,
    JsonStoreMixin, CheckpointsMixin, StateMixin, CodeEditsMixin, AstMixin, AdminMixin,
):
    def __init__(
        self,
        root: Path,
        embedding_dim: int = 1024,
        migrations_dir: Path | None = None,
        dictionary: Path | None = None,
        backup_timeout_seconds: float = 300,
    ):
        if dictionary is not None and not Path(dictionary).is_file():
            raise StorageInitError(f"tokenizer dictionary not found: {dictionary}")
        # One tokenizer for both indexing and querying.
        self._tokenizer = make_tokenizer(dictionary)
        if dictionary is not None:
            # jieba loads lazily; load now so that a bad file stops startup, not a later call.
            try:
                # jieba leaves its dictionary file open when parsing fails, so open it here.
                with open(dictionary, "rb") as file:
                    self._tokenizer.get_dict_file = lambda: file
                    try:
                        self._tokenizer.initialize()
                    finally:
                        # Back to jieba's own method, so a later initialize() opens the
                        # file again instead of reading this closed handle.
                        del self._tokenizer.get_dict_file
            except Exception as error:
                raise StorageInitError(
                    f"cannot load tokenizer dictionary {dictionary}: {error}"
                ) from error
        self.root = Path(root)
        self.embedding_dim = embedding_dim
        self.backup_timeout_seconds = backup_timeout_seconds
        for name in _DIRS:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self._db_path = self.root / "db" / "agent_system.db"
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        try:
            conn = self._conn()
            # Check before migrating, so a wrong dimension never changes the database.
            self._check_dim(conn)
            migrate(conn, migrations_dir or DEFAULT_MIGRATIONS, embedding_dim)
            self._check_dim(conn)
        except BaseException:
            self.close()
            raise

    def _check_dim(self, conn: sqlite3.Connection) -> None:
        existing = vec_dim(conn)
        if existing is not None and existing != self.embedding_dim:
            raise StorageInitError(
                f"embedding_dim is {self.embedding_dim} but the database was created with {existing}"
            )

    def _conn(self) -> sqlite3.Connection:
        """This thread's connection."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._local.conn = self._open()
            self._thread_connections().append(conn)
        return conn

    def _query_only_conn(self) -> sqlite3.Connection:
        """This thread's second connection, which refuses to change the database."""
        conn = getattr(self._local, "query_only_conn", None)
        if conn is None:
            conn = self._open()
            conn.execute("PRAGMA query_only=ON")
            self._local.query_only_conn = conn
            self._thread_connections().append(conn)
        return conn

    def _thread_connections(self) -> list[sqlite3.Connection]:
        """The connections this thread has opened; the same list, which grows, on every call."""
        opened = getattr(self._local, "opened", None)
        if opened is None:
            opened = self._local.opened = []
        return opened

    def _open(self) -> sqlite3.Connection:
        conn = open_connection(self._db_path)
        with self._connections_lock:
            self._connections.append(conn)
        return conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Run a block in a write transaction, joining the outer one if there is one."""
        conn = self._conn()
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        """Run a block that sees one snapshot, joining the outer transaction if there is one."""
        conn = self._conn()
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")

    def close(self) -> None:
        with self._connections_lock:
            for conn in self._connections:
                conn.close()
            self._connections.clear()
