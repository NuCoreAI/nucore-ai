"""The genuine multi-turn agentic tool-calling loop.

Replaces the router's pre-planned ``route_plan``/``_execute_route_plan``
(runtime.py) with the pattern every major provider's native tool-calling API
is actually designed for: call a tool, get a result, decide whether to call
another tool or answer -- repeated in one continuous conversation, tools
staying enabled the whole time (unlike ``_synthesize_tool_result_response``,
which makes exactly one tool-call round then a separate call with
``tools=[]``).
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from .adapters import LLMAdapter, ToolCall, ToolSpec
from .fabrication_guard import detect_completion_claim
from utils import get_logger, get_prompt_log_manager
from .history_compaction import estimate_tokens

logger = get_logger(__name__)

ToolDispatch = Callable[[str, dict[str, Any]], Awaitable[Any]]

# A tool result carrying this key (see design/developers/merged-toolsets.md's
# "switch_to_developer_mode"/"switch_to_customer_mode" tools) tells the loop
# to stop immediately rather than feed the result back for another round --
# AgenticLoop itself has no notion of "tool sets"; it just recognizes this
# one generic unwind signal and raises ToolSetSwitchRequested, leaving the
# caller (UnifiedRuntime.handle_query) to decide what building a fresh loop
# for the other tool set means.
SWITCH_TOOL_SET_KEY = "__switch_tool_set_to__"


class ToolSetSwitchRequested(Exception):
    """Raised out of :meth:`AgenticLoop.run` when a dispatched tool's result
    carries :data:`SWITCH_TOOL_SET_KEY` -- see that constant's docstring.

    *handoff_summary* is the model-authored summary of what the customer
    wants/why it's switching (from the switch tool's required
    ``handoff_summary`` argument -- see tool_set_switch.py) -- the only
    place the context that's about to be discarded (this tool set's own
    conversation history, which deliberately never gets shared with the
    other tool set) still exists. ``None`` only for a caller that doesn't
    pass one through (e.g. an old/malformed tool call missing the arg).
    """

    def __init__(self, target_tool_set: str, *, handoff_summary: str | None = None) -> None:
        self.target_tool_set = target_tool_set
        self.handoff_summary = handoff_summary
        super().__init__(f"tool-set switch requested: {target_tool_set!r}")

# See fabrication_guard.py's docstring for what this catches and what it
# doesn't. Returned instead of a fabricated claim once corrective retries
# (see max_fabrication_retries) are exhausted in "block" mode.
_FABRICATION_FALLBACK_TEXT = (
    "I'm not fully sure that completed correctly -- please check, or ask me to try again."
)

# Prepended to whatever the customer ends up seeing once a fabrication retry
# fires -- a live-streaming customer may already have seen the fabricated
# round's text (streaming forwards chunks as they're generated, before this
# round's full text is assembled and checked -- see the retry branch below),
# so the fix is never truly silent; this makes that explicit instead of
# splicing an unrelated second answer on with no acknowledgement.
_FABRICATION_RETRY_NOTICE = "Internal error, let me try again.\n\n"

# A max_tokens-truncated response is never trusted as-is -- partial text and
# a partial (possibly invalid-JSON) tool call are both discarded in favor of
# this hardcoded notice. Same "structurally can't fabricate a claim"
# reasoning as the max_iterations fallback below.
_TRUNCATED_TEXT = (
    "My response got cut off before I could finish -- I ran out of space to complete that. "
    "Please ask me to continue, or narrow the request."
)

# A round with no text and no tool calls is never a real answer -- typically a
# reasoning model that spent its whole output budget thinking, or a response
# the provider blocked. Returned instead of a blank reply, and kept out of
# history as an empty assistant turn.
_EMPTY_RESPONSE_TEXT = (
    "The model returned an empty reply -- it may have run out of room while thinking, or the "
    "response may have been blocked. Please try again or rephrase; if this keeps happening, "
    "ask your administrator to raise max_tokens for this model."
)


class AgenticLoop:
    """Drives one query through repeated generate/tool-execute rounds."""

    def __init__(
        self,
        *,
        llm_client: LLMAdapter,
        tool_specs: list[ToolSpec],
        dispatch: ToolDispatch,
        max_iterations: int = 8,
        fabrication_guard_mode: str = "log",
        max_fabrication_retries: int = 1,
        extra_tools: list[dict[str, Any]] | None = None,
        on_raw_response: Callable[[Any], Any] | None = None,
    ) -> None:
        """*extra_tools*/*on_raw_response* exist for plugin_authoring's
        Claude-native web search path (run_unified_runtime.py's
        ``_resolve_tool_set``) -- unset by every other caller, including the
        customer tool set, which never touches either.

        *extra_tools* are raw provider-tool dicts (e.g. Anthropic's
        ``{"type": "web_search_20250305", ...}`` server tool) appended after
        ``export_tools()``'s own output, bypassing the ``ToolSpec``/JSON-file
        loading path entirely -- there is nothing to dispatch for one of
        these; the provider executes it server-side.

        *on_raw_response*, when given, is awaited once per round right after
        ``generate()`` returns, before tool calls (if any) are dispatched --
        it's how a caller harvests evidence out of a server tool's result
        blocks, which never become a ``ToolCall`` and so never reach
        ``dispatch``. Best-effort: an exception here is logged and
        swallowed, never allowed to break the turn.
        """
        self.llm_client = llm_client
        self.tool_specs = tool_specs
        self._exported_tools = llm_client.export_tools(tool_specs) + list(extra_tools or [])
        self.dispatch = dispatch
        self.max_iterations = max_iterations
        self._on_raw_response = on_raw_response
        # "off": the guard never runs. "log": detect and write a
        # fabrication_flag log line, but never change what the customer
        # sees (default -- zero behavior risk). "block": also inject a
        # corrective nudge and force one more round instead of returning
        # the flagged reply, up to max_fabrication_retries times. See
        # fabrication_guard.py and this method's own comments.
        self.fabrication_guard_mode = fabrication_guard_mode
        self.max_fabrication_retries = max_fabrication_retries

    @staticmethod
    def _canonical_to_tool_calls(canonical: list[dict[str, Any]]) -> list[ToolCall]:
        return [
            ToolCall(
                call_id=str(tc.get("id", "")),
                name=str(tc.get("name", "")),
                args=tc.get("input") or {},
                provider="",
                raw=tc,
            )
            for tc in canonical
        ]

    @staticmethod
    def _report_usage(on_usage: Callable[[str, dict[str, Any]], Any] | None, kind: str, usage: dict[str, Any]) -> None:
        if on_usage is None:
            return
        try:
            on_usage(kind, usage)
        except Exception as exc:
            logger.error("unified: on_usage hook failed: %s", exc)

    async def summarize(
        self,
        *,
        system_prompt: str | list[str],
        history_messages: list[dict[str, Any]],
        instruction: str,
        llm_config: dict[str, Any] | None = None,
        max_tokens: int,
        on_usage: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> str:
        """A fork of :meth:`run`'s round-1 request: the same system sections,
        the same history, and this loop's own exported tools -- so a provider
        with prompt caching reads the already-cached conversation instead of
        reprocessing it -- followed by one final ``user`` message holding
        *instruction*. The model is told not to call tools (``tool_choice``
        none), nothing is streamed to the user, and the reply is capped at
        *max_tokens*. Returns the reply text (empty string when there is
        none); any provider error propagates to the caller.
        """
        sections = [system_prompt] if isinstance(system_prompt, str) else list(system_prompt)
        messages: list[dict[str, Any]] = (
            [{"role": "system", "content": section} for section in sections if section]
            + list(history_messages)
            + [{"role": "user", "content": instruction}]
        )
        config = dict(llm_config or {})
        config.pop("stream_handler", None)
        config["stream"] = False
        config["max_tokens"] = max_tokens
        config["cache_messages"] = True
        config["tool_choice"] = {"type": "none"}
        response = await self.llm_client.generate(messages=messages, config=config, tools=self._exported_tools)
        response = response or {}
        usage = response.get("usage") or {}
        if usage:
            await get_prompt_log_manager().write_usage("unified (compaction fork)", usage)
            self._report_usage(on_usage, "compaction fork", usage)
        return (response.get("text") or response.get("content") or "").strip()

    async def run(
        self,
        *,
        system_prompt: str | list[str],
        history_messages: list[dict[str, Any]],
        user_message: str | list[dict[str, Any]],
        llm_config: dict[str, Any] | None = None,
        on_usage: Callable[[str, dict[str, Any]], Any] | None = None,
        mid_turn_budget: int | None = None,
        on_mid_turn_over_budget: Callable[[int, int, int], Any] | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Run the loop for one user turn.

        *on_usage*, when given, is called with ``("round", usage)`` after each
        model request. *mid_turn_budget*/*on_mid_turn_over_budget*: observation
        only -- before each round after the first, if the conversation sent so
        far (history plus this turn's messages, system sections excluded) is
        estimated above the budget, the callback gets ``(round, tokens,
        budget)``; it fires again only when the estimate passes the next
        multiple of the budget. Nothing is compacted or changed. Both hooks
        are best-effort: an exception is logged and never breaks the turn.

        ``system_prompt`` may be a list of sections, ordered least-to-most
        volatile (see prompt_builder.build_system_prompt_sections); each
        becomes its own system message so an adapter can give each its own
        cache breakpoint, independent of how often the others change.

        Returns:
            ``(final_text, new_messages)`` -- the model's final answer, and
            the messages generated this turn (the user turn plus every
            tool-call/tool-result round trip and the final assistant reply),
            for a caller that wants to persist the full turn.
        """
        sections = [system_prompt] if isinstance(system_prompt, str) else list(system_prompt)
        messages: list[dict[str, Any]] = (
            [{"role": "system", "content": section} for section in sections if section]
            + list(history_messages)
            + [{"role": "user", "content": user_message}]
        )
        new_messages: list[dict[str, Any]] = [{"role": "user", "content": user_message}]
        # UnifiedRuntime.handle_query sets this to the caller's per-conversation
        # session id (the same one GrokAdapter reads back out for its
        # x-grok-conv-id header) -- passed through to the prompt log purely to
        # scope its cross-turn content dedup (see PromptLogManager.write), not
        # used for anything else here.
        conversation_id = (llm_config or {}).get("session_id")
        # Whether any tool has actually been dispatched anywhere in this
        # turn yet -- the fabrication guard's precondition (see
        # fabrication_guard.py's docstring for why "no tool call at all",
        # not "no *matching* tool call", is what keeps this tool-agnostic).
        any_tool_dispatched = False
        fabrication_retries = 0
        # Set once a fabrication retry actually fires; prepended to whatever
        # text the customer ends up seeing (see _FABRICATION_RETRY_NOTICE).
        pending_notice = ""

        mid_turn_crossings = 0
        for iteration in range(self.max_iterations):
            intent_name = f"unified (round {iteration + 1})"
            if iteration > 0 and mid_turn_budget and on_mid_turn_over_budget is not None:
                try:
                    in_flight = estimate_tokens(
                        json.dumps([m for m in messages if m.get("role") != "system"], ensure_ascii=False, default=str)
                    )
                    if in_flight > mid_turn_budget * (mid_turn_crossings + 1):
                        mid_turn_crossings = in_flight // mid_turn_budget
                        result = on_mid_turn_over_budget(iteration + 1, in_flight, mid_turn_budget)
                        if hasattr(result, "__await__"):
                            await result
                except Exception as exc:
                    logger.error("unified: mid-turn budget hook failed: %s", exc)
            await get_prompt_log_manager().write(intent_name, messages, conversation_id=conversation_id)
            round_config = dict(llm_config or {})
            # Opt into ClaudeAdapter.generate()'s trailing conversation cache
            # breakpoint (see its own docstring/_with_message_cache_breakpoint)
            # -- every round here resends the whole accumulated `messages`
            # list, including every prior round's tool_use/tool_result
            # content from this same turn, so without this each round pays
            # full price to reprocess what the previous round already sent.
            # ClaudeAdapter makes room under the API's 4-breakpoint cap by
            # dropping the volatile system tail's breakpoint when needed;
            # every other adapter simply ignores an unrecognized config key.
            round_config["cache_messages"] = True
            raw_response = await self.llm_client.generate(
                messages=messages,
                config=round_config,
                tools=self._exported_tools,
            )
            if self._on_raw_response is not None:
                try:
                    await self._on_raw_response(raw_response)
                except Exception as exc:
                    logger.error("unified: on_raw_response hook failed: %s", exc)
            usage = raw_response.get("usage") or {}
            if usage:
                await get_prompt_log_manager().write_usage(intent_name, usage)
                self._report_usage(on_usage, "round", usage)
            stop_reason = raw_response.get("stop_reason")
            if stop_reason:
                logger.info("unified: round %d stop_reason=%s", iteration + 1, stop_reason)
            finish_reason = raw_response.get("finish_reason")
            if finish_reason:
                logger.info("unified: round %d finish_reason=%s", iteration + 1, finish_reason)
            if stop_reason == "max_tokens":
                # Never trust a truncated reply or a truncated (possibly
                # invalid-JSON) tool call -- discard whatever came through
                # and say so explicitly, rather than silently treating a
                # cut-off response as complete.
                text = _TRUNCATED_TEXT
                assistant_message = {"role": "assistant", "content": text}
                messages.append(assistant_message)
                new_messages.append(assistant_message)
                await get_prompt_log_manager().write_flag(
                    intent_name,
                    "truncated_max_tokens",
                    {"iteration": iteration + 1},
                    conversation_id=conversation_id,
                )
                await get_prompt_log_manager().write(intent_name, messages, conversation_id=conversation_id)
                return text, new_messages
            if stop_reason == "pause_turn":
                # Anthropic's continuation protocol for a long-running server
                # tool (e.g. a web_search still in progress): resend the
                # exact paused content back unmodified and let the next
                # round continue it -- never treat this as a final answer.
                # build_text_round_trip_messages already knows how to
                # preserve non-text blocks (server_tool_use,
                # web_search_tool_result, thinking) for a round with no
                # client tool_use for parse_tool_calls to find -- reuse it
                # here with an empty text fallback, since pause_turn always
                # carries non-text blocks (that's why it paused). Checked
                # before canonical_calls below so it takes priority over the
                # "no tool calls -> final answer" branch.
                build_text_round_trip = getattr(self.llm_client, "build_text_round_trip_messages", None)
                if build_text_round_trip is not None:
                    round_trip_messages = build_text_round_trip(raw_response=raw_response, text="")
                else:
                    round_trip_messages = [{"role": "assistant", "content": raw_response.get("content") or ""}]
                messages.extend(round_trip_messages)
                new_messages.extend(round_trip_messages)
                continue
            canonical_calls = raw_response.get("tool_calls") or []
            if not canonical_calls:
                text = raw_response.get("text") or raw_response.get("content") or ""
                if not isinstance(text, str):
                    text = str(text)
                if not text.strip():
                    logger.warning(
                        "unified: round %d returned no text and no tool calls (stop_reason=%s, finish_reason=%s, usage=%s)",
                        iteration + 1,
                        stop_reason,
                        finish_reason,
                        usage,
                    )
                    await get_prompt_log_manager().write_flag(
                        intent_name,
                        "empty_response",
                        {
                            "iteration": iteration + 1,
                            "stop_reason": stop_reason,
                            "finish_reason": finish_reason,
                            "usage": usage,
                        },
                        conversation_id=conversation_id,
                    )
                    assistant_message = {"role": "assistant", "content": _EMPTY_RESPONSE_TEXT}
                    messages.append(assistant_message)
                    new_messages.append(assistant_message)
                    await get_prompt_log_manager().write(intent_name, messages, conversation_id=conversation_id)
                    return _EMPTY_RESPONSE_TEXT, new_messages
                # Set when `text` below stops being this round's own
                # original model output (the fabrication guard substituted
                # a hardcoded fallback) -- see the round-trip-message choice
                # after the guard block.
                fallback_substituted = False

                if not any_tool_dispatched and self.fabrication_guard_mode != "off":
                    claim = detect_completion_claim(text)
                    if claim:
                        await get_prompt_log_manager().write_flag(
                            intent_name,
                            "fabrication_flag",
                            {"pattern": claim, "text": text, "iteration": iteration + 1},
                            conversation_id=conversation_id,
                        )
                        if (
                            self.fabrication_guard_mode == "block"
                            and fabrication_retries < self.max_fabrication_retries
                        ):
                            fabrication_retries += 1
                            nudge = {
                                "role": "user",
                                "content": (
                                    "(system note, not from the customer: your last reply claimed "
                                    "an action was completed, but no tool was called this turn. "
                                    "Call the tool the customer's request actually needs, or -- if "
                                    "nothing needs calling -- answer again without that claim.)"
                                ),
                            }
                            messages.append(nudge)
                            new_messages.append(nudge)
                            pending_notice = _FABRICATION_RETRY_NOTICE
                            stream_handler = (llm_config or {}).get("stream_handler")
                            if callable(stream_handler):
                                # Best-effort -- a live customer may already
                                # have seen the fabricated round's text
                                # stream out (chunks forward as they're
                                # generated, before this check ever runs), so
                                # surface the correction immediately rather
                                # than only once the retry finishes. A
                                # streaming hiccup here must never break the
                                # loop over what's just an acknowledgement.
                                try:
                                    await stream_handler(_FABRICATION_RETRY_NOTICE, False)
                                except Exception:
                                    pass
                            continue
                        if self.fabrication_guard_mode == "block":
                            # Retries exhausted -- don't hand back the
                            # flagged claim either; a known-safe non-claim
                            # beats a possibly-false "Done".
                            await get_prompt_log_manager().write_flag(
                                intent_name,
                                "fabrication_retry_exhausted",
                                {"text": text, "iteration": iteration + 1},
                                conversation_id=conversation_id,
                            )
                            text = _FABRICATION_FALLBACK_TEXT
                            fallback_substituted = True

                text = pending_notice + text
                # Preserve this round's full provenance (e.g. a native
                # web-search call's content blocks/output items) in history
                # instead of flattening to plain text -- otherwise a later
                # round has no way to tell whether this round actually
                # searched versus answered from memory, and has to guess
                # from this text alone (see adapters' own
                # build_text_round_trip_messages docstring). Skipped
                # whenever `text` isn't this round's own untouched model
                # output -- a retry notice was prepended, or the
                # fabrication guard substituted a hardcoded fallback --
                # since the original content wouldn't match what's being
                # stored anyway; also skipped for an `llm_client` that
                # doesn't define the hook (e.g. a test double), which keeps
                # today's exact behavior.
                build_text_round_trip = getattr(self.llm_client, "build_text_round_trip_messages", None)
                if pending_notice or fallback_substituted or build_text_round_trip is None:
                    round_trip_messages = [{"role": "assistant", "content": text}]
                else:
                    round_trip_messages = build_text_round_trip(raw_response=raw_response, text=text)
                messages.extend(round_trip_messages)
                new_messages.extend(round_trip_messages)
                # Log the actual final answer within its own turn -- write()
                # is otherwise only ever called before a generate() call, so
                # without this, a turn's final reply was never captured live;
                # it only ever showed up (if at all) retroactively, mislabeled
                # under the *next* turn's timestamp, once that next turn's
                # reconstructed history happened to include it.
                await get_prompt_log_manager().write(intent_name, messages, conversation_id=conversation_id)
                return text, new_messages

            any_tool_dispatched = True
            tool_calls = self._canonical_to_tool_calls(canonical_calls)
            logger.info(
                "unified: round %d tool calls: %s",
                iteration + 1,
                [(tc.name, tc.args) for tc in tool_calls],
            )
            # Sequential, not asyncio.gather -- tool calls in the same turn can
            # have real ordering dependencies (pair a device, then reference it
            # in a scene/routine; stage one item, then another that assumes the
            # first already landed). That used to be masked by every IoXWrapper
            # HTTP call being fake-async (a blocking `requests` call dressed up
            # in an async def), which meant a "concurrently" gathered call's
            # blocking I/O monopolized the single-threaded loop and accidentally
            # serialized everything anyway. Now that HTTP calls are genuinely
            # async (httpx.AsyncClient), gather would let a later call's REST
            # request actually interleave with and outrace an earlier call's
            # still-in-flight one for the same device/state -- e.g. a
            # multi_device_scene role-check racing ahead of the pair_device
            # call adding that very device, reporting it "not available" even
            # though it was, moments later, added successfully.
            tool_results = []
            for tc in tool_calls:
                result = await self.dispatch(tc.name, tc.args)
                if isinstance(result, dict) and SWITCH_TOOL_SET_KEY in result:
                    # Unwind immediately -- don't dispatch any remaining tool
                    # calls in this round or build round-trip messages; the
                    # caller is about to build a fresh loop for the other
                    # tool set and continue the same turn there instead.
                    raise ToolSetSwitchRequested(
                        result[SWITCH_TOOL_SET_KEY], handoff_summary=result.get("handoff_summary")
                    )
                tool_results.append(result)
            logger.info("unified: round %d tool results: %s", iteration + 1, list(tool_results))

            round_trip = self.llm_client.build_tool_round_trip_messages(
                raw_response=raw_response,
                tool_calls=tool_calls,
                tool_results=list(tool_results),
                config=llm_config,
            )
            messages.extend(round_trip)
            new_messages.extend(round_trip)

        logger.warning("AgenticLoop hit max_iterations=%d without a final answer", self.max_iterations)
        # No fabrication-guard check here: this text is a hardcoded constant,
        # never model-generated, so it structurally can't claim an action
        # that didn't happen.
        fallback = pending_notice + (
            "I wasn't able to finish that within the allowed number of steps -- "
            "please try rephrasing or breaking it into smaller requests."
        )
        fallback_message = {"role": "assistant", "content": fallback}
        messages.append(fallback_message)
        new_messages.append(fallback_message)
        await get_prompt_log_manager().write(intent_name, messages, conversation_id=conversation_id)
        return fallback, new_messages
