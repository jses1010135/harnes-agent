"""Sessions: their titles (D14) and the user's instructions kept in L3's memory (D15)."""

from __future__ import annotations  # the method list() is no type

import asyncio
import logging
from weakref import WeakValueDictionary

from agentloop.events import EventHub
from agentloop.llm.client import LLMClient
from agentloop.mcp.state_store import StateStore, StateUnavailable
from agentloop.models import ApiError, now, shown

log = logging.getLogger(__name__)

NEW_TITLE = "新對話"
TITLE_LENGTH = 20
_PROVISIONAL_LENGTH = 40
_PROVISIONAL = "title_provisional"  # in the meta, while the title is the prompt's beginning
_TITLE_SYSTEM = (
    f"為使用者的這個任務取一個 {TITLE_LENGTH} 字以內的標題。只回答標題本身，不加引號或標點。")
_PAGE = 100
_RESULT = 2_000  # characters of a result that are kept in the memory


def _scope(session_id: str) -> str:
    return f"session:{session_id}"


class SessionService:
    def __init__(self, store: StateStore, llm: LLMClient, hub: EventHub):
        self._store = store
        self._llm = llm
        self._hub = hub
        self._titles: set[asyncio.Task] = set()
        # Held from reading a session's meta to writing it.
        self._naming: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Held from reading a session's summary to publishing it, so that the last one is the newest.
        self._publishing: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def _session(self, session_id: str) -> dict:
        session = await self._store.session_get(session_id)
        if session is None:
            raise ApiError(404, f"no session: {session_id}")
        return {**session, "title": session["meta"].get("title")}  # as in the summaries

    async def create(self) -> dict:
        session_id = await self._store.session_create(
            {"title": NEW_TITLE, "title_source": "auto"})
        await self.publish(session_id)
        return await self._session(session_id)

    async def list(self) -> list[dict]:
        """Most recently updated first; each item is also session.updated's data."""
        return await self._store.session_list()

    async def summary(self, session_id: str) -> dict | None:
        return next((s for s in await self._store.session_list()
                     if s["session_id"] == session_id), None)

    async def publish(self, session_id: str) -> None:
        """session.updated on /events. A failure to read the summary is only logged."""
        async with self._publishing.setdefault(session_id, asyncio.Lock()):
            try:
                summary = await self.summary(session_id)
            except Exception as error:
                log.warning("session %s: no summary to publish: %s", session_id, error)
                return
            if summary is not None:
                self._hub.publish_session(summary)

    async def get(self, session_id: str) -> dict:
        session = await self._session(session_id)
        runs = await self._store.run_list(session_id)
        return {"session": session, "runs": [shown(run) for run in runs]}

    async def patch(self, session_id: str, title: str) -> dict:
        await self._name(session_id, title, "user")
        await self.publish(session_id)
        return await self._session(session_id)

    async def _name(self, session_id: str, title: str, source: str = "auto",
                    *, provisional: bool = False) -> bool:
        """Set the title. One of L2's own only if the session has none better: False if so."""
        async with self._naming.setdefault(session_id, asyncio.Lock()):
            meta = (await self._session(session_id))["meta"]
            if source == "auto" and not self._untitled(meta, provisional=not provisional):
                return False
            named = {**meta, "title": title, "title_source": source, _PROVISIONAL: provisional}
            if not provisional:
                del named[_PROVISIONAL]
            await self._store.session_update(session_id, named)
            return True

    @staticmethod
    def _untitled(meta: dict, *, provisional: bool = True) -> bool:
        """Whether neither the user nor L2 has given it a title. provisional: a provisional
        one is none either."""
        return meta.get("title_source") == "auto" and (
            meta.get("title") == NEW_TITLE or provisional and bool(meta.get(_PROVISIONAL)))

    async def title_from(self, session_id: str, prompt: str) -> None:
        """The beginning of the first prompt as the title, until auto_title has a better one.
        Never raises; whoever calls this publishes the session."""
        line = " ".join(prompt.split())
        if not line:
            return
        if len(line) > _PROVISIONAL_LENGTH:
            line = line[:_PROVISIONAL_LENGTH] + "…"
        try:
            await self._name(session_id, line, provisional=True)
        except Exception as error:
            log.warning("session %s: no provisional title: %r", session_id, error)

    async def messages(self, session_id: str) -> list[dict]:
        await self._session(session_id)
        found, after = [], None
        while True:
            page = await self._store.memory_list(
                _scope(session_id), metadata_filter={"source": "user"}, after_id=after,
                limit=_PAGE)
            found += page
            if len(page) < _PAGE:
                break
            after = page[-1]["id"]
        return [{"content": m["content"], "run_id": m["metadata"].get("run_id"),
                 "message_kind": m["metadata"].get("message_kind"),
                 "ts": m["metadata"].get("ts")} for m in found]

    async def save_instruction(
        self, session_id: str, run_id: str, text: str, message_kind: str
    ) -> bool:
        """Keep what the user said (D15). False if it could not be kept."""
        metadata = {"source": "user", "run_id": run_id, "message_kind": message_kind,
                    "ts": now()}
        try:
            await self._store.memory_write(_scope(session_id), text, "event", metadata)
        except Exception as error:
            log.warning("session %s: the user's %s was not kept: %s",
                        session_id, message_kind, error)
            return False
        return True

    async def save_result(self, session_id: str, run_id: str, text: str) -> bool:
        """Keep a summary of a run's result (D15), unless that has been done. False if it
        cannot be kept. StateUnavailable if that is not known: it is to be tried again."""
        metadata = {"source": "result", "run_id": run_id}
        try:
            if not await self._store.memory_list(
                    _scope(session_id), metadata_filter=metadata, limit=1):
                await self._store.memory_write(
                    _scope(session_id), text[:_RESULT], metadata=metadata)
        except StateUnavailable:
            raise
        except Exception as error:
            log.warning("session %s: the result of run %s was not kept: %s",
                        session_id, run_id, error)
            return False
        return True

    def start_auto_title(self, session_id: str, prompt: str) -> None:
        """auto_title in the background; shutdown() cancels it."""
        task = asyncio.create_task(self.auto_title(session_id, prompt))
        self._titles.add(task)
        task.add_done_callback(self._titles.discard)

    async def auto_title(self, session_id: str, prompt: str) -> None:
        """A short title for a session that has none yet. Never raises: a title that could
        not be made is left to the session's next completed run."""
        try:
            if not self._untitled((await self._session(session_id))["meta"]):
                return
            response = await self._llm.complete(
                system=_TITLE_SYSTEM, messages=[{"role": "user", "content": prompt}],
                tools=[], effort="low")
            title = "".join(b["text"] for b in response["content"] if b["type"] == "text")
            title = title.strip().strip("「」\"'").strip()[:TITLE_LENGTH]
            if title and await self._name(session_id, title):  # else named meanwhile
                await self.publish(session_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # FakeLLM's used-up script is an AssertionError
            log.warning("session %s: no title: %r", session_id, error)

    async def wait_idle(self) -> None:
        """Until the titles being made are done (tests)."""
        while self._titles:
            await asyncio.gather(*self._titles, return_exceptions=True)
            await asyncio.sleep(0)  # gather does not yield for tasks done already

    async def shutdown(self) -> None:
        for task in self._titles:
            task.cancel()
        await asyncio.gather(*self._titles, return_exceptions=True)
