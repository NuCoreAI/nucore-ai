"""``UnifiedRuntime`` -- the runtime: a genuine multi-turn agentic
tool-calling loop, invoked by ``run_unified_runtime.py``'s ``_run_once``/
``_run_loop``.

Supports more than one tool set (today: ``unified``/customer and
``plugin_authoring``) live on the same runtime, switching which one services
a turn via an explicit ``active_tool_set`` argument to :meth:`handle_query`
and/or mid-turn via the ``switch_to_developer_mode``/``switch_to_customer_mode``
tools -- see ``design/developers/merged-toolsets.md`` for the full design.
"""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, NamedTuple

from .adapters import LLMAdapter
from .models import ConversationTurn, IntentHandlerResult
from .provider_dispatch_adapter import ProviderDispatchLLMAdapter
from .session_store import SessionStore
from nucore import NuCoreInterface

from .dispatch import execute_tool
from .history_compaction import _COMPACTED_QUERY_LABEL, _history_tokens, maybe_compact_history
from .attachment_blocks import AttachmentCaps, caps_from_llm_config, delivered_note
from .handlers.attachments import AttachmentScope, current_scope
from .history_repair import drop_unpaired_web_search_blocks
from .loop import AgenticLoop, ToolDispatch, ToolSetSwitchRequested
from .prompt_builder import build_system_prompt_sections
from .stream_handler import StreamHandler
from .usage_stats import (
    context_window,
    estimate_composition,
    format_report,
    record_mid_turn_over_budget,
    record_request,
)
from utils import get_logger, get_prompt_log_manager

logger = get_logger(__name__)

_TOOLS_DIR = Path(__file__).parent / "tools"

# Mirrors plugin_authoring's MAX_WEB_SEARCH_QUERIES (handlers/discovery.py) --
# not imported from there since runtime.py has no other dependency on the
# plugin_authoring subpackage; this is `unified`'s own hardcoded default
# bundle's cap, independent of plugin_authoring's.
_CLAUDE_NATIVE_WEB_SEARCH_MAX_USES = 10

# Status words for the turn-level "AI busy" UI animation driven by
# nucore_interface.notify_ai_busy (see _notify_busy_start) -- one is chosen
# at random at the start of every turn, purely cosmetic variety.
_BUSY_STATUS_WORDS = (
    "Thinking", "Pondering", "Calculating", "Processing", "Working", "Reasoning",
    "Mulling", "Noodling", "Percolating", "Simmering", "Puzzling", "Deliberating",
    "Crunching", "Cogitating", "Musing", "Brewing", "Ruminating", "Churning",
    "Scheming", "Figuring", "Untangling", "Conjuring",
)

SystemPromptBuilder = Callable[[NuCoreInterface], Awaitable[list[str]]]


def _append_prompt_section(system_prompt: Any, section: str) -> Any:
    """Add *section* to the end of the last (volatile) system-prompt block, so
    the cached static blocks before it stay byte-identical turn to turn."""
    if not section:
        return system_prompt
    if isinstance(system_prompt, str):
        return f"{system_prompt}\n\n{section}"
    blocks = list(system_prompt)
    if not blocks:
        return [section]
    blocks[-1] = f"{blocks[-1]}\n\n{section}"
    return blocks


def _with_native_refs(user_message: str, refs: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    """*user_message* plus, ahead of it, references to the images/PDFs to show
    the model this turn (images/documents before text reads best) -- the plain
    string when there are none, so nothing changes for a turn without any."""
    if not refs:
        return user_message
    return [*refs, {"type": "text", "text": user_message}]


def _build_user_message(
    query: str, *, framework_context: dict[str, Any] | None, handoff_notes: list[str]
) -> str:
    """Wrap *query* with whatever extra context this turn has accumulated so
    far: the UI's own context payload (unconditional, every turn), and --
    only once a mid-turn switch has happened -- the switching tool set's own
    ``handoff_summary`` (see loop.py's ``ToolSetSwitchRequested``). The new
    tool set's conversation history deliberately never includes the other
    tool set's turns (see merged-toolsets.md's "Session history"), so this
    is the only way it learns what's going on rather than seeing the bare
    trigger message (e.g. a lone "4" in reply to a menu it never saw) with
    zero context -- see merged-toolsets.md's "Mid-round chaining" for the
    "4." regression this fixes.

    Rebuilt from scratch (not appended to) on every switch, from the
    original *query* and the full list of notes accumulated so far, so a
    chain of more than one switch in one turn doesn't nest an already-
    wrapped message inside another wrapper.
    """
    message = query
    if framework_context:
        message = f"<ui_context>{framework_context}</ui_context>\n\n{message}"
    if handoff_notes:
        notes = "\n".join(f"- {note}" for note in handoff_notes)
        message = (
            f"(Handoff note -- the tool set you were just in has its own separate history and "
            f"cannot see it; this is the only context carried over:\n{notes})\n\n{message}"
        )
    return message


def _replay_turn(turn: ConversationTurn, *, current_provider: str | None) -> list[dict[str, Any]]:
    """What one stored turn contributes to the next turn's ``history_messages``:
    its own rich transcript (``turn.messages`` -- AgenticLoop.run()'s full
    tool_use/tool_result round trip, see models.py's ``ConversationTurn``)
    when present and safe to replay, else the plain ``query``/``response``
    text pair -- today's exact behavior.

    A turn's ``messages`` is in whatever shape the provider that produced it
    emits (e.g. Claude's native tool_use/tool_result content blocks) -- not
    portable across a provider change. ``current_provider`` is ``None`` for
    every caller that doesn't know it; ``turn.provider`` is ``None`` for
    every turn predating this field or summarized away by
    history_compaction.py. Replay only when both are known and agree, or
    when either side doesn't know -- never block replay on ignorance, only
    on an actual mismatch.
    """
    if turn.messages and (turn.provider is None or current_provider is None or turn.provider == current_provider):
        return list(turn.messages)
    return [
        {"role": "user", "content": turn.query},
        {"role": "assistant", "content": turn.response},
    ]


def _build_history_messages(turns: Iterable[ConversationTurn], *, current_provider: str | None) -> list[dict[str, Any]]:
    """Flatten every turn's replay (see ``_replay_turn``) into one
    ``history_messages`` list, in order -- the single implementation shared
    by both call sites in ``handle_query`` (the initial build, and the
    mid-turn switch-chaining re-key)."""
    history_messages: list[dict[str, Any]] = []
    for turn in turns:
        history_messages.extend(_replay_turn(turn, current_provider=current_provider))
    return drop_unpaired_web_search_blocks(history_messages)


def resolve_llm_profile(runtime_config: dict[str, Any], *, preferred_key: str = "unified") -> dict[str, Any]:
    """Pick an LLM profile dict out of ``runtime_config["supported_llms"]``:
    *preferred_key* if present, else whatever key comes first. Shared by
    :meth:`UnifiedRuntime._resolve_llm_config` and ``run_unified_runtime.py``
    (which needs to know the same resolved provider up front, before
    ``UnifiedRuntime`` exists, to decide whether plugin_authoring's
    native-vs-fallback web search applies) -- extracted once here so the two
    can never drift on the fallback order."""
    supported = runtime_config.get("supported_llms", {})
    if not supported:
        return {}
    key = preferred_key if preferred_key in supported else next(iter(supported.keys()))
    return dict(supported.get(key, {}))


async def _record_openai_responses_web_search_evidence(raw_response: Any) -> None:
    """``AgenticLoop``'s ``on_raw_response`` hook for the ``unified`` tool
    set's OpenAI-native web search path (see ``UnifiedRuntime.__init__``'s
    ``unified_extra_tools``): a ``web_search_call`` output item never
    becomes a ``ToolCall`` (``OpenAIResponsesAdapter.parse_tool_calls``'s
    ``function_call``-only filter), so it never reaches ``dispatch`` --
    this is the only place that ever sees it. Unlike plugin_authoring's
    ``EvidenceLedger``-enriching equivalent (``run_unified_runtime.
    _record_native_search_evidence``), the ``unified`` tool set has no
    ledger to enrich into, so this just logs each completed search's
    sources instead of letting them be silently discarded."""
    output = raw_response.get("output") if isinstance(raw_response, dict) else None
    for item in output or []:
        if not isinstance(item, dict) or item.get("type") != "web_search_call" or item.get("status") != "completed":
            continue
        action = item.get("action") or {}
        sources = action.get("sources") or []
        urls = [s.get("url") for s in sources if isinstance(s, dict) and s.get("url")]
        if urls:
            logger.info("unified: native web_search sources: %s", urls)


async def _record_claude_native_search_evidence(raw_response: Any) -> None:
    """``AgenticLoop``'s ``on_raw_response`` hook for the ``unified`` tool
    set's Claude-native web search path (see ``UnifiedRuntime.__init__``'s
    ``unified_extra_tools``) -- the ``unified`` counterpart to
    ``_record_openai_responses_web_search_evidence`` above, parsing Claude's
    ``web_search_tool_result`` content blocks instead of a Responses-API
    ``web_search_call`` output item. A ``web_search_tool_result`` block
    never becomes a ``ToolCall`` (``ClaudeAdapter.parse_tool_calls``'s
    ``tool_use``-only filter), so it never reaches ``dispatch`` -- this is
    the only place that ever sees it. Unlike plugin_authoring's
    ``EvidenceLedger``-enriching equivalent (``run_unified_runtime.
    _record_native_search_evidence``), the ``unified`` tool set has no
    ledger to enrich into, so this just logs each result's URL instead of
    letting them be silently discarded."""
    content = raw_response.get("content") if isinstance(raw_response, dict) else None
    for block in content or []:
        if not isinstance(block, dict) or block.get("type") != "web_search_tool_result":
            continue
        items = block.get("content")
        if not isinstance(items, list):
            continue  # error shape -- {"type": "web_search_tool_result_error", ...}
        urls = [
            item.get("url")
            for item in items
            if isinstance(item, dict) and item.get("type") == "web_search_result" and item.get("url")
        ]
        if urls:
            logger.info("unified: native web_search sources: %s", urls)


class DispatchBundle(NamedTuple):
    """What a tool set's ``dispatch_factory`` returns -- generalized from
    plugin_authoring's own (formerly ``_PluginAuthoringDispatch``), since
    both tool sets now go through a factory (see ``ToolSetBundle``)."""

    dispatch: ToolDispatch
    extra_tools: list[dict[str, Any]] | None = None
    on_raw_response: Callable[[Any], Any] | None = None
    # Called each time the turn's system prompt is built; its text goes at the
    # end of the volatile block (see _append_prompt_section).
    turn_prompt_section: Callable[[], str] | None = None


class ToolSetBundle(NamedTuple):
    """Everything :class:`UnifiedRuntime` needs to build one tool set's
    :class:`AgenticLoop` for one turn.

    *dispatch_factory* is called at most once per connection, lazily, the
    first time this tool set is actually used on it (mirroring
    plugin_authoring's existing per-connection ``EvidenceLedger`` factory
    pattern) -- it takes whatever connection-identity object the caller
    threads through (``run_unified_runtime.py``'s ``EisyUIContext``) and
    returns a :class:`DispatchBundle`.
    """

    tool_spec_paths: list[Path] | None
    dispatch_factory: Callable[[Any], DispatchBundle]
    system_prompt_builder: SystemPromptBuilder


class _SwitchState:
    """Per-turn bookkeeping the switch-tool handlers read from -- reset
    fresh at the start of every :meth:`UnifiedRuntime.handle_query` call, so
    a cap enforced *inside* the tool handler (see ``tool_set_switch.py``)
    always sees this turn's count, not a stale one from an earlier turn."""

    def __init__(self, enabled_tool_sets: set[str], max_switches: int) -> None:
        self._enabled_tool_sets = enabled_tool_sets
        self.max_switches = max_switches
        self.switches_used = 0

    def is_enabled(self, tool_set_name: str) -> bool:
        return tool_set_name in self._enabled_tool_sets


def _wrap_dispatch_for_switching(
    base_dispatch: ToolDispatch,
    *,
    switch_tool_name: str,
    switch_target: str,
    switch_state: _SwitchState,
) -> ToolDispatch:
    """Intercept exactly one tool name (the switch tool) and route it to a
    fresh handler bound to *this turn's* ``switch_state``, delegating every
    other name to *base_dispatch* unchanged. Keeps the expensive, genuinely
    per-connection parts of a dispatch factory (e.g. plugin_authoring's
    ``EvidenceLedger``) built once per connection, while the switch tool's
    cap-check still sees fresh per-turn state."""
    from .tool_set_switch import make_switch_handler

    switch_handler = make_switch_handler(
        switch_target,
        is_target_enabled=lambda: switch_state.is_enabled(switch_target),
        get_switch_count=lambda: switch_state.switches_used,
        max_switches=switch_state.max_switches,
    )

    async def _dispatch(name: str, args: dict[str, Any]) -> Any:
        if name == switch_tool_name:
            return await switch_handler(None, args)
        return await base_dispatch(name, args)

    return _dispatch


# Single-purpose delete tools -- every call is a delete attempt.
_DELETE_CONFIRMATION_TOOLS = {"delete_plugin", "delete_registered_plugin", "delete_folder"}
# Multi-operation tools -- only a "delete" operation call is a delete attempt;
# every other operation (rename, create, etc.) passes through untouched.
_DELETE_CONFIRMATION_OPERATION_TOOLS = {"node_op", "routine_status_op", "variable_op"}


def _wrap_dispatch_for_delete_confirmation(base_dispatch: ToolDispatch, *, raw_query: str) -> ToolDispatch:
    """Intercept every delete-type tool call and independently verify the
    customer's literal last message (*raw_query* -- ``handle_query``'s own
    ``query`` parameter, never the LLM-facing wrapped ``user_message``) was
    exactly ``"YES"`` before a handler's own ``confirmed=True`` can take
    effect. The model's own ``confirmed`` argument is still required too
    (AND, not a replacement) -- this adds a hard floor underneath it,
    it doesn't remove the model's own judgment as an extra layer.

    *raw_query* is this whole turn's own query, constant across the turn
    even through a mid-turn tool-set switch (see ``handle_query``'s
    docstring), so a delete attempted in the same turn as the original
    request can never pass regardless of how the model words the call --
    only a later turn whose own literal text is exactly ``"YES"`` can.
    Every other tool call (including every non-"delete" operation on a
    multi-operation tool) passes through to *base_dispatch* untouched."""
    exact_yes = raw_query.strip() == "YES"

    async def _dispatch(name: str, args: dict[str, Any]) -> Any:
        is_delete_attempt = name in _DELETE_CONFIRMATION_TOOLS or (
            name in _DELETE_CONFIRMATION_OPERATION_TOOLS and args.get("operation") == "delete"
        )
        if is_delete_attempt:
            args = {**args, "confirmed": bool(args.get("confirmed")) and exact_yes}
        return await base_dispatch(name, args)

    return _dispatch


class UnifiedRuntime:
    def __init__(
        self,
        *,
        nucore_interface: NuCoreInterface,
        llm_client: LLMAdapter,
        runtime_config: dict[str, Any],
        session_store: SessionStore | None = None,
        tool_sets: dict[str, ToolSetBundle] | None = None,
    ) -> None:
        """*runtime_config* is the full dict `_load_runtime_config` returns
        -- `runtime_config["nucore_runtime"][<tool_set_name>]` carries each
        enabled tool set's own model/max_iterations/fabrication settings
        (see `runtime_config.py`'s per-profile fields), and
        `runtime_config["enabled_profiles"]`/`["default_profile_name"]`
        say which tool sets exist and which one a new connection starts in.

        *tool_sets* maps each enabled tool-set name to its own
        :class:`ToolSetBundle`. Omitting it (or omitting a name that
        `runtime_config` doesn't mark enabled) falls back to the
        customer-facing default (`_TOOLS_DIR` glob / `dispatch.execute_tool`
        / `prompt_builder.build_system_prompt_sections`) for the `"unified"`
        tool set specifically -- the only combination the original test
        suite covered, kept so a caller that doesn't care about multiple
        tool sets at all can still omit *tool_sets* entirely.
        """
        self.nucore_interface = nucore_interface
        self.llm_client = llm_client
        self.runtime_config = runtime_config
        # A caller serving multiple connections for what can be the same
        # logical customer (see run_unified_runtime._run_websocket_server)
        # passes one shared SessionStore so a reconnect finds its history
        # instead of starting empty -- see that class's own docstring for
        # why the per-session lock it provides is what keeps sharing it
        # safe. Every other caller (the stdin REPL, and any test that
        # doesn't pass one) keeps today's behavior: its own private store,
        # unaffected by any other instance.
        self.session_store = session_store or SessionStore()
        self._tool_sets: dict[str, ToolSetBundle] = dict(tool_sets or {})
        if "unified" not in self._tool_sets:
            # Native web-search server tools for the `unified` tool set
            # itself, mirroring plugin_authoring's own native-search wiring
            # (run_unified_runtime.py's _build_plugin_authoring_tool_set)
            # one provider at a time -- OpenAI's `web_search` tool on a
            # Responses-endpoint profile (OpenAIResponsesAdapter has no
            # chat.completions fallback story to protect; plain "openai"
            # stays untouched), or Claude's `web_search_20250305` tool.
            # Unlike plugin_authoring's gate, neither branch here checks
            # `search_engine`: `unified` has no Brave/Tavily fallback tool
            # to switch to instead, so there's nothing for an explicit
            # `search_engine` to override -- this mirrors the
            # openai_responses branch's own precedent (unconditional on
            # provider) rather than plugin_authoring's.
            unified_provider = resolve_llm_profile(runtime_config, preferred_key="unified").get("provider")
            normalized_unified_provider = ProviderDispatchLLMAdapter._normalize(unified_provider or "")
            if normalized_unified_provider == "openai_responses":
                unified_extra_tools = [{"type": "web_search"}]
                unified_on_raw_response = _record_openai_responses_web_search_evidence
            elif normalized_unified_provider == "claude":
                unified_extra_tools = [
                    {
                        "type": "web_search_20250305",
                        "name": "web_search",
                        "max_uses": _CLAUDE_NATIVE_WEB_SEARCH_MAX_USES,
                    }
                ]
                unified_on_raw_response = _record_claude_native_search_evidence
            else:
                unified_extra_tools = None
                unified_on_raw_response = None
            self._tool_sets["unified"] = ToolSetBundle(
                tool_spec_paths=None,
                dispatch_factory=lambda _ctx: DispatchBundle(
                    dispatch=self._default_dispatch,
                    extra_tools=unified_extra_tools,
                    on_raw_response=unified_on_raw_response,
                ),
                system_prompt_builder=build_system_prompt_sections,
            )
        self.default_tool_set = runtime_config.get("default_profile_name", "unified")
        self.enabled_tool_sets = set(runtime_config.get("enabled_profiles", ["unified"]))
        # Resolved lazily, at most once per connection -- see
        # ToolSetBundle.dispatch_factory's docstring.
        self._dispatch_cache: dict[str, DispatchBundle] = {}
        self._tool_specs_cache: dict[str, list[Any]] = {}
        # Chunk-count bookkeeping from the classic (retired) runtime -- unused
        # here, present only so run_unified_runtime.py's
        # `if runtime.stream_state is not None:` guard is a no-op.
        self.stream_state = None
        # Set by run_unified_runtime.main() to the same StreamHandler passed
        # into runtime_config's per-profile LLM token streaming -- _run_once
        # uses it to deliver the final response text (over a WebSocket when
        # one is attached, stdout print otherwise). Only None if a caller
        # builds UnifiedRuntime directly without going through main().
        self.stream_handler: StreamHandler | None = None

    async def _default_dispatch(self, name: str, args: dict[str, Any]) -> Any:
        return await execute_tool(name, args, nucore_interface=self.nucore_interface)

    def attachment_caps(self, tool_set_name: str) -> AttachmentCaps:
        """What the model behind *tool_set_name* can be shown natively (images, PDF pages)."""
        return caps_from_llm_config(self._resolve_llm_config(tool_set_name))

    def is_tool_set_enabled(self, tool_set_name: str) -> bool:
        """Connection-scoped enabled check -- used by ``run_unified_runtime.
        py``'s ``_run_once`` to validate the explicit `/developer`/
        `/customer` chat command before applying it. Mirrors `_SwitchState.
        is_enabled`, which is turn-scoped and serves the model-driven
        switch tool instead."""
        return tool_set_name in self.enabled_tool_sets

    def _profile_config(self, tool_set_name: str) -> dict[str, Any]:
        return self.runtime_config.get("nucore_runtime", {}).get(tool_set_name, {})

    def _forks_summaries(self, tool_set_name: str) -> bool:
        """Compaction summarizes by forking the live request only on Claude --
        the one provider whose prompt cache makes that cheap and whose adapter
        accepts ``tool_choice`` none; every other provider keeps the
        standalone summarizer."""
        provider = self._resolve_llm_config(tool_set_name).get("provider")
        return ProviderDispatchLLMAdapter._normalize(provider or "") == "claude"

    async def _prepare_fork_summarizer(
        self,
        tool_set_name: str,
        connection_context: Any,
        query: str,
        history: Any,
        composite_session_id: str,
        attachment_section: str = "",
    ) -> tuple[Any, Any, Any]:
        """``(fork_summarizer, system_prompt, loop)`` for a Claude tool set, or
        ``(None, None, None)`` otherwise. The system prompt and loop are the
        very ones the turn is about to use, so a caller can reuse them instead
        of building them twice. The fork reads *history* when it is called --
        i.e. before compaction has changed it -- so it matches what the last
        real request sent."""
        if not self._forks_summaries(tool_set_name):
            return None, None, None
        system_prompt = _append_prompt_section(
            await self._tool_sets[tool_set_name].system_prompt_builder(self.nucore_interface),
            self._volatile_section(tool_set_name, connection_context, attachment_section),
        )
        loop = await self._build_loop(tool_set_name, connection_context, query)
        llm_config = self._resolve_llm_config(tool_set_name)
        llm_config["session_id"] = composite_session_id
        provider = llm_config.get("provider")

        async def fork_summarizer(instruction: str, max_tokens: int) -> str:
            return await loop.summarize(
                system_prompt=system_prompt,
                history_messages=_build_history_messages(history.turns, current_provider=provider),
                instruction=instruction,
                llm_config=llm_config,
                max_tokens=max_tokens,
                on_usage=lambda kind, usage: record_request(history.usage, kind, usage, llm_config.get("model")),
            )

        return fork_summarizer, system_prompt, loop

    def _ensure_switch_state(self) -> None:
        # _build_loop wires this into the dispatch it builds; a caller that
        # only inspects or summarizes (never dispatches) still can't build
        # the loop without one, and handle_query may not have run yet.
        if getattr(self, "_current_switch_state", None) is None:
            self._current_switch_state = _SwitchState(
                enabled_tool_sets=self.enabled_tool_sets,
                max_switches=int(self.runtime_config.get("max_tool_set_switches_per_turn", 1)),
            )

    async def _note_mid_turn_over_budget(
        self, history: Any, composite_session_id: str, round_number: int, tokens: int, budget: int
    ) -> None:
        """Observation only (no compaction yet): a turn's own rounds pushed the
        conversation past twice the history budget, which per-turn compaction
        can't see until the next turn starts."""
        logger.warning(
            "unified: would compact mid-turn at round %d (conversation ~%d estimated tokens > ~%d); log-only",
            round_number,
            tokens,
            budget,
        )
        record_mid_turn_over_budget(history.usage, round_number, tokens, budget)
        await get_prompt_log_manager().write_flag(
            f"unified (round {round_number})",
            "mid_turn_over_budget",
            {"tokens": tokens, "budget": budget},
            conversation_id=composite_session_id,
        )

    async def session_stats(self, user_id: str, tool_set: str, connection_context: Any = None) -> str:
        """The ``/session-stats`` report for ``(user_id, tool_set)``'s current
        session: what the next request is made of, and what the session has
        used so far. Makes no model call."""
        current_session_num = await self.session_store.resolve_current_session_id(
            user_id, tool_set, durable=True
        )
        composite_session_id = SessionStore.composite_key(user_id, tool_set, current_session_num)
        async with self.session_store.lock(composite_session_id):
            history = await self.session_store.get_or_load(user_id, tool_set, current_session_num, durable=True)
            llm_config = self._resolve_llm_config(tool_set)
            profile_cfg = self._profile_config(tool_set)
            sections: list[str] = []
            tools: list[Any] = []
            try:
                self._ensure_switch_state()
                prompt = _append_prompt_section(
                    await self._tool_sets[tool_set].system_prompt_builder(self.nucore_interface),
                    self._volatile_section(
                        tool_set,
                        connection_context,
                        await self.session_store.attachment_prompt_section(
                            user_id, tool_set, current_session_num, caps_from_llm_config(llm_config)
                        ),
                    ),
                )
                sections = [prompt] if isinstance(prompt, str) else list(prompt)
                tools = list((await self._build_loop(tool_set, connection_context, ""))._exported_tools)
            except Exception as exc:
                logger.warning("unified: /session-stats couldn't rebuild the prompt and tools: %s", exc)
            composition = estimate_composition(sections, tools, history.turns, _COMPACTED_QUERY_LABEL)
            model = llm_config.get("model")
            return format_report(
                history.usage,
                composition,
                history_tokens=_history_tokens(history.turns),
                history_budget=int(profile_cfg.get("history_token_budget", 20000)),
                window=context_window(model, llm_config.get("context_window")),
                max_tokens=llm_config.get("max_tokens"),
                model=model,
            )

    async def compact_session(self, user_id: str, tool_set: str, connection_context: Any = None) -> bool:
        """Force-compact the current session's history for
        ``(user_id, tool_set)``, regardless of whether it's actually over
        its token budget -- the manual counterpart to :meth:`handle_query`'s
        automatic per-turn check (see ``history_compaction.maybe_compact_history``'s
        ``force`` parameter). Used by ``run_unified_runtime.py``'s
        ``/compact-session`` command, which composes its own reply from the
        boolean this returns, so ``notify`` is deliberately left unset here.

        Takes the same per-``(user_id, tool_set)`` lock :meth:`handle_query`
        holds for its own compaction check, so a `/compact-session` command
        can't race a concurrent ordinary turn's own check against the same
        history.

        Returns:
            False if there is nothing older than the latest turn to compact
            -- true otherwise.
        """
        # This path never goes through handle_query, which owns the busy
        # animation for ordinary turns -- without this the user sees nothing
        # during the summarization LLM call.
        await self._notify_busy_start()
        try:
            return await self._compact_session(user_id, tool_set, connection_context)
        finally:
            await self._notify_busy_end()

    async def _compact_session(self, user_id: str, tool_set: str, connection_context: Any) -> bool:
        current_session_num = await self.session_store.resolve_current_session_id(
            user_id, tool_set, durable=True
        )
        composite_session_id = SessionStore.composite_key(user_id, tool_set, current_session_num)
        async with self.session_store.lock(composite_session_id):
            profile_cfg = self._profile_config(tool_set)
            history = await self.session_store.get_or_load(
                user_id,
                tool_set,
                current_session_num,
                durable=True,
            )
            self._ensure_switch_state()
            try:
                fork_summarizer, _, _ = await self._prepare_fork_summarizer(
                    tool_set,
                    connection_context,
                    "",
                    history,
                    composite_session_id,
                    await self.session_store.attachment_prompt_section(
                        user_id, tool_set, current_session_num, caps_from_llm_config(self._resolve_llm_config(tool_set))
                    ),
                )
            except Exception as exc:
                # No connection context to rebuild the tools from, say -- the
                # standalone summarizer still works.
                logger.warning("unified: couldn't prepare a forked summary for /compact-session: %s", exc)
                fork_summarizer = None
            compacted = await maybe_compact_history(
                history,
                llm_client=self.llm_client,
                llm_config=self._resolve_llm_config(tool_set),
                token_budget=int(profile_cfg.get("history_token_budget", 20000)),
                force=True,
                fork_summarizer=fork_summarizer,
            )
            if compacted:
                await self.session_store.persist(user_id, tool_set, current_session_num, durable=True)
        return compacted

    def _resolve_llm_config(self, tool_set_name: str) -> dict[str, Any]:
        return resolve_llm_profile(self.runtime_config, preferred_key=tool_set_name)

    def _tool_specs_for(self, tool_set_name: str) -> list[Any]:
        if tool_set_name not in self._tool_specs_cache:
            bundle = self._tool_sets[tool_set_name]
            paths = (
                list(bundle.tool_spec_paths)
                if bundle.tool_spec_paths is not None
                else sorted(_TOOLS_DIR.glob("tool_*.json"))
            )
            self._tool_specs_cache[tool_set_name] = LLMAdapter.tools_spec_from_files(paths)
        return self._tool_specs_cache[tool_set_name]

    def _dispatch_bundle_for(self, tool_set_name: str, connection_context: Any) -> DispatchBundle:
        if tool_set_name not in self._dispatch_cache:
            self._dispatch_cache[tool_set_name] = self._tool_sets[tool_set_name].dispatch_factory(
                connection_context
            )
        return self._dispatch_cache[tool_set_name]

    def _volatile_section(self, tool_set_name: str, connection_context: Any, attachment_section: str = "") -> str:
        """*attachment_section* plus whatever this tool set's dispatch bundle
        wants said about this connection's state this turn."""
        provider = self._dispatch_bundle_for(tool_set_name, connection_context).turn_prompt_section
        extra = provider() if provider is not None else ""
        return "\n\n".join(part for part in (attachment_section, extra) if part)

    def reset_stream_handler(self) -> None:
        """Reset the attached stream handler's chunk counter before a new
        query, so a stale count from a previous turn does not linger. No-op
        when no handler is attached."""
        if self.stream_handler is not None:
            self.stream_handler.reset_stream_state()

    async def _notify_busy_start(self) -> None:
        """Fires once at the very start of every turn (see handle_query) --
        turns on nucore_interface's "AI busy" UI animation with a randomly
        chosen status word. Best-effort: a backend that hasn't implemented
        notify_ai_busy (e.g. most test FakeBackends) must never break a turn
        over a cosmetic animation."""
        try:
            await self.nucore_interface.notify_ai_busy(enabled=True, message=random.choice(_BUSY_STATUS_WORDS))
        except Exception as exc:
            logger.warning("unified: notify_ai_busy(enabled=True) failed: %s", exc)

    async def _notify_busy_end(self) -> None:
        """Counterpart to _notify_busy_start -- always awaited from
        handle_query's finally block, exactly once per turn, so the UI
        animation is cleared on every exit path (normal return or
        exception)."""
        try:
            await self.nucore_interface.notify_ai_busy(enabled=False)
        except Exception as exc:
            logger.warning("unified: notify_ai_busy(enabled=False) failed: %s", exc)

    async def _notify_history_budget(self, text: str) -> None:
        """maybe_compact_history's ``notify`` hook -- budget-threshold and
        auto-compaction notices. These fire at most once per decile
        crossing, so a plain REPL print is fine too; `send_chunk` already
        handles both transports -- this only needs a no-stream_handler
        guard."""
        if self.stream_handler is not None:
            await self.stream_handler.send_chunk(text, True)

    def shutdown(self) -> None:
        """Best-effort cleanup."""
        shutdown_fn = getattr(self.nucore_interface, "shutdown", None)
        if callable(shutdown_fn):
            try:
                shutdown_fn()
            except Exception:
                pass

    async def _build_loop(self, tool_set_name: str, connection_context: Any, query: str) -> AgenticLoop:
        profile_cfg = self._profile_config(tool_set_name)
        bundle = self._dispatch_bundle_for(tool_set_name, connection_context)
        switch_tool_name = {"unified": "switch_to_developer_mode", "plugin_authoring": "switch_to_customer_mode"}.get(
            tool_set_name
        )
        switch_target = {"unified": "plugin_authoring", "plugin_authoring": "unified"}.get(tool_set_name)
        dispatch = bundle.dispatch
        if switch_tool_name is not None and switch_target is not None:
            dispatch = _wrap_dispatch_for_switching(
                dispatch,
                switch_tool_name=switch_tool_name,
                switch_target=switch_target,
                switch_state=self._current_switch_state,
            )
        # Applies to every tool set unconditionally, unlike the switch
        # wrapper above -- see _wrap_dispatch_for_delete_confirmation's
        # docstring.
        dispatch = _wrap_dispatch_for_delete_confirmation(dispatch, raw_query=query)
        return AgenticLoop(
            llm_client=self.llm_client,
            tool_specs=self._tool_specs_for(tool_set_name),
            dispatch=dispatch,
            max_iterations=int(profile_cfg.get("max_iterations", 8)),
            fabrication_guard_mode=profile_cfg.get("fabrication_guard_mode", "log"),
            max_fabrication_retries=int(profile_cfg.get("max_fabrication_retries", 1)),
            extra_tools=bundle.extra_tools,
            on_raw_response=bundle.on_raw_response,
        )

    async def handle_query(
        self,
        query: str,
        *,
        session_id: str = "default",
        framework_context: dict[str, Any] | None = None,
        active_tool_set: str | None = None,
        connection_context: Any = None,
        durable_session: bool = False,
    ) -> IntentHandlerResult:
        """Run one turn, starting in *active_tool_set* (defaulting to this
        runtime's `default_profile_name`). If the model (or the explicit
        `/developer`/`/customer` command, handled by the caller before this
        is invoked) calls that tool set's switch tool, this chains a fresh
        :class:`AgenticLoop` for the other tool set and continues the *same*
        turn -- see ``design/developers/merged-toolsets.md``'s "Mid-round
        chaining". Returns ``(result, final_active_tool_set)`` would be the
        sticky-state-friendly shape, but to keep `IntentHandlerResult`'s
        contract unchanged for existing callers, the final active tool set
        is instead stamped onto the returned result's ``output`` dict as
        ``"active_tool_set"``, for the caller to persist back onto its own
        per-connection sticky state (e.g. `EisyUIContext`).

        *durable_session*: True when *session_id* is a durable, authenticated
        identity (a user_id) rather than the per-connection uuid4/``"default"``
        fallback -- history may then be loaded from and saved to disk, and
        may be one of several named sessions, if ``self.session_store`` has
        persistence configured (``SessionStore.persistence_enabled``).
        False, the default -- what every existing caller gets -- is today's
        in-memory-only behavior, unchanged.
        """
        await self._notify_busy_start()
        scope_token = None
        try:
            session_id = session_id or "default"
            current_tool_set = active_tool_set or self.default_tool_set
            # Backstop, not the primary guard -- the explicit /developer//customer
            # command path (run_unified_runtime.py's EisyUIContext) already
            # checks is_tool_set_enabled before ever setting active_tool_set, and
            # the model-driven switch tool already checks is_target_enabled
            # before raising ToolSetSwitchRequested. This only protects a caller
            # that hands in a stale/invalid active_tool_set some other way (a
            # sticky value from before a config reload, a direct test/CLI call)
            # from a KeyError at self._tool_sets[current_tool_set] below.
            if current_tool_set not in self._tool_sets:
                current_tool_set = self.default_tool_set
            # Composite key -- see merged-toolsets.md's "Session history": two
            # tool sets' conversations on one connection must not interleave
            # plain-text turns in one ConversationHistory. current_session_num
            # is None for a non-durable session_id (the per-connection
            # uuid4/"default" fallback -- no stable identity to scope multiple
            # named sessions under), in which case composite_key degrades to
            # today's exact f"{session_id}::{tool_set}" shape.
            current_session_num = await self.session_store.resolve_current_session_id(
                session_id, current_tool_set, durable=durable_session
            )
            composite_session_id = SessionStore.composite_key(session_id, current_tool_set, current_session_num)

            async with self.session_store.lock(composite_session_id):
                profile_cfg = self._profile_config(current_tool_set)
                history = await self.session_store.get_or_load(
                    session_id,
                    current_tool_set,
                    current_session_num,
                    durable=durable_session,
                )
                # _build_loop captures this, so it must exist before the
                # early build below.
                self._current_switch_state = _SwitchState(
                    enabled_tool_sets=self.enabled_tool_sets,
                    max_switches=int(self.runtime_config.get("max_tool_set_switches_per_turn", 1)),
                )
                # On Claude, compaction summarizes by forking this turn's own
                # request, which needs the system prompt and loop the turn is
                # about to build anyway -- build them once, here, and reuse
                # them for the first pass of the loop below.
                attachment_section = ""
                scope: AttachmentScope | None = None
                # Images/PDFs the model hasn't been shown yet, sent natively with this
                # turn's message; (tool set, session) are where they get marked delivered.
                native_refs: list[dict[str, Any]] = []
                delivery = (current_tool_set, current_session_num)
                if durable_session and self.session_store.attachments is not None and current_session_num is not None:
                    caps = caps_from_llm_config(self._resolve_llm_config(current_tool_set))
                    attachment_section = await self.session_store.attachment_prompt_section(
                        session_id, current_tool_set, current_session_num, caps
                    )
                    scope = AttachmentScope(
                        self.session_store.attachments, session_id, current_tool_set, current_session_num
                    )
                    try:
                        native_refs = await asyncio.to_thread(
                            self.session_store.attachments.pending_native,
                            session_id,
                            current_tool_set,
                            current_session_num,
                            caps,
                        )
                    except Exception:
                        logger.warning("unified: couldn't look up attached images/PDFs", exc_info=True)
                scope_token = current_scope.set(scope)
                fork_summarizer, prebuilt_prompt, prebuilt_loop = await self._prepare_fork_summarizer(
                    current_tool_set, connection_context, query, history, composite_session_id, attachment_section
                )
                await maybe_compact_history(
                    history,
                    llm_client=self.llm_client,
                    llm_config=self._resolve_llm_config(current_tool_set),
                    token_budget=int(profile_cfg.get("history_token_budget", 20000)),
                    notify=self._notify_history_budget,
                    fork_summarizer=fork_summarizer,
                )

                current_provider = self._resolve_llm_config(current_tool_set).get("provider")
                history_messages: list[dict[str, Any]] = _build_history_messages(
                    history.turns, current_provider=current_provider
                )

                handoff_notes: list[str] = []
                user_message = _build_user_message(query, framework_context=framework_context, handoff_notes=handoff_notes)
                user_content = _with_native_refs(user_message, native_refs)

                while True:
                    if prebuilt_loop is not None:
                        system_prompt, loop = prebuilt_prompt, prebuilt_loop
                        prebuilt_loop = None
                    else:
                        system_prompt = _append_prompt_section(
                            await self._tool_sets[current_tool_set].system_prompt_builder(self.nucore_interface),
                            self._volatile_section(current_tool_set, connection_context, attachment_section),
                        )
                        loop = await self._build_loop(current_tool_set, connection_context, query)
                    llm_config = self._resolve_llm_config(current_tool_set)
                    # Grok's adapter reads this back out to set the x-grok-conv-id
                    # header that keeps repeat calls in this conversation routed to
                    # the same cache-warm server -- every other adapter ignores it.
                    llm_config["session_id"] = composite_session_id
                    try:
                        final_text, new_messages = await loop.run(
                            system_prompt=system_prompt,
                            history_messages=history_messages,
                            user_message=user_content,
                            llm_config=llm_config,
                            on_usage=lambda kind, usage: record_request(
                                history.usage, kind, usage, llm_config.get("model")
                            ),
                            mid_turn_budget=2 * int(profile_cfg.get("history_token_budget", 20000)),
                            on_mid_turn_over_budget=lambda rnd, tokens, budget: self._note_mid_turn_over_budget(
                                history, composite_session_id, rnd, tokens, budget
                            ),
                        )
                        break
                    except ToolSetSwitchRequested as switch:
                        self._current_switch_state.switches_used += 1
                        current_tool_set = switch.target_tool_set
                        if switch.handoff_summary:
                            handoff_notes.append(switch.handoff_summary)
                        # Re-key history to the new tool set's own composite id --
                        # the chained loop's turn gets recorded under whichever
                        # tool set actually produced the final answer. Re-resolve
                        # the current session number too: a durable session's
                        # "current session" is scoped per tool set, so the tool
                        # set just switched into may have a different one
                        # current than the one this turn started in.
                        current_session_num = await self.session_store.resolve_current_session_id(
                            session_id, current_tool_set, durable=durable_session
                        )
                        composite_session_id = SessionStore.composite_key(session_id, current_tool_set, current_session_num)
                        history = await self.session_store.get_or_load(
                            session_id,
                            current_tool_set,
                            current_session_num,
                            durable=durable_session,
                        )
                        if scope is not None:
                            scope.tool_set = current_tool_set
                            scope.session_num = current_session_num
                            attachment_section = await self.session_store.attachment_prompt_section(
                                session_id,
                                current_tool_set,
                                current_session_num,
                                caps_from_llm_config(self._resolve_llm_config(current_tool_set)),
                            )
                        current_provider = self._resolve_llm_config(current_tool_set).get("provider")
                        history_messages = _build_history_messages(history.turns, current_provider=current_provider)
                        user_message = _build_user_message(
                            query, framework_context=framework_context, handoff_notes=handoff_notes
                        )
                        user_content = _with_native_refs(user_message, native_refs)
                        continue
                    except Exception:
                        # Even a turn that fails may have already mid-turn
                        # switched tool sets (e.g. via switch_to_developer_mode)
                        # before the failure. The caller's sticky
                        # active_tool_set (EisyUIContext) must reflect *that*
                        # tool set, not whichever one the turn started in --
                        # otherwise a recovery command like /new-session,
                        # which acts on get_active_tool_set(), resets the
                        # wrong (still-healthy) tool set's session while the
                        # actually-broken one is left untouched.
                        # connection_context is Any (None for non-UI callers,
                        # e.g. tests/CLI) -- getattr guards both cases.
                        set_active_tool_set = getattr(connection_context, "set_active_tool_set", None)
                        if callable(set_active_tool_set):
                            set_active_tool_set(current_tool_set)
                        raise

                # new_messages is persisted verbatim, including its own
                # ui_context-wrapped first element (see loop.py's
                # new_messages = [{"role": "user", "content": user_message}])
                # -- not swapped back to the clean `query` the way
                # ConversationTurn.query itself is. That swap was tried and
                # measured to defeat Anthropic's prompt caching: a replayed
                # prefix must be byte-identical to what was actually sent (and
                # cached) during this turn for the *next* turn to get a cache
                # hit on it, and the wrapped text is exactly what was actually
                # sent. A later turn's own ui_context is always appended fresh
                # at the end of its own user_message regardless, so an older
                # wrapped snapshot sitting earlier in history is harmless.
                # Stored without any search request that never got a result:
                # one left unresolved at the end of its own turn never will be,
                # and replaying it 400s every later turn (see
                # history_repair.py). Done here so it never reaches disk; the
                # replay-time repair in _build_history_messages remains the
                # backstop for turns saved before this existed.
                if native_refs:
                    # The images/PDFs were sent with this turn's message only. Persist a
                    # short note instead of the references, so later turns neither resend
                    # them nor carry dangling file paths -- and mark them delivered.
                    new_messages[0] = {**new_messages[0], "content": f"{user_message}\n\n{delivered_note(native_refs)}"}
                    try:
                        await asyncio.to_thread(
                            self.session_store.attachments.mark_delivered,
                            session_id,
                            delivery[0],
                            delivery[1],
                            [ref["id"] for ref in native_refs],
                        )
                    except Exception:
                        logger.warning("unified: couldn't mark attachments as delivered", exc_info=True)
                new_messages = drop_unpaired_web_search_blocks(new_messages)
                history.append(query, final_text, new_messages, provider=current_provider)
                # Write-through, still inside the lock so a concurrent request
                # for this same key can't observe a partially-saved turn.
                await self.session_store.persist(session_id, current_tool_set, current_session_num, durable=durable_session)

            return IntentHandlerResult(
                intent="unified", output={"text": final_text, "active_tool_set": current_tool_set}
            )
        finally:
            if scope_token is not None:
                current_scope.reset(scope_token)
            await self._notify_busy_end()
