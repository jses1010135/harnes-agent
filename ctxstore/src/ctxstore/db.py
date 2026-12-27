"""SQLite connections and schema migrations."""

import re
import sqlite3
from pathlib import Path

import sqlite_vec

DEFAULT_MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"


def open_connection(db_path: Path) -> sqlite3.Connection:
    """Open an autocommit connection (transactions are begun explicitly) with sqlite-vec."""
    # check_same_thread=False only so that StorageManager.close() can close every
    # thread's connection; each connection is still used by a single thread.
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _current_version(conn: sqlite3.Connection) -> int:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if not exists:
        return 0
    return conn.execute("SELECT coalesce(max(version), 0) FROM schema_version").fetchone()[0]


def migrate(conn: sqlite3.Connection, migrations_dir: Path, embedding_dim: int) -> int:
    """Apply NNNN_name.sql files newer than the database, one transaction per file."""
    version = _current_version(conn)
    for path in sorted(Path(migrations_dir).glob("[0-9][0-9][0-9][0-9]_*.sql")):
        number = int(path.name[:4])
        if number <= version:
            continue
        sql = path.read_text(encoding="utf-8").replace("{embedding_dim}", str(int(embedding_dim)))
        try:
            # executescript runs outside our control, so the transaction is part of the script.
            conn.executescript(
                f"BEGIN IMMEDIATE;\n{sql}\n;\n"
                f"INSERT INTO schema_version(version) VALUES ({number});\nCOMMIT;"
            )
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        version = number
    return version


def vec_dim(conn: sqlite3.Connection) -> int | None:
    """Embedding dimension of chunks_vec, or None if the table does not exist."""
    row = conn.execute("SELECT sql FROM sqlite_master WHERE name='chunks_vec'").fetchone()
    match = re.search(r"float\[(\d+)\]", row[0]) if row else None
    return int(match.group(1)) if match else None
