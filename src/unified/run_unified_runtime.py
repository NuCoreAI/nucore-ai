from __future__ import annotations

import argparse,os
import asyncio
import ctypes
import ctypes.util
import functools, json
import ipaddress
import ssl
import time
import uuid
from pathlib import Path
from typing import Any, Callable, NamedTuple

import websockets
from dotenv import load_dotenv

from unified import plugin_authoring
from unified.attachment_inbox import AttachmentInbox
from unified.models import IntentHandlerResult
from unified.plugin_authoring import search_result_enrichment
from unified.plugin_authoring.handlers import discovery as plugin_authoring_discovery
from unified.provider_dispatch_adapter import ProviderDispatchLLMAdapter
from unified.runtime import DispatchBundle, ToolSetBundle, UnifiedRuntime, resolve_llm_profile
from unified.runtime_config import _load_runtime_config
from unified.provider_clients import resolve_env_placeholder
from unified.plugin_output_root_migration import log_migration_result, migrate_plugin_output_root
from unified.session_store import SessionStore
from unified.dispatch_builder import build_default_dispatch_adapter
from unified.stream_handler import StreamHandler
from unified.tool_set_switch import disabled_target_message, switched_message
from nucore import NuCoreInterface, PromptFormatTypes
from utils import configure_logging, configure_prompt_logging, get_logger, register_secret


logger = get_logger(__name__)

# The backend API has only ever been run with JSON output enabled -- never
# disabled, in this repo's history (the removed --json-output CLI flag's
# default, and the only value any launch config ever passed it).
_BACKEND_API_JSON_OUTPUT = True

# Load secrets/.env directly rather than relying on VS Code's debug-adapter
# "envFile" mechanism -- that only applies when launched via the debugger
# (never from a plain terminal), and only affects the debuggee's own
# environment after launch.json's own ${env:...} substitution has already
# run, so it can't feed CLI arg values either way. Loading it here works
# identically regardless of how this script is started, and never
# overwrites variables already set in the real environment (load_dotenv's
# default behavior).
_default_env_file = Path(__file__).resolve().parents[2] / "secrets" / ".env"
if _default_env_file.exists():
    load_dotenv(_default_env_file)

class EisyUIContext:
    """Class to represent context messages from the Eisy UI.

    One instance per websocket connection -- NOT a shared/global object.
    Concurrent connections used to clobber a single module-level instance's
    ``context``/``message`` (and would have done the same to ``user_id``),
    so each connection (and each REPL invocation) now constructs its own.

    That per-connection scoping is still correct -- it's what keeps two
    customers chatting at the same time from reading/overwriting each
    other's screen -- but it used to mean a reconnect (a new connection,
    hence a brand-new, empty instance) looked exactly like a customer whose
    screen context had vanished, even though nothing about the actual
    customer changed. *session_store*, when given, is the fix: the same
    shared :class:`~session_store.SessionStore` instance already used for
    conversation history (see ``_run_websocket_server``'s
    ``shared_session_store``), used here for its ``get_ui_context``/
    ``set_ui_context`` slot (keyed by :meth:`get_user_id` -- see below) and
    for persisted mode/session state (sections "Mode persistence" and
    ``_SESSION_COMMANDS`` below). ``None`` (the default -- REPL mode, tests,
    or any caller with nothing to share) just disables all of the
    read-through/write-through below; behavior then is exactly what it was
    before any of this existed.

    Identity is keyed by :meth:`get_user_id` **alone** -- not combined with
    ``client_id`` the way an earlier version of this class did. That
    combination was added after a real-world-testing round specifically to
    stop the same logged-in user_id on two different browsers/machines from
    sharing one session; it was reversed after confirming (by direct
    testing) that ``client_id`` is regenerated on every browser refresh --
    keying by it meant a plain page reload already looked like a brand-new
    customer, losing history on every reload. Sharing a session across a
    user's devices is the accepted tradeoff. ``client_id`` is still parsed
    and exposed (:meth:`get_client_id`) for callers that need the live
    value (e.g. ``pair_device``) -- it's just never used as a key anymore.
    """
    def __init__(self, session_store: "SessionStore | None" = None):
        self.context:dict = None
        self.message:str = None
        self.user_id:str | None = None
        self.is_developer:bool | None = None
        self.client_id:str | None = None
        # Sticky active tool set for this connection -- None means "use the
        # runtime's own default" (see UnifiedRuntime.default_tool_set / the
        # runtime config's default_profile_name). Set explicitly either by
        # the /developer or /customer chat command (see process_message) or
        # by UnifiedRuntime.handle_query's returned "active_tool_set" after
        # a model-driven mid-turn switch -- see
        # design/developers/merged-toolsets.md.
        self.active_tool_set: str | None = None
        self._session_store = session_store
        # Which user_id the persisted active tool set has already been
        # restored for this connection -- see restore_persisted_mode. None
        # until the first successful restore attempt.
        self._mode_restored_for: str | None = None
        # What disk is known to currently hold for this user_id's active
        # tool set -- lets flush_active_tool_set skip a redundant write.
        self._persisted_tool_set: str | None = None
        # A recognized /new-session, /sessions, /load-session,
        # /rename-session, /delete-session, /delete-all-sessions, or
        # /compact-session command, recorded by
        # _apply_switch_command_or_return and consumed by
        # _run_once via pop_local_command -- see that method's docstring for
        # why the reply can't be produced synchronously at recognition time.
        self._pending_local_command: tuple[str, str] | None = None

    _SWITCH_COMMANDS = {"/developer": "plugin_authoring", "/customer": "unified"}
    # Session-management commands -- recognized at the same chokepoint as
    # _SWITCH_COMMANDS (both input paths), but they don't map to a tool set
    # the way /developer//customer do, and answering them needs async disk
    # access the synchronous chokepoint doesn't have -- see
    # pop_local_command/_run_once's _handle_session_command.
    _SESSION_COMMANDS = frozenset(
        {
            "/new-session",
            "/sessions",
            "/load-session",
            "/rename-session",
            "/delete-session",
            "/delete-all-sessions",
            "/compact-session",
            "/session-stats",
            "/attachments",
            "/remove-attachment",
        }
    )

    def process_message(
        self, message_data: str, is_target_enabled: Callable[[str], bool] | None = None
    ) -> tuple[str | None, str | None]:
        """
            Process an incoming message from the Eisy UI.
            If it's a context message, store the context and return (None, None).
            If it's a user message, return (message, None) to forward it to the
            runtime as normal, unless it's a /developer//customer switch command --
            see _apply_switch_command_or_return for that case.
            Always keep the last context since the UI sends a context with every user
            interaction with the UI, so the context is always up-to-date for the latest user message.

            :param message_data: The raw JSON string received from the WebSocket, expected to contain a "type" field.
            :param is_target_enabled: Callable checking whether a given tool-set name is enabled on
                this installation (typically UnifiedRuntime.is_tool_set_enabled) -- passed through to
                _apply_switch_command_or_return. None means "treat every target as enabled" (callers
                that don't care, e.g. most existing tests).
            :return: (forward_text, direct_reply) -- at most one is non-None. forward_text is the
                message to dispatch to the runtime this turn; direct_reply is text to deliver straight
                back to the user (a switch confirmation or a "not enabled" error) without dispatching
                anything to the runtime at all. See _apply_switch_command_or_return.

        """
        try:
            message= json.loads(message_data)
            type = message.get("type", "")
            if type == "context":
                self.context = message.get("context", None)
                user = (self.context or {}).get("user") or {}
                # Keep the last known identity fields if a later context
                # payload omits them, rather than clearing them -- safer
                # degradation.
                self.user_id = user.get("username") or self.user_id
                # isDeveloper is a real boolean -- False is a legitimate
                # value that must not be discarded in favor of a stale
                # prior True the way a truthy `or` fallback would.
                if user.get("isDeveloper") is not None:
                    self.is_developer = user.get("isDeveloper")
                self.client_id = (self.context or {}).get("clientId") or self.client_id
                self.message = None
                # Write through to the shared store (if any) so the *next*
                # connection for this same identity -- a reconnect -- can
                # read this back even if it never resends its own context
                # before its first message. See get_user_id/get_context.
                if self._session_store is not None and self.user_id is not None:
                    self._session_store.set_ui_context(self.user_id, self.context)
                return None, None
            if type == "message":
                self.message = message.get("message", None)
                text = self.message.strip() if self.message else None
                return self._apply_switch_command_or_return(text, is_target_enabled)
            logger.warning(f"Received message with unrecognized type: {type}")
            return None, None
        except Exception as e:
            # Not JSON -- a plain string, as every REPL/--query line always
            # is (unlike a WebSocket connection, nothing ever JSON-wraps
            # REPL input). The /developer and /customer commands must be
            # recognized here too, or they only ever work over WebSocket.
            text = message_data.strip() if message_data else None
            return self._apply_switch_command_or_return(text, is_target_enabled)

    def _apply_switch_command_or_return(
        self, text: str | None, is_target_enabled: Callable[[str], bool] | None
    ) -> tuple[str | None, str | None]:
        """If *text* is exactly ``/developer``/``/customer``, apply the
        sticky switch (if the target is enabled) and return a direct reply;
        otherwise return *text* unchanged to be forwarded as the turn's
        query. Shared by both the WebSocket ``"type": "message"`` path and
        the plain-string (REPL/--query) fallback above -- same operation the
        model's own switch_to_developer_mode/switch_to_customer_mode tool
        performs (see design/developers/merged-toolsets.md).

        Returns ``(forward_text, direct_reply)``, at most one non-``None``:

        - Not a recognized switch command: ``(text, None)`` -- forward to
          the runtime unchanged.
        - Recognized, target enabled (or *is_target_enabled* is ``None`` --
          caller doesn't care): applies the sticky switch, returns
          ``(None, switched_message(target))``.
        - Recognized, target NOT enabled: leaves ``active_tool_set``
          unchanged, returns ``(None, disabled_target_message(target))`` --
          the exact wording the model-driven switch tool itself returns, so
          this command "succeed[s], or get[s] back the same kind of error"
          per merged-toolsets.md, never a silent no-op.

        A ``/new-session``/``/sessions``/``/load-session``/
        ``/rename-session``/``/delete-session``/``/delete-all-sessions``/
        ``/compact-session``
        command (with or without a trailing argument) is recognized here too, before the no-argument
        switch-command lookup, but is never answered synchronously: this
        method has no access to the runtime or to disk, both of which the
        reply needs (a session lookup/mutation is async I/O). Instead it's
        recorded on :attr:`_pending_local_command` and this returns
        ``(None, None)`` -- the same "don't forward to the runtime" shape a
        switch command uses -- for ``_run_once`` to pick up via
        :meth:`pop_local_command` and answer asynchronously.
        """
        command, _, rest = (text or "").partition(" ")
        if command in self._SESSION_COMMANDS:
            self._pending_local_command = (command, rest.strip())
            return None, None
        target = self._SWITCH_COMMANDS.get(text)
        if target is None:
            return text, None
        if is_target_enabled is not None and not is_target_enabled(target):
            return None, disabled_target_message(target)
        self.active_tool_set = target
        return None, switched_message(target)

    def pop_local_command(self) -> tuple[str, str] | None:
        """Return and clear the session-management command (if any) recorded
        by :meth:`_apply_switch_command_or_return` this turn -- ``(command,
        arg_text)``, e.g. ``("/load-session", "3")``, or ``None`` if the
        last processed message wasn't one of :attr:`_SESSION_COMMANDS`."""
        pending = self._pending_local_command
        self._pending_local_command = None
        return pending

    def get_context(self)->dict:
        """Get the current context stored in the UI context object.

        Falls back to this identity's last known context in the shared
        session store (see :meth:`get_user_id`/``SessionStore.get_ui_context``)
        when *this* connection hasn't received a context message of its own
        yet -- the gap right after a reconnect, before the client resends
        one -- so a brand-new connection doesn't look like the customer's
        screen is unknown when a prior connection for the same customer
        already recorded one.
        """
        if self.context is not None:
            return self.context
        if self._session_store is not None and self.user_id is not None:
            return self._session_store.get_ui_context(self.user_id)
        return None

    async def restore_persisted_mode(self, is_target_enabled: Callable[[str], bool] | None = None) -> None:
        """Adopt this user's last saved active tool set, once, the first
        time a user_id becomes known on this connection.

        No-ops without a shared session store, without a user_id yet, or
        once already attempted for this connection's current user_id (a
        later context message that doesn't change ``user_id`` must not
        re-run this and clobber an explicit ``/developer``/``/customer``
        typed in between). The saved value only applies when
        ``active_tool_set`` is still ``None`` -- an explicit switch this
        connection always wins -- and only when the target is currently
        enabled (a saved ``plugin_authoring`` on an install that has since
        disabled it is ignored quietly; ``UnifiedRuntime.handle_query``'s
        own backstop also covers this independently).
        """
        if self._session_store is None or self.user_id is None or self._mode_restored_for == self.user_id:
            return
        self._mode_restored_for = self.user_id
        saved = await self._session_store.load_active_tool_set(self.user_id)
        self._persisted_tool_set = saved
        if saved and self.active_tool_set is None and (is_target_enabled is None or is_target_enabled(saved)):
            self.active_tool_set = saved

    async def flush_active_tool_set(self) -> None:
        """Persist the current :attr:`active_tool_set`, if it's changed
        since the last flush (or the last restore). No-ops without a shared
        session store, without a user_id, or without an active tool set to
        save (``None`` means "using the runtime default," nothing to
        remember)."""
        if self._session_store is None or self.user_id is None or self.active_tool_set is None:
            return
        if self.active_tool_set == self._persisted_tool_set:
            return
        await self._session_store.save_active_tool_set(self.user_id, self.active_tool_set)
        self._persisted_tool_set = self.active_tool_set

    def get_message(self)->str:
        """Get the last user message stored in the UI context object."""
        return self.message

    def get_user_id(self) -> str | None:
        """The authenticated user's durable id (an email address), sourced
        from the context payload's ``user.username`` -- used as this
        conversation's session_id instead of a fresh uuid4 per connection,
        so identity (and therefore conversation history) survives a
        reconnect. None if no context carrying one has been seen yet on
        this connection."""
        return self.user_id

    def get_is_developer(self) -> bool | None:
        """Whether the authenticated user is a developer, sourced from the
        context payload's ``user.isDeveloper``. None if no context carrying
        one has been seen yet on this connection."""
        return self.is_developer

    def get_client_id(self) -> str | None:
        """The UI client's id, sourced from the context payload's top-level
        ``clientId``. None if no context carrying one has been seen yet on
        this connection."""
        return self.client_id

    def get_active_tool_set(self) -> str | None:
        """This connection's sticky active tool set, if `/developer`/
        `/customer` has been typed or a mid-turn model-driven switch has
        happened. None means "use the runtime's own default"."""
        return self.active_tool_set

    def set_active_tool_set(self, tool_set_name: str) -> None:
        """Called after a turn that ended in a different tool set than it
        started in (a mid-round model-driven switch), so the *next* turn on
        this connection starts there too -- sticky either way it happens."""
        self.active_tool_set = tool_set_name


def _build_parser() -> argparse.ArgumentParser:
    """Build and return the CLI argument parser for the unified runtime."""
    parser = argparse.ArgumentParser(description="Run standalone unified runtime")
    parser.add_argument(
        "--runtime-config",
        type=str,
        default=None,
        help=(
            "Required path to runtime profile JSON containing top-level 'nucore_runtime'. "
            "(An in-process caller invoking main() directly, rather than through this parser, "
            "may pass an already-parsed dict of that same shape instead -- see "
            "_load_runtime_config's docstring.)"
        ),
    )
    parser.add_argument(
        "--secrets-file",
        type=str,
        default=None,
        help="Optional path to a JSON object of secret key/value pairs (for example API keys)",
    )
    parser.add_argument(
        "--websocket-port",
        type=int,
        default=None,
        help="Run as a WebSocket server on this port instead of interactive REPL mode; "
             "each connection gets its own session, every received message is treated "
             "as a query, and responses stream back over the same connection. Ignored "
             "when --websocket-host is a Unix socket path.",
    )
    parser.add_argument(
        "--websocket-host",
        type=str,
        default="0.0.0.0",
        help="IP address to bind the WebSocket server to over TCP, or a "
             "'unix://<path>' URI to serve over a Unix domain socket at <path> instead "
             "(e.g. 'unix:///tmp/ai-listener'; sufficient on its own to enter WebSocket "
             "server mode, without --websocket-port). Any other value is rejected.",
    )
    parser.add_argument(
        "--websocket-client-id",
        type=int,
        default=None,
        help="Unix socket mode only: required effective UID (checked via getpeereid()) of "
             "the connecting client process. Connections from any other UID are rejected. "
             "Ignored when --websocket-host is a TCP host/IP.",
    )
    parser.add_argument(
        "--ssl-certfile",
        type=str,
        default=None,
        help="Path to a PEM certificate file; with --ssl-keyfile, serves --websocket-port over wss:// instead of ws://.",
    )
    parser.add_argument(
        "--ssl-keyfile",
        type=str,
        default=None,
        help="Path to a PEM private key file; with --ssl-certfile, serves --websocket-port over wss:// instead of ws://.",
    )
    parser.add_argument(
        "--backend-api-classpath",
        type=str,
        default=None,
        help="Backend API class path (e.g., 'iox.IoXWrapper')",
    )
    parser.add_argument(
        "--backend-api-base-url",
        type=str,
        default=None,
        help="Backend API base URL",
    )
    parser.add_argument(
        "--backend-api-username",
        type=str,
        default=None,
        help="Backend API username",
    )
    parser.add_argument(
        "--backend-api-password",
        type=str,
        default=None,
        help="Backend API password",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default=None,
        help="Logger level override (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )
    parser.add_argument(
        "--log-file",
        type=str,
        default=None,
        help="Optional log file path; enables rotating file logs",
    )
    parser.add_argument(
        "--log-json",
        action="store_true",
        help="Enable JSON log output format",
    )
    parser.add_argument(
        "--no-log-console",
        action="store_true",
        help="Disable console log output",
    )
    parser.add_argument(
        "--preferences-dir",
        type=str,
        default=None,
        help=(
            "Directory to store this installation's customer preferences (aliases/events) in. "
            "There is no default and no runtime-config fallback: preferences are unavailable "
            "unless this is set. CLI-only, deliberately -- this is a deployment/host concern "
            "the system controls, not something a customer-supplied runtime config should be "
            "able to redirect (see design/developers/merged-toolsets.md)."
        ),
    )
    parser.add_argument(
        "--prompt-log-file",
        type=str,
        default=None,
        help=(
            "Exact file path for the debug prompt/tool-call log (parent directories are created "
            "if missing). There is no default and no runtime-config fallback: the log is off "
            "unless this is set. CLI-only, deliberately, same reasoning as --preferences-dir."
        ),
    )
    parser.add_argument(
        "--plugin-output-root",
        type=str,
        default=None,
        help=(
            "Allowed root directory for generated plugin scaffolds (the plugin_authoring tool "
            "set). Required when nucore_runtime.plugin_authoring.enabled is true in "
            "--runtime-config; ignored otherwise. There is no runtime-config fallback -- never "
            "read from that file even if a 'plugin_output_root' key is present there. CLI-only, "
            "deliberately, same reasoning as --preferences-dir: this is a deployment/host "
            "concern the system controls, not something a customer-supplied runtime config "
            "should be able to redirect (see design/developers/merged-toolsets.md)."
        ),
    )
    parser.add_argument(
        "--old-plugin-output-root",
        type=str,
        default=None,
        help=(
            "Previous --plugin-output-root location to migrate from, automatically, on this "
            "startup. If the path doesn't exist (e.g. a prior successful migration already "
            "renamed it to '<path>.old'), this is a no-op -- no prompts, no dry-run, migration "
            "runs immediately when needed and startup continues regardless of outcome. A "
            "partial failure leaves this path in place untouched, so the next restart retries "
            "automatically and resumes from whatever already copied over successfully. See "
            "plugin_output_root_migration.py for exactly what 'success' requires."
        ),
    )
    parser.add_argument(
        "--attachment-inbox-dir",
        type=str,
        default=None,
        help=(
            "Folder watched for files a customer uploads to attach to their chat session (for eisy-ai, the "
            "plugin's File Manager folder). Each file is converted to text, attached to the most recently "
            "active signed-in connection's current session, and removed from the folder; a rescan is "
            "triggered by unified.attachment_inbox.notify_uploaded_files() and by every chat turn. Needs "
            "--session-persist-dir, since attachments live with their session. CLI-only, same reasoning as "
            "--preferences-dir."
        ),
    )
    parser.add_argument(
        "--session-persist-dir",
        type=str,
        default=None,
        help=(
            "Directory to persist per-user conversation history (customer and developer modes "
            "kept separately, each supporting multiple named sessions -- /new-session, "
            "/sessions, /load-session, /rename-session, /delete-session, /delete-all-sessions, "
            "/compact-session, /session-stats) "
            "and last-active mode "
            "in. There is no default and no runtime-config fallback: persistence is off, and "
            "every connection is in-memory-only for the process's lifetime, unless this is set. "
            "CLI-only, deliberately, same reasoning as --preferences-dir. Only meaningful in "
            "--websocket-port/--websocket-host server mode -- REPL mode has no authenticated "
            "user_id to persist anything under."
        ),
    )
    return parser


def _load_secrets_file(path: str | Path) -> dict[str, str]:
    """Load a secrets file into a flat ``dict[str, str]``.

    The file must be JSON with a top-level object containing key/value pairs,
    for example:

    {
      "OPENAI_API_KEY": "...",
      "ANTHROPIC_API_KEY": "..."
    }
    """
    file_path = Path(path).expanduser().resolve()
    if not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError(f"Secrets file not found: {file_path}")

    with file_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    if not isinstance(payload, dict):
        raise ValueError("Secrets file must contain a top-level JSON object")

    return {str(key): str(value) for key, value in payload.items() if value is not None}


def _load_backend_api(
    classpath: str | None,
    base_url: str | None,
    username: str | None,
    password: str | None,
    json_output: bool = False,
    poly: Any = None,
) -> Any:
    """Dynamically load and instantiate a backend API class.

    Returns None if classpath is missing, or if neither ``poly`` nor all of
    base_url/username/password are provided.

    Args:
        classpath: Fully qualified class path (e.g., 'iox.IoXWrapper')
        base_url: Backend API base URL
        username: Backend API username
        password: Backend API password
        json_output: Whether to enable JSON output for backend API
        poly: Polyglot interface instance -- alternative to base_url/username/
              password, passed through as-is to the backend API class.

    Returns:
        Instantiated backend API object or None if parameters incomplete.
    """
    if not classpath or not (poly or all([base_url, username, password])):
        return None

    return _load_backend_api_cached(
        classpath=classpath,
        base_url=base_url,
        username=username,
        password=password,
        json_output=bool(json_output),
        poly=poly,
    )


@functools.lru_cache(maxsize=8)
def _load_backend_api_cached(
    *,
    classpath: str,
    base_url: str,
    username: str,
    password: str,
    json_output: bool,
    poly: Any = None,
) -> Any:
    """LRU-cached backend API instantiation.

    Separated from :func:`_load_backend_api` so that repeated calls with the
    same arguments (common in the interactive loop) return the already-
    constructed object without re-importing the module or hitting the network.

    Args:
        classpath:   Fully qualified ``"module.ClassName"`` string.
        base_url:    Backend service base URL.
        username:    Authentication username.
        password:    Authentication password.
        json_output: Whether the backend should return JSON-formatted data.
        poly:        Polyglot interface instance, passed through as-is.

    Raises:
        ValueError: If ``classpath`` is malformed or the class cannot be
                    imported / instantiated.
    """
    # Parse classpath into (module_name, class_name) pair.
    parts = classpath.rsplit(".", 1)
    if len(parts) != 2:
        raise ValueError(
            f"Invalid backend API classpath format: {classpath}. "
            "Expected 'module.ClassName' or 'package.module.ClassName'"
        )

    module_name, class_name = parts
    try:
        module = __import__(module_name, fromlist=[class_name])
        api_class = getattr(module, class_name)
        return api_class(
            base_url=base_url,
            username=username,
            password=password,
            json_output=json_output,
            prompt_format_type=PromptFormatTypes.PROFILE,
            poly=poly,
        )
    except (ImportError, AttributeError) as e:
        raise ValueError(f"Failed to load backend API from {classpath}: {e}")


_TOOL_SET_LABELS = {"unified": "customer", "plugin_authoring": "developer"}

# Sent once per WebSocket connection, immediately on connect (see
# _run_websocket_server's handler) -- conversation history is shared across
# reconnects by user_id, so every new connection is, by default, a
# continuation of whatever the user was already talking about. Italicized
# Markdown rather than raw HTML (e.g. <small>/<sub>) since the actual chatbox
# renderer isn't in this repo and its HTML sanitizing can't be verified.
_SESSION_CONTINUATION_NOTICE = (
    "*This is the continuation of the previous session. If you want to start "
    "a new session, type /new-session.*"
)


async def _deliver_direct_reply(runtime: UnifiedRuntime, text: str) -> None:
    """Send *text* straight back to the user over whatever channel this
    connection uses, without dispatching anything to the runtime. Shared by
    every direct-reply case in ``_run_once``: a ``/developer``/``/customer``
    confirmation, and a session-management command's reply."""
    if runtime.stream_handler is not None:
        await runtime.stream_handler.send_chunk(text, True)
    else:
        print(text)


def _parse_session_id(text: str) -> int | None:
    """A session id is always a small non-negative integer typed by a
    person -- ``str.isdigit()`` rejects empty text, whitespace, a leading
    ``-``, and anything non-numeric in one check."""
    text = text.strip()
    return int(text) if text.isdigit() else None


async def _handle_session_command(
    runtime: UnifiedRuntime, eisy_ui_context: EisyUIContext, command: str, arg_text: str
) -> str:
    """Compute the reply for one of :attr:`EisyUIContext._SESSION_COMMANDS`
    (``/new-session``, ``/sessions``, ``/load-session``, ``/rename-session``,
    ``/delete-session``, ``/delete-all-sessions``, ``/compact-session``, ``/session-stats``). Called from ``_run_once`` after popping the
    command off ``eisy_ui_context`` -- this needs the runtime's
    ``session_store`` and async disk access, neither of which the
    synchronous recognition chokepoint
    (``EisyUIContext._apply_switch_command_or_return``) has.

    Every command replies the same way when there's nothing durable to act
    on: no ``user_id`` yet (not signed in -- a session is nothing without
    one), or persistence not configured on this installation at all.
    """
    user_id = eisy_ui_context.get_user_id()
    tool_set = eisy_ui_context.get_active_tool_set() or runtime.default_tool_set
    mode_label = _TOOL_SET_LABELS.get(tool_set, tool_set)
    store = runtime.session_store

    if user_id is None:
        return "Session management isn't available until you're signed in."
    if not store.persistence_enabled:
        return "Session management isn't enabled on this installation."

    if command == "/new-session":
        previous, new_entry = await store.start_new_session(user_id, tool_set)
        if previous is None:
            return f'Started a new session ("{new_entry["name"]}").'
        return (
            f'Started a new session ("{new_entry["name"]}"). Your previous session '
            f'("{previous.get("name")}", {previous.get("turn_count", 0)} turn(s)) is saved -- '
            "use /sessions to see all your saved sessions."
        )

    if command == "/sessions":
        entries = await store.list_sessions(user_id, tool_set)
        current_id = await store.resolve_current_session_id(user_id, tool_set, durable=True)
        counts = await store.attachment_counts(user_id, tool_set, [e["id"] for e in entries])
        table = SessionStore.format_sessions_table(entries, current_id=current_id, attachment_counts=counts)
        return f"Saved sessions ({mode_label} mode):\n\n{table}"

    if command == "/load-session":
        session_id = _parse_session_id(arg_text)
        if session_id is None:
            return "Usage: /load-session <id> -- see /sessions for ids."
        entry = await store.load_session(user_id, tool_set, session_id)
        if entry is None:
            return f"No session with id {arg_text} in {mode_label} mode. Use /sessions to see your saved sessions."
        history = await store.get_or_load(user_id, tool_set, session_id, durable=True)
        header = f'Switched to session "{entry.get("name")}" ({mode_label} mode).'
        display = SessionStore.format_history_for_display(history, mode_label=mode_label)
        return f"{header}\n\n{display}" if display else f"{header} (No messages saved in it yet.)"

    if command == "/rename-session":
        session_id_text, _, new_name = arg_text.partition(" ")
        session_id = _parse_session_id(session_id_text)
        new_name = new_name.strip()
        if session_id is None or not new_name:
            return "Usage: /rename-session <id> <name>"
        ok = await store.rename_session(user_id, tool_set, session_id, new_name)
        if not ok:
            return (
                f"No session with id {session_id_text} in {mode_label} mode. "
                "Use /sessions to see your saved sessions."
            )
        return f'Renamed session {session_id} to "{new_name}".'

    if command == "/delete-session":
        session_id = _parse_session_id(arg_text)
        if session_id is None:
            return "Usage: /delete-session <id> -- see /sessions for ids."
        result = await store.delete_session(user_id, tool_set, session_id)
        if result is None:
            return f"No session with id {arg_text} in {mode_label} mode. Use /sessions to see your saved sessions."
        deleted, replacement = result
        reply = f'Deleted session {session_id} ("{deleted.get("name")}").'
        if replacement is not None:
            reply += f' That was your current session, so a new one ("{replacement["name"]}") has been started.'
        return reply

    if command == "/delete-all-sessions":
        deleted, replacement = await store.delete_all_sessions(user_id, tool_set)
        if not deleted:
            return f'No saved sessions to delete in {mode_label} mode. Still on "{replacement["name"]}".'
        return (
            f"Deleted {len(deleted)} session(s) in {mode_label} mode. "
            f'Started a new session ("{replacement["name"]}").'
        )

    if command == "/compact-session":
        compacted = await runtime.compact_session(user_id, tool_set, connection_context=eisy_ui_context)
        if not compacted:
            return "*Not enough history yet to compact -- keep chatting a bit more first.*"
        return "*Session history has been compacted.*"

    if command == "/session-stats":
        return await runtime.session_stats(user_id, tool_set, connection_context=eisy_ui_context)

    if command in ("/attachments", "/remove-attachment"):
        attachments = store.attachments
        session_num = await store.resolve_current_session_id(user_id, tool_set, durable=True)
        if command == "/attachments":
            entries = await asyncio.to_thread(attachments.list, user_id, tool_set, session_num)
            return f"Attachments in this session ({mode_label} mode):\n\n{attachments.format_listing(entries)}"
        attachment_id = _parse_session_id(arg_text)
        if attachment_id is None:
            return "Usage: /remove-attachment <id> -- see /attachments for ids."
        removed = await asyncio.to_thread(attachments.remove, user_id, tool_set, session_num, attachment_id)
        if removed is None:
            return f"No attachment with id {arg_text} in this session. Use /attachments to see them."
        return f'Removed attachment {attachment_id} ("{removed.get("name")}").'

    raise AssertionError(f"Unreachable: {command!r} is not in EisyUIContext._SESSION_COMMANDS")


async def _run_once(
    runtime: UnifiedRuntime,
    query: str,
    eisy_ui_context: EisyUIContext,
    session_id: str | None = None,
) -> None:
    """Execute a single query through the runtime and deliver the result.

    ``handle_query`` now returns complete, already-synthesized results --
    when a tool call runs, the runtime produces the final human-readable text
    itself (in the same rich context the tool call was made in) rather than
    handing raw tool results back to the caller to translate. So this
    function only ever needs to deliver ``get_text_output()``; there is no
    separate translation step for it to orchestrate.

    Delivery depends on ``runtime.stream_handler``:
      - ``None``: no handler attached, print ``text_output`` to stdout directly.
      - attached, but nothing streamed live this turn (the profile that
        produced the answer had ``stream`` off, or made a tool call on its
        final round): send the complete ``text_output`` as one chunk.
      - attached and chunks already streamed live this turn: the terminating
        round of ``AgenticLoop`` only ever returns plain text with no tool
        call, so any live chunk means the LLM adapter already streamed that
        exact final answer as it generated -- resending the complete text
        here would duplicate it, so just signal end-of-stream instead.

    Args:
        runtime:          The active :class:`~UnifiedRuntime` instance.
        query:            The user query string to process.
        eisy_ui_context:  This connection's own EisyUIContext (never shared
                           across connections -- see its class docstring).
        session_id:       Fallback session identifier, used only if
                           eisy_ui_context has no durable identity yet (e.g.
                           the client never sent a context message).
    """
    query, direct_reply = eisy_ui_context.process_message(query, runtime.is_tool_set_enabled)
    if direct_reply is not None:
        # A /developer//customer switch command's own confirmation or
        # "not enabled" error -- delivered immediately, without dispatching
        # anything to the runtime this turn (see
        # EisyUIContext._apply_switch_command_or_return).
        await _deliver_direct_reply(runtime, direct_reply)

    # Adopt this user's last saved mode, once per connection, before
    # anything below reads get_active_tool_set() -- a session command
    # (e.g. /sessions) must see the restored mode too, not just a turn
    # that reaches handle_query.
    await eisy_ui_context.restore_persisted_mode(runtime.is_tool_set_enabled)

    try:
        pending = eisy_ui_context.pop_local_command()
        if pending is not None:
            command, arg_text = pending
            reply = await _handle_session_command(runtime, eisy_ui_context, command, arg_text)
            await _deliver_direct_reply(runtime, reply)
            return
        if not query:
            return
        # Prefer the durable user_id over the per-connection fallback --
        # this is what lets identity (and therefore conversation history
        # and UI context -- see get_user_id/get_context) survive a
        # reconnect instead of resetting to a fresh uuid4 every time.
        # client_id is deliberately not part of this anymore -- see
        # EisyUIContext's own docstring for why.
        user_id = eisy_ui_context.get_user_id()
        session_id = user_id or session_id or "default"
        results = await runtime.handle_query(
            query,
            framework_context=eisy_ui_context.get_context(),
            session_id=session_id,
            active_tool_set=eisy_ui_context.get_active_tool_set(),
            connection_context=eisy_ui_context,
            durable_session=bool(user_id),
        )
        if not results:
            return
        if not isinstance(results, list):
            results = [results]
        for result in results:
            if result is None:
                continue
            # Sticky either way a switch happens -- see merged-toolsets.md. The
            # *next* turn on this connection starts wherever this one ended up,
            # whether that came from /developer, /customer, or a mid-round
            # model-driven switch_to_*_mode tool call.
            if isinstance(result, IntentHandlerResult) and isinstance(result.output, dict):
                final_tool_set = result.output.get("active_tool_set")
                if final_tool_set:
                    eisy_ui_context.set_active_tool_set(final_tool_set)
            text_output = result.get_text_output() if isinstance(result, IntentHandlerResult) else (str(result) if result else "Unknown results from the model")
            if runtime.stream_handler is not None:
                if runtime.stream_handler.get_stream_chunk_count() > 0:
                    # Already streamed live during generation -- just close the stream.
                    await runtime.stream_handler.send_chunk("", True)
                else:
                    await runtime.stream_handler.send_chunk(text_output, True)
            else:
                print(text_output)

            # History is now recorded inside UnifiedRuntime itself (handle_query),
            # so every caller gets consistent multi-turn memory without having to
            # replicate this bookkeeping.

        return
    finally:
        # Persist a mode change (explicit /developer//customer, or a
        # mid-turn model-driven switch just applied above) regardless of
        # which exit path was taken.
        await eisy_ui_context.flush_active_tool_set()


async def _handle_turn_exception(exc: Exception, runtime: UnifiedRuntime) -> None:
    """Log *exc* (including a provider error's own ``.body``, e.g.
    Anthropic's ``BadRequestError``, when present) and deliver a short,
    generic notice to the user over whatever channel ``_run_once`` would
    have used -- so one failed turn surfaces its real cause in the log
    instead of a bare "400 Bad Request" status line, and the REPL/WebSocket
    session survives to the next turn instead of crashing outright and
    losing the rest of the conversation.
    """
    body = getattr(exc, "body", None)
    logger.error("unified: turn failed: %s%s", exc, f" | body={body}" if body else "", exc_info=True)
    notice = "Sorry, something went wrong processing that -- please try again."
    if runtime.stream_handler is not None:
        try:
            await runtime.stream_handler.send_chunk(notice, True)
        except Exception:
            pass
    else:
        print(notice)


async def _run_loop(runtime: UnifiedRuntime, eisy_ui_context: "EisyUIContext") -> None:
    """Run an interactive REPL that repeatedly prompts for queries.

    Reads lines from stdin and dispatches each to :func:`_run_once`.  Exits
    cleanly on ``quit`` / ``exit`` (and common variants), ``Ctrl+C``
    (``KeyboardInterrupt``), and ``Ctrl+D`` / pipe-close (``EOFError``).

    The stream handler is reset before every query so per-call state (e.g.
    chunk counters) does not leak between turns.

    Args:
        runtime: The active :class:`~UnifiedRuntime` instance.
        eisy_ui_context: The same instance already passed to this process's
            ``dispatch_factory`` call in ``main`` -- REPL mode has no
            context-message mechanism to ever populate its ``user_id``, but
            it's still the one shared instance, not a second, independent
            one.
    """
    print("Standalone Unified Runtime")
    print("Type 'quit' to exit")
    while True:
        try:
            query = input("\n> ").strip()
        except KeyboardInterrupt:
            # Allow Ctrl+C to terminate the interactive loop immediately.
            logger.info("\nInterrupted. Exiting.")
            break
        except EOFError:
            break

        if not query:
            continue

        # Normalise common shell/debug-console variants of exit commands.
        command = query.casefold().strip().strip("\"'")
        if command in {"quit", "exit", "q", ":q", "quit()", "exit()"} or command.startswith(("quit ", "exit ")):
            break
        # Reset per-call stream handler state before dispatching.
        runtime.reset_stream_handler()
        try:
            await _run_once(runtime, query, eisy_ui_context, session_id="default")
        except asyncio.CancelledError:
            logger.info("\nCancelled. Exiting.")
            break
        except Exception as exc:
            await _handle_turn_exception(exc, runtime)


_UNIX_SOCKET_PREFIX = "unix://"


def _parse_websocket_host(value: str) -> tuple[bool, str]:
    """Parse ``--websocket-host`` into ``(is_unix, host_or_path)``.

    Accepts either a bare IP address (TCP) or a ``unix://<path>`` URI (Unix
    domain socket at ``<path>``). Anything else -- including a bare
    filesystem path with no ``unix://`` prefix -- is rejected, so a typo'd IP
    can't silently fall through to being treated as a socket path.
    """
    if value.startswith(_UNIX_SOCKET_PREFIX):
        path = value[len(_UNIX_SOCKET_PREFIX):]
        if not path:
            raise ValueError(f"--websocket-host {value!r} has no path after '{_UNIX_SOCKET_PREFIX}'")
        return True, path
    try:
        ipaddress.ip_address(value)
    except ValueError:
        raise ValueError(
            f"--websocket-host must be an IP address or a '{_UNIX_SOCKET_PREFIX}<path>' URI, got {value!r}"
        )
    return False, value


_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)


def _get_unix_peer_uid(websocket) -> int | None:
    """Effective UID of the process on the other end of a Unix domain socket
    connection, via the BSD/POSIX ``getpeereid()`` libc call -- this runtime
    targets FreeBSD (eisy), which has no Linux ``SO_PEERCRED``. Returns None
    if the underlying socket isn't reachable (e.g. not actually a Unix
    socket) or the call fails."""
    sock = websocket.transport.get_extra_info("socket")
    if sock is None:
        return None
    euid = ctypes.c_uint32()
    egid = ctypes.c_uint32()
    if _libc.getpeereid(sock.fileno(), ctypes.byref(euid), ctypes.byref(egid)) != 0:
        return None
    return euid.value


class _RawWebSocketAdapter:
    """Adapts a ``websockets`` connection to the small surface
    :meth:`StreamHandler.send_chunk` expects -- ``.client_state.name`` /
    ``await .send_text(...)``, matching Starlette's ``WebSocket`` (what
    ``eisy_ai/chat.py``'s FastAPI path already passes it). Keeps
    ``stream_handler.py`` provider-agnostic instead of teaching it two APIs.
    """

    class _State:
        def __init__(self, name: str) -> None:
            self.name = name

    def __init__(self, websocket) -> None:
        self._websocket = websocket

    @property
    def client_state(self):
        connected = self._websocket.state is websockets.protocol.State.OPEN
        return self._State("CONNECTED" if connected else "DISCONNECTED")

    async def send_text(self, data: str) -> None:
        await self._websocket.send(data)


_CUSTOMER_TOOLS_DIR = Path(__file__).parent / "tools"

# The plugin-lifecycle tools (plus run_shell_command, Stage 6's hardware/USB
# detection) plugin_authoring reuses as-is from the customer tool set (see
# plugin_authoring/dispatch.py's module docstring for why these and not
# the others) -- referenced directly rather than copied, so the two tool
# sets never drift on what these schemas say. tool_plugin_delete.json and
# tool_plugin_configure.json are the two real writes in the list -- the
# rest are read-only or operational.
_PLUGIN_AUTHORING_REUSED_CUSTOMER_TOOLS = (
    "tool_plugin_list_installed.json",
    "tool_plugin_ops.json",
    "tool_plugin_get_capabilities.json",
    "tool_plugin_call.json",
    "tool_diagnostics_run_shell.json",
    "tool_plugin_delete.json",
    "tool_plugin_configure.json",
    "tool_plugin_get_config.json",
    "tool_list_chat_commands.json",
    "tool_read_attachment.json",
)


async def _record_native_search_evidence(
    raw_response: Any, *, ledger: "plugin_authoring.EvidenceLedger", secret_values: list[str]
) -> None:
    """``AgenticLoop``'s ``on_raw_response`` hook for the Claude-native web
    search path: a ``web_search_tool_result`` block never becomes a
    ``ToolCall`` (see ``parse_tool_calls``), so it never reaches
    ``dispatch`` -- this is the only place that ever sees it. Walks every
    such block in *raw_response*'s content, marks ``ledger.web_search_tried``,
    and license-enriches/records each result the same way ``search_web``'s
    fallback path already does (``search_result_enrichment
    .classify_and_record``), so a GitHub-domain result is treated
    identically no matter which path found it."""
    content = raw_response.get("content") if isinstance(raw_response, dict) else None
    for block in content or []:
        if not isinstance(block, dict) or block.get("type") != "web_search_tool_result":
            continue
        ledger.web_search_tried = True
        items = block.get("content")
        if not isinstance(items, list):
            continue  # error shape -- {"type": "web_search_tool_result_error", ...}
        for item in items:
            if isinstance(item, dict) and item.get("type") == "web_search_result":
                await search_result_enrichment.classify_and_record(
                    ledger,
                    tier="web_search",
                    url=item.get("url"),
                    title=item.get("title"),
                    secret_values=secret_values,
                )


def _build_plugin_authoring_tool_set(
    *,
    nucore_interface: NuCoreInterface,
    plugin_output_root: str,
    search_engine: str | None = None,
    search_engine_api_key: str | None = None,
    secret_values: list[str] | None = None,
    provider: str | None = None,
) -> ToolSetBundle:
    """Build the ``plugin_authoring`` tool set's :class:`ToolSetBundle` --
    called from ``main()`` only when ``runtime_config``'s
    ``nucore_runtime.plugin_authoring.enabled`` is true (see
    design/developers/merged-toolsets.md; there is no longer a ``--tool-set``
    CLI flag -- *plugin_output_root* comes from the CLI-only
    ``--plugin-output-root`` flag instead (never from runtime config -- same
    reasoning as ``--preferences-dir``), and *search_engine*/
    *search_engine_api_key* are now the top-level, tool-set-agnostic config
    keys of the same names).

    ``dispatch_factory`` (the bundle's second field) is called at most once
    per connection, lazily, by :class:`UnifiedRuntime` (see that class's own
    docstring) -- this is what gives each connection its own fresh
    ``EvidenceLedger`` (design/developers/impl_plan.md's discovery tools), so
    one user's evidence can never satisfy another's "credible source" check.

    *search_engine* (``"brave"``/``"tavily"``) together with
    *search_engine_api_key* controls whether the Brave/Tavily ``search_web``
    tool is registered. *provider* is the resolved LLM provider for this
    tool set's conversations (``resolve_llm_profile``'s ``"provider"`` key)
    -- when it resolves to ``claude`` and *search_engine* was not explicitly
    given, Claude's own native ``web_search`` server tool is used instead:
    no ``search_web``/no second API key, via *extra_tools*/*on_raw_response*
    on the returned dispatch bundle rather than a ``tool_*.json`` file
    (there is nothing to dispatch -- Anthropic executes it server-side).
    Passing *search_engine* explicitly always wins, on any provider, forcing
    the Brave/Tavily fallback -- today's exact behavior. *secret_values* are
    the literal secret strings (backend password, loaded secrets-file
    values, the search engine key itself) the discovery tools refuse to
    send in an outbound query/fetch.
    """
    web_search_enabled = bool(search_engine and search_engine_api_key)
    native_claude_search = (
        bool(provider) and ProviderDispatchLLMAdapter._normalize(provider) == "claude" and not search_engine
    )

    tool_spec_paths = sorted(
        p for p in plugin_authoring.TOOLS_DIR.glob("tool_*.json") if p.name != "tool_search_web.json"
    ) + [_CUSTOMER_TOOLS_DIR / name for name in _PLUGIN_AUTHORING_REUSED_CUSTOMER_TOOLS]
    if web_search_enabled:
        tool_spec_paths.append(plugin_authoring.TOOLS_DIR / "tool_search_web.json")
    tool_spec_paths.sort()

    def _make_dispatch(eisy_ui_context: "EisyUIContext | None" = None) -> DispatchBundle:
        # plugin_output_root is consumed by list_generated_plugins/
        # read_generated_plugin/generate_plugin_scaffold/install_generated_plugin
        # (design/developers/impl_plan.md Phase 3, plugin_authoring_p4_impl.md).
        # eisy_ui_context, when given, is this connection's own live
        # EisyUIContext -- its bound get_user_id method (not a snapshot) is
        # threaded into configure_developer/generate_plugin_scaffold so they
        # always see this connection's current authenticated identity, even
        # though it's typically still unknown at the moment this factory runs
        # (no context message has necessarily arrived yet).
        ledger = plugin_authoring.EvidenceLedger(web_search_available=web_search_enabled or native_claude_search)
        tool_handlers = plugin_authoring.dispatch.build_tool_handlers(
            ledger=ledger,
            search_engine=search_engine,
            search_engine_api_key=search_engine_api_key,
            secret_values=secret_values or [],
            plugin_output_root=plugin_output_root,
            get_user_id=(eisy_ui_context or EisyUIContext()).get_user_id,
        )
        dispatch = functools.partial(
            plugin_authoring.dispatch.execute_tool, nucore_interface=nucore_interface, tool_handlers=tool_handlers
        )
        if not native_claude_search:
            return DispatchBundle(dispatch=dispatch, turn_prompt_section=ledger.prompt_section)
        extra_tools = [
            {
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": plugin_authoring_discovery.MAX_WEB_SEARCH_QUERIES,
            }
        ]
        on_raw_response = functools.partial(
            _record_native_search_evidence, ledger=ledger, secret_values=secret_values or []
        )
        return DispatchBundle(
            dispatch=dispatch,
            extra_tools=extra_tools,
            on_raw_response=on_raw_response,
            turn_prompt_section=ledger.prompt_section,
        )

    return ToolSetBundle(
        tool_spec_paths=tool_spec_paths,
        dispatch_factory=_make_dispatch,
        system_prompt_builder=plugin_authoring.build_system_prompt_sections,
    )


async def _run_websocket_server(
    nucore_interface: NuCoreInterface,
    llm_adapter,
    runtime_config_source: str | dict[str, Any],
    host: str,
    port: int | None,
    is_unix: bool,
    client_uid: int | None = None,
    ssl_context: ssl.SSLContext | None = None,
    tool_sets: dict[str, ToolSetBundle] | None = None,
    session_persist_dir: str | None = None,
    attachment_inbox_dir: str | None = None,
) -> None:
    """Serve WebSocket connections directly, no HTTP framework involved.

    ``nucore_interface``/``llm_adapter`` are shared across every connection
    (same CLI-configured backend for the life of the process), and so, now,
    is one ``SessionStore`` -- each connection gets its own
    :class:`UnifiedRuntime` and its own :class:`StreamHandler` (own
    websocket target), matching the isolation ``eisy_ai/chat.py`` already
    gives each browser tab for everything except conversation history, which
    is shared and keyed by session id specifically so a reconnecting
    client's history survives instead of starting over empty (this was
    previously a private, per-connection ``SessionStore`` too, which meant a
    reconnect silently lost everything despite ``EisyUIContext.get_user_id``'s
    session id being stable across one -- see ``SessionStore.lock`` for what
    keeps sharing it across connections safe). Dispatch is also per-connection:
    each entry in *tool_sets* hands back a dispatch *factory*, and
    ``UnifiedRuntime`` calls it fresh for each connection rather than sharing
    one dispatch object -- for ``plugin_authoring`` this is what gives each
    connection its own fresh ``EvidenceLedger`` (design/developers/impl_plan.md's
    discovery tools), so one user's evidence never satisfies another's
    "credible source" check.

    ``runtime_config`` is *not* shared, unlike the other two -- it's rebuilt
    fresh per connection (a cheap local JSON read when *runtime_config_source*
    is a path, no network I/O either way) because ``_load_runtime_config``
    bakes a bound ``stream_handler.handle_stream_chunk`` callback directly
    into it (see ``runtime_config.py``'s ``_coerce_runtime_profile``). Reusing
    one shared ``runtime_config`` across connections would mean every
    connection's live token stream gets routed to whichever ``StreamHandler``
    built it first -- one with no websocket attached -- so streaming silently
    no-ops and only the final complete answer (sent separately by
    ``_run_once``) ever reaches the client.

    *runtime_config_source* is whatever ``main()`` resolved ``--runtime-config``
    to -- a path string in the normal CLI case, or an in-process caller's own
    dict (see ``_load_runtime_config``'s docstring). Either way it's re-passed
    to ``_load_runtime_config`` verbatim on every new connection for the
    per-connection ``StreamHandler`` rebind above. One side effect of the
    path case is a free bonus, not the reason this re-read happens: an
    ``enabled``/model edit to the file on disk takes effect for new
    connections without a process restart (see design/developers/
    merged-toolsets.md's "enabled flag" section). A dict source has no disk
    backing to re-read, so it's simply re-coerced identically on every
    connection for the rest of this process's life -- no hot-reload
    equivalent is possible for it, which is an expected trade-off of passing
    a dict directly rather than a limitation to work around.

    ``ssl_context``, when given, serves ``wss://`` instead of ``ws://`` --
    required for clients (e.g. the Eisy UI) that always connect over TLS, the
    way ``eisy_ai/chat.py`` did via its ``certs/`` files.

    ``is_unix`` serves over a Unix domain socket at path ``host`` instead of
    TCP (``port`` is unused in that case). ``client_uid``, when given (Unix
    socket mode only), is checked against each connection's real peer UID via
    ``getpeereid()`` -- connections from any other UID are closed immediately,
    before any query is processed.

    *tool_sets* maps each enabled tool-set name (today: ``"unified"``/
    ``"plugin_authoring"``, whichever ``runtime_config.enabled_profiles``
    says are on) to its own :class:`~unified.runtime.ToolSetBundle` -- see
    ``main()``'s ``_build_plugin_authoring_tool_set`` call and
    ``UnifiedRuntime``'s own docstring for what each one needs.

    *session_persist_dir*, when given (``main()``'s ``--session-persist-dir``),
    makes the shared ``SessionStore`` durable: a user's conversation history
    (and last-active mode) survives a full process restart, not just an
    in-process reconnect, and a user can keep multiple named sessions per
    tool set (``/new-session``/``/sessions``/``/load-session``/
    ``/rename-session``/``/delete-session``/``/delete-all-sessions``/
    ``/compact-session`` -- see ``_handle_session_command``).
    ``None`` (the default) keeps everything exactly as in-memory-only as it
    was before this existed.
    """
    # Shared across every connection -- see this function's own docstring
    # and SessionStore.lock for why (a reconnect must find its history, not
    # start over empty; the lock is what keeps that sharing safe).
    shared_session_store = SessionStore(persist_dir=session_persist_dir)
    await shared_session_store.sweep_orphan_attachments()
    inbox: AttachmentInbox | None = None
    if attachment_inbox_dir:
        if shared_session_store.attachments is None:
            logger.warning("--attachment-inbox-dir needs --session-persist-dir; attachments are disabled")
        else:
            inbox = AttachmentInbox(attachment_inbox_dir, shared_session_store)
            inbox.install(asyncio.get_running_loop())

    async def handler(websocket) -> None:
        if client_uid is not None:
            peer_uid = _get_unix_peer_uid(websocket)
            if peer_uid != client_uid:
                logger.warning(
                    f"Rejecting WebSocket connection: peer uid {peer_uid!r} != expected {client_uid}"
                )
                await websocket.close(code=1008, reason="unauthorized")
                return

        # Fallback only -- used until/unless this connection's own
        # EisyUIContext picks up a durable identity from a context message.
        fallback_session_id = str(uuid.uuid4())
        # shared_session_store (not a fresh, connection-local SessionStore)
        # so this connection's UI-context updates are visible to -- and, on
        # a reconnect, recoverable from -- whatever connection comes next
        # for the same customer. See EisyUIContext's own docstring.
        eisy_ui_context = EisyUIContext(session_store=shared_session_store)
        stream_handler = StreamHandler()
        stream_handler.set_websocket(_RawWebSocketAdapter(websocket))
        runtime_config = _load_runtime_config(
            path=runtime_config_source,
            stream_handler=stream_handler,
        )
        # tool_sets' own dispatch_factory per entry is still called lazily,
        # at most once per connection -- see ToolSetBundle's docstring; this
        # function and UnifiedRuntime itself have no idea what tool-set
        # specific config (output root, search engine, secrets, provider)
        # produced each bundle. The caller (main()) resolves that once.
        runtime = UnifiedRuntime(
            nucore_interface=nucore_interface,
            llm_client=llm_adapter,
            runtime_config=runtime_config,
            session_store=shared_session_store,
            tool_sets=tool_sets,
        )
        runtime.stream_handler = stream_handler
        await stream_handler.send_chunk(_SESSION_CONTINUATION_NOTICE, True)
        inbox_connection = (
            inbox.register(eisy_ui_context, stream_handler, runtime.default_tool_set, runtime.attachment_caps)
            if inbox is not None
            else None
        )
        try:
            async for message in websocket:
                runtime.reset_stream_handler()
                if inbox is not None and inbox_connection is not None:
                    # Pick up anything uploaded since the last turn before this one reads the
                    # session's attachments, and make this the connection uploads go to.
                    inbox_connection.last_active = time.monotonic()
                    await inbox.scan()
                    inbox_connection.busy = True
                try:
                    await _run_once(runtime, message, eisy_ui_context, session_id=fallback_session_id)
                except Exception as exc:
                    # Caught inside the loop, not around it -- one bad turn
                    # (e.g. a provider 400) must not drop the whole
                    # connection; the client should get a notice and be able
                    # to keep chatting.
                    await _handle_turn_exception(exc, runtime)
                finally:
                    if inbox is not None and inbox_connection is not None:
                        inbox_connection.busy = False
                        await inbox.flush_notices(inbox_connection)
        except websockets.ConnectionClosed:
            pass
        finally:
            if inbox is not None and inbox_connection is not None:
                inbox.unregister(inbox_connection)

    if is_unix:
        # Remove a stale socket file left behind by a prior crashed run --
        # asyncio's create_unix_server otherwise fails with "address already
        # in use" even though nothing is actually listening on it.
        if os.path.exists(host):
            os.remove(host)
        logger.info(f"WebSocket server listening on unix socket {host} ({'wss' if ssl_context else 'ws'}://)")
        server_cm = websockets.unix_serve(handler, path=host, ssl=None)# ssl_context)
    else:
        logger.info(f"WebSocket server listening on {host}:{port} ({'wss' if ssl_context else 'ws'}://)")
        server_cm = websockets.serve(handler, host, port, ssl=ssl_context)

    async with server_cm:
        if is_unix:
            # The socket file is created by the bind() above with a default
            # mode governed by umask (often world-readable/writable), and on
            # BSD (FreeBSD/eisy) its group is inherited from the containing
            # directory rather than the process's own primary group. Force
            # both explicitly so the socket ends up owned by, and readable/
            # writable only by, this process's own uid/primary gid.
            os.chown(host, os.getuid(), os.getgid())
            os.chmod(host, 0o660)
        await asyncio.Future()  # run forever, until KeyboardInterrupt/CancelledError


# Module-level reference to the backend API instance; populated in main() so
# that it can be inspected from a debugger or extended tests without re-running
# the full startup sequence.
nucore_interface: NuCoreInterface = None


def main(args:Any=None, poly=None) -> None:
    """CLI entry point: parse arguments, configure logging, and start the runtime.

    Startup sequence:
    1. Parse CLI arguments.
    2. Configure the shared logger (level, file, JSON, console).
    3. Resolve the runtime profile path.
    4. Load the runtime profile and build the LLM dispatch adapter.
    5. Instantiate the backend API (``nucore_interface``).
    6. Construct :class:`~UnifiedRuntime` and enter the interactive REPL
       (``--websocket-port``/``--websocket-host`` instead serve WebSocket
       connections, returning before this step).
    7. Shut down the runtime on exit regardless of how it terminates.
    """
    if args is None:
        args = _build_parser().parse_args()

    log_config = configure_logging(
        level=args.log_level,
        log_file=args.log_file,
        json_output=True if args.log_json else None,
        console=False if args.no_log_console else None,
        force=True,
    )
    logger.debug("Logging initialized", extra={"log_config": log_config})

    # args.runtime_config is normally a path string (the only thing argparse
    # can ever produce from real argv) -- but an in-process caller invoking
    # main() directly (never a real CLI subprocess, which only ever carries
    # strings across its argv boundary) may pass an already-built dict
    # instead, skipping the "write it to a temp file just to point a path at
    # it" round trip. runtime_config_source carries whichever form was given,
    # all the way down to _load_runtime_config and (websocket mode only)
    # _run_websocket_server's per-connection reload -- see that function's
    # own docstring for why a dict source means no per-connection hot-reload.
    if isinstance(args.runtime_config, dict):
        runtime_config_source: str | dict[str, Any] = args.runtime_config
    elif args.runtime_config:
        runtime_config_path = Path(args.runtime_config).expanduser().resolve()
        if not runtime_config_path.exists() or not runtime_config_path.is_file():
            raise FileNotFoundError(f"Runtime profile file not found: {runtime_config_path}")
        runtime_config_source = str(runtime_config_path)
    else:
        raise ValueError(
            "--runtime-config is required and must point to a JSON file with top-level "
            "'nucore_runtime' (or, for an in-process caller, be a dict of that same shape)"
        )
    secrets_env = _load_secrets_file(args.secrets_file) if args.secrets_file else None

    # One StreamHandler instance covers both roles: per-request LLM token
    # streaming (wired into runtime_config below, gated per-profile by each
    # profile's own 'stream' key) and final-response delivery in _run_once --
    # stdout print in REPL mode, or a per-connection WebSocket target in
    # --websocket-port mode (set separately per connection in
    # _run_websocket_server).
    stream_handler = StreamHandler()

    # This load is used both to build the LLM dispatch adapter's provider
    # clients (below) and as UnifiedRuntime's own config.
    runtime_config = _load_runtime_config(
        path=runtime_config_source,
        stream_handler=stream_handler,
    )

    # --prompt-log-file is CLI-only (no runtime-config fallback, no default
    # path) -- its mere presence is the only on/off switch now; see
    # configure_prompt_logging's own docstring and design/developers/
    # merged-toolsets.md.
    configure_prompt_logging(args.prompt_log_file)

    # Build the LLM dispatch adapter from the resolved config.
    llm_adapter = build_default_dispatch_adapter(runtime_config, env=secrets_env)

    # launch.json's ${env:...} substitution can't see envFile-provided values (they're
    # injected into this process's own environment only after VS Code has already
    # resolved args) -- so launch.json leaves these blank and we fall back to
    # os.environ here instead, which envFile does correctly populate.
    backend_api_username = args.backend_api_username or os.environ.get("BACKEND_API_USER_NAME")
    backend_api_password = args.backend_api_password or os.environ.get("BACKEND_API_PASSWORD")

    # plugin_authoring: neither brave nor tavily is treated as the implied
    # default when runtime config's 'search_engine' is unset.
    # search_engine_api_key is a top-level config key (see runtime_config.py),
    # resolved via the same "${ENV_VAR}" convention api_key already uses --
    # never a literal secret in the file itself
    # (design/developers/merged-toolsets.md).
    search_engine = runtime_config.get("search_engine")
    env_map = secrets_env or dict(os.environ)
    search_engine_api_key = resolve_env_placeholder(runtime_config.get("search_engine_api_key"), env_map)
    # The resolved provider for plugin_authoring's own conversations (not
    # necessarily the dispatch adapter's overall default_provider, which
    # comes from a different runtime_config key -- see resolve_llm_profile's
    # docstring) -- plugin_authoring's native-vs-fallback web search
    # selection needs this before _build_plugin_authoring_tool_set runs.
    provider = resolve_llm_profile(runtime_config, preferred_key="plugin_authoring").get("provider")
    # Literal secret values the discovery tools refuse to send in an
    # outbound query/fetch -- never put these in a search query or a log.
    secret_values = [
        v
        for v in (
            backend_api_password,
            *(secrets_env.values() if secrets_env else ()),
            search_engine_api_key,
        )
        if v
    ]
    for secret in secret_values:
        register_secret(secret)

    global nucore_interface
    nucore_interface = _load_backend_api(
        classpath=args.backend_api_classpath,
        base_url=args.backend_api_base_url,
        username=backend_api_username,
        password=backend_api_password,
        json_output=_BACKEND_API_JSON_OUTPUT,
        poly=poly,
    )

    if nucore_interface is None:
        raise ValueError("Backend API failed to load. Please check your parameters and try again.")

    # --preferences-dir is CLI-only (no runtime-config fallback) -- see that
    # flag's own help text. No default: preferences (aliases/events) are
    # simply unavailable for an installation that hasn't set it.
    nucore_interface.preferences_dir = args.preferences_dir

    websocket_is_unix, websocket_host = _parse_websocket_host(args.websocket_host)

    # Resolved once, regardless of mode -- both the websocket server and the
    # REPL path below need the same tool_sets mapping, and neither needs to
    # know what went into producing it. There is no longer a --tool-set
    # flag: which tool sets exist and are reachable is entirely a function
    # of runtime_config's own profiles and their 'enabled' flags (see
    # runtime_config.py / merged-toolsets.md). --plugin-output-root is the
    # one exception, CLI-only same as --preferences-dir -- never read from
    # runtime_config even if present there.
    # "unified" needs no explicit entry -- UnifiedRuntime falls back to its
    # own customer-facing default when it's absent from this dict.
    tool_sets: dict[str, ToolSetBundle] = {}
    plugin_authoring_profile = runtime_config["nucore_runtime"].get("plugin_authoring")
    if plugin_authoring_profile is not None and plugin_authoring_profile.get("enabled"):
        if not args.plugin_output_root:
            raise ValueError(
                "--plugin-output-root is required when nucore_runtime.plugin_authoring.enabled "
                "is true -- the tool set refuses to start without an allowed output root"
            )
        if args.old_plugin_output_root:
            old_plugin_output_root = Path(args.old_plugin_output_root)
            if old_plugin_output_root.exists():
                migration_result = asyncio.run(migrate_plugin_output_root(
                    nucore_interface, old_plugin_output_root, Path(args.plugin_output_root)
                ))
                log_migration_result(migration_result)
        tool_sets["plugin_authoring"] = _build_plugin_authoring_tool_set(
            nucore_interface=nucore_interface,
            plugin_output_root=args.plugin_output_root,
            search_engine=search_engine,
            search_engine_api_key=search_engine_api_key,
            secret_values=secret_values,
            provider=provider,
        )
        try:
            # refresh the directory permissions for the plugin output root
            asyncio.run(nucore_interface.refresh_eisy_ai_permissions())
        except Exception as e:
            logger.error(f"Failed to refresh Eisy AI permissions: {e}")


    if args.websocket_port or websocket_is_unix:
        # Native WebSocket server mode: this process itself is the server --
        # no external HTTP framework, no caller-supplied connection object.
        # nucore_interface is shared across every connection for the life of
        # the process, so it's shut down exactly once here -- never per
        # connection (see _run_websocket_server's docstring).
        if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
            raise ValueError("--ssl-certfile and --ssl-keyfile must be given together")
        ssl_context = None
        if args.ssl_certfile and args.ssl_keyfile:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.load_cert_chain(args.ssl_certfile, args.ssl_keyfile)

        logger.info("Starting native WebSocket server; responses stream per connection.")
        try:
            asyncio.run(_run_websocket_server(
                nucore_interface, llm_adapter, runtime_config_source,
                websocket_host, args.websocket_port,
                websocket_is_unix,
                client_uid=args.websocket_client_id if websocket_is_unix else None,
                ssl_context=ssl_context,
                tool_sets=tool_sets,
                session_persist_dir=args.session_persist_dir,
                attachment_inbox_dir=args.attachment_inbox_dir,
            ))
        except KeyboardInterrupt:
            logger.warning("\nInterrupted. Exiting.")
        finally:
            nucore_interface.shutdown()
        return

    # Built once and reused in both branches below -- plugin_authoring's
    # tools (configure_developer, generate_plugin_scaffold) need the exact
    # same instance any dispatch factory bound get_user_id to, not a second,
    # independent one; UnifiedRuntime itself now calls each tool set's own
    # dispatch_factory lazily (see ToolSetBundle's docstring), passing this
    # same connection_context through each time.
    eisy_ui_context = EisyUIContext()
    runtime = UnifiedRuntime(
        nucore_interface=nucore_interface,
        llm_client=llm_adapter,
        runtime_config=runtime_config,
        tool_sets=tool_sets,
    )
    runtime.stream_handler = stream_handler
    logger.info("Unified runtime initialized")

    # Interactive REPL mode.
    try:
        asyncio.run(_run_loop(runtime, eisy_ui_context))
    except KeyboardInterrupt:
        logger.warning("\nInterrupted. Exiting.")
    finally:
        runtime.shutdown()


if __name__ == "__main__":
    main()
