"""The SSE endpoints: a run's events (with replay) and the session summaries."""

import contextlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException
from sse_starlette import EventSourceResponse, ServerSentEvent

from agentloop.mcp.state_store import StateError, StateUnavailable

logger = logging.getLogger(__name__)

PING_SECONDS = 15
_MAX_ID_DIGITS = 18  # what still fits the store's 64-bit integers


def _message(event: dict) -> ServerSentEvent:
    # A transient event has no seq and so no id: the client's Last-Event-ID stays put.
    seq = event["seq"]
    return ServerSentEvent(
        data=json.dumps(event, ensure_ascii=False), id=None if seq is None else str(seq))


def _session_updated(summary: dict) -> dict:
    latest = summary.get("latest_run") or {}
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return {"seq": None, "run_id": latest.get("run_id"), "type": "session.updated", "ts": now,
            "data": summary}


async def _stream(source: AsyncIterator[dict], wrap=None) -> AsyncIterator[ServerSentEvent]:
    # aclosing: the subscription is dropped as soon as the client is gone.
    async with contextlib.aclosing(source):
        try:
            async for item in source:
                yield _message(item if wrap is None else wrap(item))
        except StateError as error:  # the headers are sent: end here, the client reconnects
            logger.warning("event stream ended: %s", error)


def _after_seq(last_event_id: str | None) -> int:
    """Where to replay from: 0 without the header, 400 for anything but a seq."""
    if not last_event_id:
        return 0
    if not (last_event_id.isascii() and last_event_id.isdigit()
            and len(last_event_id) <= _MAX_ID_DIGITS):
        raise HTTPException(400, "Last-Event-ID must be a non-negative integer")
    return int(last_event_id)


def mount(app: FastAPI, services) -> None:
    @app.get("/runs/{run_id}/events")
    async def run_events(
        run_id: str, last_event_id: str | None = Header(None),
    ) -> EventSourceResponse:
        after_seq = _after_seq(last_event_id)
        try:
            run = await services.store.run_get(run_id)
        except StateUnavailable as error:
            raise HTTPException(503, error.message) from None
        if run is None:
            raise HTTPException(404, f"no run: {run_id}")
        return EventSourceResponse(
            _stream(services.events.subscribe(run_id, after_seq)), ping=PING_SECONDS)

    @app.get("/events")
    async def session_events() -> EventSourceResponse:
        if not await services.store.available():
            raise HTTPException(503, "the state store is unavailable")
        return EventSourceResponse(
            _stream(services.events.subscribe_sessions(), _session_updated), ping=PING_SECONDS)
