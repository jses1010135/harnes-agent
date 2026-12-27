"""The index worker: the handler of each job kind (D15)."""

from collections.abc import Awaitable, Callable

from agentknow.app.pipeline import Ctx
from agentknow.modules.code.index import handle_index_file, handle_index_repo
from agentknow.modules.db.index import handle_introspect_db
from agentknow.modules.docs.index import handle_index_doc, handle_index_docs

Handler = Callable[[Ctx, dict], Awaitable[None]]

HANDLERS: dict[str, Handler] = {
    "index_repo": handle_index_repo,
    "index_file": handle_index_file,
    "index_docs": handle_index_docs,
    "index_doc": handle_index_doc,
    "introspect_db": handle_introspect_db,
}
