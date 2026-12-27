"""Memory: facts with a validity period, and the retention of messages."""

import json
import numbers
import re
import uuid

from ctxstore.errors import StorageNotFoundError
from ctxstore.manager.messages import MESSAGE_COLUMNS, message_row, to_json
from ctxstore.manager.search import delete_chunks
from ctxstore.registry import method
from ctxstore.timeutil import days_ago_iso, now_iso

_REQUIRED = ("scope", "statement")
_OPTIONAL = ("entities", "valid_from", "source_message_ids", "confidence", "embedding")
_METADATA_KEY = re.compile(r"[A-Za-z0-9_]+")


def _check_fact(fact: dict) -> None:
    if not isinstance(fact, dict):
        raise ValueError(f"fact must be an object, not {type(fact).__name__}")
    unknown = [key for key in fact if key not in (*_REQUIRED, *_OPTIONAL)]
    if unknown:
        raise ValueError(f"invalid fact: unknown {unknown}")
    for key in _REQUIRED:
        if not isinstance(fact.get(key), str) or not fact[key]:
            raise ValueError(f"fact {key} must be a non-empty string")
    for key in ("entities", "source_message_ids"):
        if fact.get(key) is not None and not isinstance(fact[key], list):
            raise ValueError(f"fact {key} must be a list")
    if fact.get("valid_from") is not None and not isinstance(fact["valid_from"], str):
        raise ValueError("fact valid_from must be a string")
    confidence = fact.get("confidence")
    # The range comparison also refuses NaN and infinity.
    if confidence is not None and not (
        isinstance(confidence, numbers.Real) and not isinstance(confidence, bool)
        and 0 <= confidence <= 1
    ):
        raise ValueError("fact confidence must be a number between 0 and 1")


def _fact(row) -> dict:
    fact = dict(row)
    for key in ("entities", "source_message_ids"):
        fact[key] = json.loads(fact[key])
    return fact


def _check_limit(limit: int) -> None:
    if limit < 1:
        raise ValueError("limit must be at least 1")


class MemoryMixin:
    @method("write")
    def save_fact(self, fact: dict) -> str:
        """Store a fact and index it, so that search finds it; returns its URI."""
        _check_fact(fact)
        scope, statement = fact["scope"], fact["statement"]
        uri = f"mem://{scope}/f_{uuid.uuid4().hex[:12]}"
        entities, sources = (
            to_json(fact.get(key) or []) for key in ("entities", "source_message_ids")
        )
        confidence = fact.get("confidence")
        if confidence is not None:
            confidence = float(confidence)  # sqlite3 cannot bind every Real
        with self._write() as conn:
            conn.execute(
                "INSERT INTO memory_facts(uri, scope, statement, entities, valid_from,"
                " source_message_ids, confidence) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uri, scope, statement, entities, fact.get("valid_from") or now_iso(), sources,
                 confidence),
            )
            self.upsert_item({"uri": uri, "module": "memory", "kind": "fact", "l0": statement})
            self.replace_chunks(uri, [{"text": statement, "embedding": fact.get("embedding")}])
        return uri

    @method("idempotent")
    def invalidate_fact(
        self, uri: str, *, at: str | None = None, superseded_by: str | None = None
    ) -> None:
        """Mark a fact as no longer valid and stop search from finding it.

        Without `at`, an earlier time is kept.
        """
        if at is not None and not isinstance(at, str):
            raise ValueError("at must be a string")
        with self._write() as conn:
            updated = conn.execute(
                "UPDATE memory_facts SET invalid_at = COALESCE(?, invalid_at, ?) WHERE uri = ?",
                (at, now_iso(), uri),
            ).rowcount
            if not updated:
                raise StorageNotFoundError(f"no fact: {uri}")
            delete_chunks(conn, "item_uri = ?", (uri,))
            if superseded_by is not None:
                self.add_edges([{"src_uri": superseded_by, "dst_uri": uri, "rel": "supersedes"}])

    @method("read")
    def get_facts(self, scope: str, *, include_invalid: bool = False, limit: int = 100) -> list[dict]:
        """The scope's facts, newest first."""
        _check_limit(limit)
        rows = self._conn().execute(
            "SELECT * FROM memory_facts WHERE scope = ? AND (? OR invalid_at IS NULL)"
            " ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (scope, bool(include_invalid), limit),
        ).fetchall()
        return [_fact(row) for row in rows]

    @method("read")
    def get_unconsolidated_messages(
        self, session_id: str | None = None, *, limit: int = 100
    ) -> list[dict]:
        """The oldest messages not yet consolidated, oldest first."""
        _check_limit(limit)
        sql = f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE consolidated = 0"
        params: list = []
        if session_id is not None:
            sql += " AND session_id = ?"
            params.append(session_id)
        rows = self._conn().execute(sql + " ORDER BY id LIMIT ?", (*params, limit)).fetchall()
        return [message_row(row) for row in rows]

    @method("idempotent")
    def mark_consolidated(self, message_ids: list[int]) -> None:
        if not isinstance(message_ids, list) or not all(type(i) is int for i in message_ids):
            raise ValueError("message_ids must be a list of integers")
        with self._write() as conn:
            conn.execute(
                "UPDATE messages SET consolidated = 1 WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(message_ids),),
            )

    @method("idempotent")
    def purge_messages(self, older_than_days: int) -> int:
        """Delete old consolidated messages, but never what the user said (plan D12)."""
        if type(older_than_days) is not int or older_than_days < 0:
            raise ValueError("older_than_days must be a non-negative integer")
        try:
            cutoff = days_ago_iso(older_than_days)
        except OverflowError:
            raise ValueError("older_than_days is too large") from None
        with self._write() as conn:
            # IS NOT, so that messages without a source are purged too.
            return conn.execute(
                "DELETE FROM messages WHERE consolidated = 1 AND created_at < ?"
                " AND json_extract(metadata, '$.source') IS NOT 'user'",
                (cutoff,),
            ).rowcount

    @method("read")
    def list_messages(
        self,
        scope: str,
        *,
        kind: str | None = None,
        metadata_filter: dict | None = None,
        after_id: int | None = None,
        limit: int = 100,
    ) -> list[dict]:
        """The scope's messages in id order; every metadata_filter entry must match."""
        _check_limit(limit)
        sql = f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE scope = ?"
        params: list = [scope]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        if after_id is not None:
            sql += " AND id > ?"
            params.append(after_id)
        if metadata_filter is not None:
            if not isinstance(metadata_filter, dict):
                raise ValueError("metadata_filter must be an object")
            for key, value in metadata_filter.items():
                if not isinstance(key, str) or not _METADATA_KEY.fullmatch(key):
                    raise ValueError(f"invalid metadata key: {key!r}")
                if not isinstance(value, (str, int, float)):
                    raise ValueError(f"metadata_filter value of {key} must be a string or number")
                sql += " AND json_extract(metadata, '$.' || ?) = ?"
                params += (key, value)
        try:
            rows = self._conn().execute(sql + " ORDER BY id LIMIT ?", (*params, limit)).fetchall()
        except OverflowError as error:
            raise ValueError(f"number too large: {error}") from None
        return [message_row(row) for row in rows]
