"""``read_attachment`` -- lets the model read a file the customer attached to
the current session.

Tool handlers only receive ``(nucore_interface, args)``, with no notion of
whose session this is. ``UnifiedRuntime.handle_query`` therefore publishes the
turn's scope in a :class:`~contextvars.ContextVar` for the duration of the
turn; asyncio tasks copy their context, so the agentic loop's tool calls see it.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from nucore import NuCoreInterface

from ..attachments import DEFAULT_READ_CHARS, AttachmentError, AttachmentStore


@dataclass
class AttachmentScope:
    store: AttachmentStore
    user_id: str
    tool_set: str
    session_num: int


current_scope: ContextVar[AttachmentScope | None] = ContextVar("attachment_scope", default=None)


async def read_attachment(nucore_interface: NuCoreInterface, args: dict[str, Any]) -> Any:
    scope = current_scope.get()
    if scope is None:
        return {"error": "attachments aren't available in this conversation"}
    try:
        attachment_id = int(args.get("id"))
        offset = int(args.get("offset") or 0)
        length = int(args.get("length") or DEFAULT_READ_CHARS)
    except (TypeError, ValueError):
        return {"error": "id (and offset/length, if given) must be integers"}
    try:
        return await asyncio.to_thread(
            scope.store.read, scope.user_id, scope.tool_set, scope.session_num, attachment_id, offset, length
        )
    except AttachmentError as exc:
        return {"error": str(exc)}
