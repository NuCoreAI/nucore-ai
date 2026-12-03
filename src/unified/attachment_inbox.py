"""Upload inbox: files dropped into a watched folder are attached to the
active chat session and then removed from the folder.

For eisy-ai the folder is the plugin's File Manager ``files/`` directory, and
the plugin's ``FILES`` event handler calls :func:`notify_uploaded_files`. The
event only says "something changed", so every notification (and every chat
turn) simply rescans the folder -- which also covers files that were already
there at startup, uploads made before anyone had chatted, and half-finished
batches, none of which a replay of the event's change log would handle.

An upload carries no user identity, so it goes to the most recently active
signed-in chat connection's current session. With no such connection the
files stay in the folder and are picked up on the next chat turn.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from utils import get_logger

from .attachment_blocks import AttachmentCaps
from .attachments import AttachmentError
from .session_store import SessionStore

logger = get_logger(__name__)

SETTLE_SECONDS = 1.5

_inbox: "AttachmentInbox | None" = None


def notify_uploaded_files() -> bool:
    """Thread-safe: ask the running chat runtime to rescan its upload folder.
    ``False`` if no runtime is up yet -- the files are then picked up at the
    next chat turn instead."""
    inbox = _inbox
    return inbox.notify() if inbox is not None else False


@dataclass
class InboxConnection:
    context: object
    stream_handler: object
    default_tool_set: str
    # What the model behind a tool set can be shown natively -- decides whether an
    # image (or a PDF with no text) can be accepted.
    capabilities: Callable[[str], AttachmentCaps] | None = None
    last_active: float = field(default_factory=time.monotonic)
    busy: bool = False
    notices: list[str] = field(default_factory=list)


class AttachmentInbox:
    def __init__(self, directory: str | Path, session_store: SessionStore) -> None:
        self._dir = Path(directory)
        self._store = session_store
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connections: list[InboxConnection] = []
        self._lock: asyncio.Lock | None = None
        # (mtime, size) of files already handled -- rejected, or ingested but
        # not deletable -- so they aren't reported or ingested again.
        self._handled: dict[str, tuple[float, int]] = {}
        self._rescan_pending = False
        self._dirty = False

    def install(self, loop: asyncio.AbstractEventLoop) -> None:
        """Make this the process-wide inbox :func:`notify_uploaded_files` reaches."""
        global _inbox
        self._loop = loop
        self._lock = asyncio.Lock()
        _inbox = self
        if self._dirty:
            self._dirty = False
            loop.create_task(self.scan())

    def register(
        self,
        context: object,
        stream_handler: object,
        default_tool_set: str,
        capabilities: Callable[[str], AttachmentCaps] | None = None,
    ) -> InboxConnection:
        connection = InboxConnection(context, stream_handler, default_tool_set, capabilities)
        self._connections.append(connection)
        return connection

    def unregister(self, connection: InboxConnection) -> None:
        if connection in self._connections:
            self._connections.remove(connection)

    def notify(self) -> bool:
        loop = self._loop
        if loop is None or loop.is_closed():
            self._dirty = True
            return False
        asyncio.run_coroutine_threadsafe(self.scan(), loop)
        return True

    async def flush_notices(self, connection: InboxConnection) -> None:
        notices, connection.notices = connection.notices, []
        for notice in notices:
            try:
                await connection.stream_handler.send_chunk(notice, True)
            except Exception:
                logger.warning("attachment_inbox: couldn't deliver a notice", exc_info=True)

    def _target(self) -> InboxConnection | None:
        candidates = [c for c in self._connections if c.context.get_user_id()]
        return max(candidates, key=lambda c: c.last_active, default=None)

    def _collect(self) -> tuple[list[tuple[Path, float, int]], bool]:
        """Regular, settled files under the folder, oldest first; and whether
        any were skipped for still being written."""
        if not self._dir.is_dir():
            return [], False
        root = os.path.realpath(self._dir)
        found: list[tuple[Path, float, int]] = []
        unsettled = False
        now = time.time()
        for current, _dirs, names in os.walk(self._dir, followlinks=False):
            for name in names:
                path = Path(current) / name
                try:
                    if path.is_symlink() or not os.path.realpath(path).startswith(root + os.sep):
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                if self._handled.get(str(path)) == (stat.st_mtime, stat.st_size):
                    continue
                if now - stat.st_mtime < SETTLE_SECONDS:
                    unsettled = True
                    continue
                found.append((path, stat.st_mtime, stat.st_size))
        found.sort(key=lambda item: item[1])
        return found, unsettled

    def _schedule_rescan(self) -> None:
        if self._rescan_pending or self._loop is None:
            return
        self._rescan_pending = True

        def _fire() -> None:
            self._rescan_pending = False
            asyncio.ensure_future(self.scan())

        self._loop.call_later(SETTLE_SECONDS + 0.5, _fire)

    async def scan(self) -> None:
        if self._lock is None:
            return
        async with self._lock:
            try:
                await self._scan_locked()
            except Exception:
                logger.warning("attachment_inbox: scan failed", exc_info=True)

    async def _scan_locked(self) -> None:
        target = self._target()
        attachments = self._store.attachments
        if target is None or attachments is None:
            return
        files, unsettled = await asyncio.to_thread(self._collect)
        if unsettled:
            self._schedule_rescan()
        if not files:
            return
        user_id = target.context.get_user_id()
        tool_set = target.context.get_active_tool_set() or target.default_tool_set
        session_num = await self._store.resolve_current_session_id(user_id, tool_set, durable=True)
        caps = target.capabilities(tool_set) if target.capabilities is not None else AttachmentCaps()

        attached: list[str] = []
        problems: list[str] = []
        for path, mtime, size in files:
            try:
                entry = await asyncio.to_thread(
                    attachments.add, user_id, tool_set, session_num, path, path.name, caps
                )
            except AttachmentError as exc:
                self._handled[str(path)] = (mtime, size)
                problems.append(str(exc))
                continue
            except Exception:
                logger.warning("attachment_inbox: attaching %s failed", path.name, exc_info=True)
                self._handled[str(path)] = (mtime, size)
                problems.append(f"{path.name}: couldn't be attached")
                continue
            label = f"{entry['name']} ({entry['note']})" if entry.get("note") else entry["name"]
            attached.append(f"[{entry['id']}] {label}")
            try:
                await asyncio.to_thread(path.unlink)
            except OSError:
                logger.warning("attachment_inbox: couldn't remove %s after attaching it", path, exc_info=True)
                self._handled[str(path)] = (mtime, size)

        lines = []
        if attached:
            lines.append(
                "*Attached to this session: " + ", ".join(attached) + ". Use /attachments to list them or "
                "/remove-attachment <id> to remove one.*"
            )
        if problems:
            lines.append("*Couldn't attach (left in the File Manager): " + "; ".join(problems) + ".*")
        if lines:
            target.notices.append("\n".join(lines))
            if not target.busy:
                await self.flush_notices(target)
