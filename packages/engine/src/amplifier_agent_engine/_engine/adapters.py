"""Translate Amplifier execution into owned records and task lifetimes."""

from __future__ import annotations

import asyncio
import atexit
from collections.abc import Callable
import contextlib
import copy
from dataclasses import replace
import json
import re
import sys
from types import SimpleNamespace
from typing import Any
import uuid

from amplifier_core import AmplifierSession, HookResult, ToolResult
from amplifier_core.llm_errors import (
    ContextLengthError,
    LLMTimeoutError,
    ProviderUnavailableError,
    QuotaExceededError,
    RateLimitError,
    StreamError,
)
from amplifier_module_context_simple import SimpleContextManager

from amplifier_agent_engine._engine import reasoning
from amplifier_agent_engine._engine.builtin_tools import PipeDrains, uses_patch
from amplifier_agent_engine._engine.configuration import ResolvedConfig, strict_json
from amplifier_agent_engine._engine.effects import PolicyStop, resolution_text
from amplifier_agent_engine._engine.images import (
    content_block,
    describe,
    described_blocks,
    provider_refusal,
    refuses_images,
    rejects_request,
    reported_capabilities,
    request_holds_image,
    request_refusal,
    result_blocks,
)
from amplifier_agent_engine._engine.native_exit import wait_for_native_threads
from amplifier_agent_engine._engine.ports import Observer
from amplifier_agent_engine._engine.prompt import system_instructions, system_message
from amplifier_agent_engine._engine.provider_policy import input_budget, response_selection, response_usage
from amplifier_agent_engine._engine.skill_hooks import HookScope, SkillHooks
from amplifier_agent_engine._records import AgentError, ContentPart, TextPart, ToolResolution, TurnInput, UsageEntry

atexit.register(wait_for_native_threads)


class ProviderHooks:
    def __init__(self, runtime: AmplifierRuntime, hooks: Any) -> None:
        self._runtime, self._hooks = runtime, hooks

    def __getattr__(self, name: str) -> Any:
        return getattr(self._hooks, name)

    async def emit(self, name: str, data: dict[str, Any]) -> Any:
        """Modules call this directly, unlike registered handlers, whose exceptions the
        registry logs and drops. A failure raised here is a ``PolicyStop``, which a
        module's retry on any ``Exception`` cannot catch and repeat."""
        observer = self._runtime.observer
        if name == "provider:retry" and observer is not None and self._runtime.response_streamed:
            # Modules announce a retry before its backoff. Another attempt would stream the
            # response again after this one's deltas were published.
            observer.fail(
                failed_after_output(self._runtime.config.provider, observer.model, str(data.get("error_message", "")))
            )
            raise PolicyStop()
        if observer is not None and re.fullmatch(r"(?:[a-z][a-z0-9-]*\.)+[a-z][a-z0-9_-]*", name):
            try:
                strict_json(data, name)
            except AgentError as error:
                observer.fail(error)
                raise PolicyStop() from error
            fields = {key: value for key, value in data.items() if "." in key}
            observer.extension(name, data.get("payload", data), fields)
        return await self._hooks.emit(name, data)


def failed_after_output(provider: str, model: str, message: str) -> AgentError:
    return AgentError(
        "provider_failed",
        "provider",
        "The provider request failed after output began.",
        "The provider connection dropped after output began, so the request was not repeated. "
        "Start another turn to retry.",
        retryable=True,
        details={"provider": provider, "model": model, "provider_message": message},
    )


def transient(error: Exception) -> bool:
    """Whether another turn may succeed. Some modules clear ``retryable`` once output has
    streamed, because to them it means replaying the same request."""
    if isinstance(error, QuotaExceededError):
        return False
    return isinstance(error, (ProviderUnavailableError, RateLimitError, LLMTimeoutError, StreamError))


def context_exceeded(provider: str, model: str) -> AgentError:
    return AgentError(
        "context_exceeded",
        "provider",
        "The conversation no longer fits the model's context window, even after attempting compaction.",
        "Start a new session before requesting more work.",
        retryable=False,
        details={"provider": provider, "model": model},
    )


class OrchestratorAdapter:
    """The mounted loop. The kernel reports an escaping exception only as text, so an
    overflow the loop could not recover is named here, before it leaves the loop."""

    def __init__(self, runtime: AmplifierRuntime, orchestrator: Any) -> None:
        self.runtime, self.orchestrator = runtime, orchestrator

    def __getattr__(self, name: str) -> Any:
        if name == "orchestrator":
            raise AttributeError(name)
        return getattr(self.orchestrator, name)

    async def execute(self, **kwargs: Any) -> Any:
        try:
            return await self.orchestrator.execute(**kwargs)
        except ContextLengthError as error:
            observer = self.runtime.require_observer()
            observer.fail(context_exceeded(self.runtime.config.provider, observer.model))
            raise PolicyStop() from error


class ProviderCoordinator:
    def __init__(self, runtime: AmplifierRuntime) -> None:
        self._coordinator = runtime.core.coordinator
        self.hooks = ProviderHooks(runtime, self._coordinator.hooks)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._coordinator, name)


# Bytes of an opaque reasoning envelope per input token the provider counts for it.
# Measured against provider token counts: OpenAI encrypted_content ran 11.9 to 13.4 bytes
# per token for items of 2,400 to 3,000 reasoning tokens and more for small items; an
# Anthropic signature ran 3.4 to 4.1, since it counts as the full thinking it encrypts.
# Each ratio sits below its smallest measurement, so the estimate errs high and
# compaction starts early rather than after the window overflows.
OPAQUE_BYTES_PER_TOKEN = {"encrypted_content": 8, "signature": 3}


def _without_opaque(block: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in block.items() if key not in OPAQUE_BYTES_PER_TOKEN}
    if isinstance(result.get("content"), list):
        result["content"] = [_without_opaque(item) if isinstance(item, dict) else item for item in result["content"]]
    return result


def _opaque_tokens(block: dict[str, Any]) -> int:
    tokens = sum(-(-len(str(block[key])) // ratio) for key, ratio in OPAQUE_BYTES_PER_TOKEN.items() if block.get(key))
    if isinstance(block.get("content"), list):
        tokens += sum(_opaque_tokens(item) for item in block["content"] if isinstance(item, dict))
    return tokens


def _estimated_view(message: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """The message without opaque reasoning envelopes, and the tokens those envelopes count."""
    if message.get("role") != "assistant":
        return message, 0
    result, tokens = dict(message), 0
    content = result.get("content")
    blocks = [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    if isinstance(result.get("thinking_block"), dict):
        # Providers send a separate thinking block only when the content carries none.
        if not any(block.get("type") in {"thinking", "redacted_thinking"} for block in blocks):
            tokens += _opaque_tokens(result["thinking_block"])
        result["thinking_block"] = _without_opaque(result["thinking_block"])
    if isinstance(content, list):
        tokens += sum(_opaque_tokens(block) for block in blocks)
        result["content"] = [_without_opaque(block) if isinstance(block, dict) else block for block in content]
    return result, tokens


class StructuredContext(SimpleContextManager):
    """Replace the loop's one explicit turn-entry append with structured messages.

    The engine bounds a completed tool result before emitting it, so conversation
    ingress admits every result the engine kept, plus the envelope an unsuccessful
    resolution carries around its partial output.

    The loop serializes a tool result to text, which for a result holding images is
    their description. The context substitutes the result's blocks, so the model
    receives the images while hooks only ever observe the description.

    A compacted view carries one compaction notice at a fixed position: where the view
    ended when that compaction first took effect. Between compactions the view grows only
    at its end, so every request is a prefix of the next and the provider's prompt cache
    keeps matching. The notice exists only in request views, never in the transcript.
    """

    ENVELOPE_BYTES = 4096
    COMPACT_THRESHOLD = 0.8

    def __init__(self, tool_result_max_bytes: int | None, *, hooks: Any = None) -> None:
        super().__init__(
            compact_threshold=self.COMPACT_THRESHOLD,
            hooks=hooks,
            max_tool_result_bytes=(
                sys.maxsize if tool_result_max_bytes is None else tool_result_max_bytes + self.ENVELOPE_BYTES
            ),
            # The upstream notice trails every view, so no request is a prefix of the next.
            compaction_notice_enabled=False,
        )
        # The compaction stats object the notice describes, its index in the view, and the message.
        self._notice_anchor: tuple[dict[str, Any], int, dict[str, Any]] | None = None
        # Request-only skill context is anchored in batches so later conversation
        # growth extends, rather than changes, the provider-visible prompt prefix.
        self._skill_context_anchors: list[tuple[int, dict[str, Any]]] = []
        self._skill_context_count = 0
        self._skill_context_stats: dict[str, Any] | None = None
        # The input budget the engine sets for the selection in use, or None for the provider's window.
        self.model_budget: Callable[[], int | None] = lambda: None
        self.entry_token: str | None = None
        self.entry_messages: list[dict[str, Any]] = []
        # The current turn's entry token and the text of its input, for observers of the loop's prompt.
        self.entry_prompt: tuple[str, str] | None = None
        self.turn_active = False
        self.assistant_allowance = 0
        self.skill_context: list[str] = []
        self.tool_blocks: dict[str, list[dict[str, Any]]] = {}

    def prepare(self, input: TurnInput) -> str:
        self.entry_token = str(uuid.uuid4())
        self.turn_active = True
        self.assistant_allowance = 0
        self.tool_blocks = {}
        self.entry_messages = [
            {"role": message.role, "content": [content_block(part) for part in message.content]}
            for message in input.history or []
        ]
        if input.content:
            self.entry_messages.append({"role": "user", "content": [content_block(part) for part in input.content]})
        self.entry_prompt = (self.entry_token, describe(input.content))
        return self.entry_token

    async def add_message(self, message: dict[str, Any]) -> None:
        if self.turn_active and message.get("role") == "assistant":
            if self.assistant_allowance == 0:
                return
            self.assistant_allowance -= 1
        if (
            self.entry_token is not None
            and message.get("role") == "user"
            and message.get("content") == self.entry_token
        ):
            self.entry_token = None
            for item in self.entry_messages:
                await super().add_message(item)
            self.entry_messages = []
            return
        blocks = self.tool_blocks.get(message.get("tool_call_id") or "") if message.get("role") == "tool" else None
        if blocks is not None:
            message = {**message, "content": copy.deepcopy(blocks)}
        await super().add_message(message)

    async def get_messages_for_request(
        self, token_budget: int | None = None, provider: Any | None = None
    ) -> list[dict[str, Any]]:
        messages = await super().get_messages_for_request(token_budget=token_budget, provider=provider)
        messages = self._with_compaction_notice(messages)
        return self._with_skill_context(messages)

    def _with_skill_context(self, view: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Insert turn-scoped hook context without changing an earlier request prefix."""
        stats = self._last_compaction_stats
        if self._skill_context_count > len(self.skill_context) or (
            self._skill_context_anchors and self._skill_context_stats is not stats
        ):
            self._reset_skill_context_anchors()

        result = list(view)
        for index, message in self._skill_context_anchors:
            if index > len(result):
                self._reset_skill_context_anchors()
                return self._with_skill_context(view)
            result.insert(index, copy.deepcopy(message))

        additions = self.skill_context[self._skill_context_count :]
        if additions and not self._tail_has_unanswered_tool_calls(result):
            message = {"role": "user", "content": "\n\n".join(additions)}
            self._skill_context_anchors.append((len(result), message))
            self._skill_context_count = len(self.skill_context)
            self._skill_context_stats = stats
            result.append(copy.deepcopy(message))
        return result

    def _reset_skill_context_anchors(self) -> None:
        self._skill_context_anchors = []
        self._skill_context_count = 0
        self._skill_context_stats = None

    def _with_compaction_notice(self, view: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Insert the notice for the latest compaction at the position it was first placed.

        The anchor is keyed on the identity of the compaction stats, so a new compaction
        re-anchors, and stats a failed request assembly rolled back never keep a newer
        anchor. A user message cannot sit between a tool call and its result, so while the
        view ends with unanswered calls a new anchor waits for the next request.
        """
        stats = self._last_compaction_stats
        if not stats or stats.get("strategy_level", 0) < self.compaction_notice_min_level:
            self._notice_anchor = None
            return view
        anchor = self._notice_anchor
        if anchor is None or anchor[0] is not stats or anchor[1] > len(view):
            if self._tail_has_unanswered_tool_calls(view):
                self._notice_anchor = None
                return view
            text = self._format_compaction_notice()
            if not text:
                self._notice_anchor = None
                return view
            notice = {"role": "user", "content": text, "metadata": {"source": "context-compaction", "ephemeral": True}}
            anchor = self._notice_anchor = (stats, len(view), notice)
        _, index, notice = anchor
        return [*view[:index], copy.deepcopy(notice), *view[index:]]

    async def set_messages(self, messages: list[dict[str, Any]]) -> None:
        self._notice_anchor = None
        self._reset_skill_context_anchors()
        await super().set_messages(messages)

    async def clear(self) -> None:
        self._notice_anchor = None
        self._reset_skill_context_anchors()
        await super().clear()

    def _derive_budget(self, token_budget: int | None, provider: Any | None) -> int:
        """An engine budget for the selected model replaces the one its provider reports.

        A budget the loop supplies to fit a request still takes precedence.
        """
        budget = self.model_budget() if token_budget is None else None
        if budget is None:
            return super()._derive_budget(token_budget, provider)
        self._budget_provenance = {"source": "engine_model_budget"}
        return budget

    @property
    def budget(self) -> int | None:
        """The budget the latest request view was compacted against, or None before one."""
        return self._last_effective_budget

    def forget_measurements(self) -> None:
        """Drop what the previous provider measured, so the next request derives its
        budget and token counts from the newly selected model alone."""
        self._last_measured_prompt_tokens = None
        self._last_effective_budget = None

    def _estimate_tokens(self, messages: list[dict[str, Any]]) -> int:
        """Opaque reasoning envelopes are replayed whole until compaction drops their
        messages, so they count at their own ratio rather than as text."""
        views = [_estimated_view(message) for message in messages]
        return super()._estimate_tokens([view for view, _ in views]) + sum(tokens for _, tokens in views)


class ProviderAdapter:
    """The mounted provider. Only the budget and overflow capabilities the loop and
    context discover by attribute pass through; streaming stays on ``complete``."""

    priority = 100
    FORWARDED = frozenset({"get_model_info", "request_budget", "recover_context_overflow"})

    def __init__(self, runtime: AmplifierRuntime, provider: Any, config: ResolvedConfig | None = None) -> None:
        self.runtime, self.provider = runtime, provider
        selected = config or runtime.config
        self.name = selected.provider
        self.config = {"default_model": selected.model}

    def get_info(self) -> Any:
        info = self.provider.get_info()
        defaults = dict(info.defaults)
        defaults["model"] = self.runtime.observer.model if self.runtime.observer else self.runtime.config.model
        return SimpleNamespace(defaults=defaults, capabilities=info.capabilities)

    def parse_tool_calls(self, response: Any) -> Any:
        return self.provider.parse_tool_calls(response)

    def __getattr__(self, name: str) -> Any:
        if name in ProviderAdapter.FORWARDED:
            return getattr(self.__dict__.get("provider"), name)
        raise AttributeError(name)

    async def complete(self, request: Any, **kwargs: Any) -> Any:
        observer = self.runtime.require_observer()
        if observer.cancelled:
            raise asyncio.CancelledError
        refusal = request_refusal(self.name, observer.model, request, self.provider)
        if refusal is not None:
            observer.fail(refusal)
            raise PolicyStop()
        task = asyncio.current_task()
        assert task is not None
        observer.pending.add(task)
        observer.work_started(self.name, observer.model)
        self.runtime.response_chunks = []
        self.runtime.response_pending = True
        self.runtime.response_streamed = False
        try:
            kwargs["model"] = observer.model
            request = request.model_copy(update={"reasoning_effort": observer.reasoning_effort})
            available = self.runtime.skill_hooks.tools()
            editors = ("edit_file", "apply_patch")
            if all(name in available and self.runtime.registry.tools[name].source == "built-in" for name in editors):
                available.discard("edit_file" if uses_patch(observer.model) else "apply_patch")
            if request.tools:
                offered = available
                if observer.inspection_only:
                    offered = {
                        name
                        for name in available
                        if self.runtime.registry.tools[name].read_only_inspection
                        and not self.runtime.registry.tools[name].guard
                    }
                request = request.model_copy(
                    update={
                        "tools": [tool for tool in request.tools if tool.name in offered],
                    }
                )
            response = await self.provider.complete(request, **kwargs)
            actual = getattr(response, "agent_actual_model", None) or observer.model
            observer.work_resolved(self.name, observer.model, actual)
            usage = response_usage(response, self.name, actual)
            if usage is not None:
                observer.usage(usage)
            observer.progress({"context_size": self.runtime.context_size(usage)})
            response_selection(response, observer.model)
            for call in self.provider.parse_tool_calls(response):
                if not isinstance(call.id, str) or not call.id or call.id in self.runtime._call_ids:
                    raise AgentError(
                        "provider_failed",
                        "provider",
                        "The provider supplied a repeated or invalid tool call id.",
                        "Use a provider that identifies each tool request uniquely within the turn.",
                    )
                self.runtime._call_ids.add(call.id)
                if call.name not in available:
                    # A call the request did not offer has no source and runs nothing, so it emits no
                    # tool event. The model receives a correlated "not found" result instead.
                    if self.runtime.config.tool_error_policy == "continue":
                        self.runtime.unoffered_calls.add(call.id)
                        continue
                    raise AgentError(
                        "provider_failed",
                        "provider",
                        f"The model requested the tool {call.name!r}, which the request did not offer.",
                        'Offer that tool, or set tool_error_policy to "continue" so the model can choose an offered '
                        "tool.",
                        details={"tool": call.name, "offered": sorted(tool.name for tool in request.tools or [])},
                    )
                if not isinstance(call.arguments, dict):
                    raise AgentError(
                        "provider_failed",
                        "provider",
                        "The provider supplied invalid tool arguments.",
                        "Use a provider that supplies decoded JSON objects for tool arguments.",
                    )
                strict_json(call.arguments, "tool.arguments")
            text = "".join(block.text for block in response.content or [] if getattr(block, "type", None) == "text")
            streamed = "".join(self.runtime.response_chunks)
            if not streamed and text:
                observer.output(text)
            elif streamed != text:
                error = AgentError(
                    "internal_failed",
                    "internal",
                    "The provider's final text disagrees with its live output.",
                    "Retry with a provider adapter that preserves streamed text.",
                )
                observer.fail(error)
                raise PolicyStop()
            self.runtime.context.assistant_allowance += 1
            self.runtime.response_pending = False
            return response
        except AgentError as exc:
            observer.fail(exc)
            raise PolicyStop() from exc
        except asyncio.CancelledError:
            raise
        except ContextLengthError:
            self.runtime.response_pending = False
            raise
        except Exception as exc:
            if self.runtime.response_streamed and transient(exc):
                observer.fail(failed_after_output(self.name, observer.model, str(exc)))
                raise PolicyStop() from exc
            details = {"provider": self.name, "model": observer.model}
            if rejects_request(exc) and request_holds_image(request):
                if refuses_images(str(exc)):
                    observer.fail(provider_refusal(self.name, observer.model, str(exc)))
                    raise PolicyStop() from exc
                # Any other refusal, such as an image over the provider's size limit, is named in its message.
                details["provider_message"] = str(exc)
            error = AgentError(
                "provider_failed",
                "provider",
                "The provider request failed.",
                "Check provider credentials, availability, and request compatibility before starting another turn.",
                retryable=bool(getattr(exc, "retryable", False)),
                details=details,
            )
            observer.fail(error)
            raise PolicyStop() from exc
        finally:
            observer.pending.discard(task)


class CallerToolAdapter:
    def __init__(self, runtime: AmplifierRuntime, tool: Any) -> None:
        self.runtime, self.tool = runtime, tool
        self.name, self.description, self.input_schema = (
            tool.name,
            tool.description,
            tool.input_schema,
        )

    async def execute(self, arguments: dict[str, Any]) -> ToolResult:
        observer = self.runtime.require_observer()
        if observer.cancelled:
            raise asyncio.CancelledError
        task = asyncio.current_task()
        assert task is not None
        observer.pending.add(task)
        try:
            contexts = getattr(self.runtime.core.coordinator, "_tool_dispatch_contexts", {})
            dispatch = contexts.get(task, {})
            call_id = dispatch.get("tool_call_id")
            if not isinstance(call_id, str):
                error = AgentError(
                    "internal_failed",
                    "internal",
                    "The tool request has no correlation id.",
                    "Install compatible execution dependencies before retrying.",
                )
                observer.fail(error)
                raise PolicyStop()
            if call_id in self.runtime.unoffered_calls:
                # Registered but not offered in this request: answer as the loop does for an unknown name.
                text = f"Error: Tool '{self.name}' not found"
                self.runtime.tool_texts[call_id] = text
                return ToolResult(success=False, output=text, error={"message": text})
            correlated = self.runtime.correlate(call_id)
            resolution = await self.runtime.call_tool(self.tool, correlated, arguments)
            parts = observer.tool_parts.get(correlated) if resolution.outcome == "completed" else None
            if parts is not None:
                self.runtime.context.tool_blocks[call_id] = result_blocks(parts)
            result = ToolResult(
                success=resolution.outcome == "completed",
                output=resolution.content
                if resolution.outcome == "completed"
                else json.loads(resolution_text(resolution)),
                error=vars(resolution.error) if resolution.error else None,
            )
            self.runtime.tool_texts[call_id] = result.get_serialized_output()
            return result
        except AgentError as exc:
            observer.fail(exc)
            raise PolicyStop() from exc
        finally:
            observer.pending.discard(task)


class DelegatedObserver:
    def __init__(self, parent: Observer, model: str, reasoning_effort: str | None) -> None:
        self.parent, self.model = parent, model
        self.reasoning_effort = reasoning_effort
        self.reasoning_ceiling = parent.reasoning_ceiling
        self.parts: list[str] = []
        self._reasoning: list[str] = []
        self.error: Exception | None = None

    @property
    def cancelled(self) -> bool:
        return self.parent.cancelled

    @property
    def pending(self) -> set[asyncio.Task[Any]]:
        return self.parent.pending

    @property
    def inspection_only(self) -> bool:
        return self.parent.inspection_only

    @property
    def tool_parts(self) -> dict[str, list[ContentPart]]:
        return self.parent.tool_parts

    def output(self, text: str) -> None:
        self.parts.append(text)

    def reasoning(self, text: str, *, final: bool = False) -> None:
        """Buffer the block and forward it whole, so concurrent children never interleave their reasoning."""
        if not final:
            self._reasoning.append(text)
            return
        block = "".join(self._reasoning)
        self._reasoning.clear()
        if block:
            self.parent.reasoning(block)
        self.parent.reasoning("", final=True)

    def flush_reasoning(self) -> None:
        """Forward a block the child's work ended without closing."""
        if self._reasoning:
            self.reasoning("", final=True)

    def work_started(self, provider: str | None = None, model: str | None = None) -> None:
        self.parent.work_started(provider, model or self.model)

    def work_resolved(self, provider: str, requested: str, actual: str) -> None:
        self.parent.work_resolved(provider, requested, actual)

    def usage(self, entry: UsageEntry) -> None:
        self.parent.usage(entry)

    def extension(self, name: str, payload: Any, fields: dict[str, Any]) -> None:
        self.parent.extension(name, payload, fields)

    def progress(self, data: Any) -> None:
        return None

    def fail(self, error: Exception) -> None:
        self.error = error
        self.parent.fail(error)

    async def call_tool(self, tool: Any, call_id: str, arguments: dict[str, Any]) -> ToolResolution:
        return await self.parent.call_tool(tool, call_id, arguments)


def observation_hooks(config: ResolvedConfig) -> list[dict[str, Any]]:
    """Redaction runs at priority 10, ahead of the capture at 100, so the capture holds
    redacted payloads. The capture hook warns whenever its root differs from the CLI's
    environment-selected root, which is always the case here, so only its errors are
    logged; forwarding trouble is still recorded under ``context-intelligence-logs``."""
    return [
        {"module": "hook-redaction", "config": {}},
        {
            "module": "hook-context-intelligence",
            "config": {
                "base_path": str(config.sessions_directory.parent),
                "project_slug": config.sessions_directory.name,
                "workspace": config.sessions_directory.name,
                "forwarding_log_dir": str(config.sessions_directory / "context-intelligence-logs"),
                "destinations": copy.deepcopy(config.context_intelligence),
                "close_drain_timeout": 2.0,
                "log_level": "ERROR",
            },
        },
    ]


class AmplifierRuntime:
    def __init__(
        self,
        config: ResolvedConfig,
        *,
        session_id: str,
        parent_id: str | None = None,
        resumed: bool = False,
        capture: bool = True,
        pipe_drains: PipeDrains | None = None,
    ) -> None:
        self.config = config
        # Delegated runtimes share the root's drains, so a descendant outlives its delegation.
        self.pipe_drains = PipeDrains() if pipe_drains is None else pipe_drains
        self._owns_pipe_drains = pipe_drains is None
        self.session_id = session_id
        self.capture = capture
        self.observer: Observer | None = None
        self.response_chunks: list[str] = []
        self.response_pending = False
        # Whether the current provider call has published an output or reasoning delta.
        self.response_streamed = False
        self.provider: Any = None
        self.core = AmplifierSession(
            {
                "session": {
                    "orchestrator": {
                        "module": "loop-streaming",
                        "config": {
                            "max_iterations": -1,
                            "min_delay_between_calls_ms": 0,
                            "stream_delay": 0,
                        },
                    },
                    "context": {
                        "module": "context-simple",
                        "config": {"compact_threshold": StructuredContext.COMPACT_THRESHOLD},
                    },
                },
                "hooks": observation_hooks(config) if capture else [],
            },
            session_id=session_id,
            parent_id=parent_id,
            is_resumed=resumed,
        )
        self.context = StructuredContext(config.tool_result_max_bytes, hooks=self.core.coordinator.hooks)
        self.context.model_budget = lambda: input_budget(
            self.config.provider, self.observer.model if self.observer else self.config.model
        )
        self._closed = False
        self._turn_start = 0
        self._instruction_count = 0
        self.registry: Any = None
        self.parent_registry: Any = None
        self.allowed_tools: tuple[str, ...] | None = None
        self._provider_factory: Any = None
        self._children: set[AmplifierRuntime] = set()
        self._delegate_slots = asyncio.Semaphore(4)
        self._call_prefix = ""
        self._call_ids: set[str] = set()
        self.unoffered_calls: set[str] = set()
        # The text the model reads for each settled tool call, by the loop's call id, until its tool:post.
        self.tool_texts: dict[str, str] = {}
        self.skill_hooks = HookScope(self)
        self.inherited_skill_hooks: tuple[SkillHooks, ...] = ()
        self.delegated = False
        # False when the configured instructions already carry the smart tools section, as a delegated child's
        # inherited instructions do.
        self.smart_tools_section = True

    async def initialize(self, provider_factory: Any) -> None:
        from amplifier_agent_engine._engine.tools import prepare_tools

        self._provider_factory = provider_factory
        try:
            self.core.coordinator.register_capability("session.working_dir", str(self.config.working_directory))
            await self.core.initialize()
            await self.core.coordinator.mount(
                "orchestrator", OrchestratorAdapter(self, self.core.coordinator.get("orchestrator"))
            )
            await self.core.coordinator.mount("context", self.context)
            register = getattr(self.core.coordinator, "register_capability", None)
            if callable(register):
                register(
                    "context.request_retention",
                    self.context.get_messages_for_request_retaining,
                )
                register("context.foreground_usage", self.context.claim_foreground_usage)
            await self.context.add_message(
                {
                    "role": "system",
                    "content": system_message(
                        self.config, smart_tools=self.config.smart_tools and self.smart_tools_section
                    ),
                }
            )
            self._instruction_count = 1
            self.provider = await provider_factory(self.config, ProviderCoordinator(self))
            await self.core.coordinator.mount(
                "providers", ProviderAdapter(self, self.provider), name=self.config.provider
            )
            self.registry = await prepare_tools(self)
            self.skill_hooks.validate_tools()
            for tool in self.registry.tools.values():
                await self.core.coordinator.mount("tools", CallerToolAdapter(self, tool), name=tool.name)
            self.core.coordinator.hooks.register("llm:stream_block_delta", self._delta, name="agent-output")
            self.core.coordinator.hooks.register("llm:stream_block_end", self._block_stop, name="agent-reasoning")
            self.core.coordinator.hooks.register(
                "tool:post", self._tool_result_boundary, priority=200, name="agent-tool-result"
            )
            self.core.coordinator.hooks.register(
                "context:compaction", self._compaction, name="agent-context-compaction"
            )
            for event in ("prompt:submit", "execution:start"):
                self.core.coordinator.hooks.register(event, self._entry_prompt, priority=5, name="agent-entry-prompt")
        except BaseException:
            await self.close()
            raise

    async def _delta(self, event: str, data: dict[str, Any]) -> HookResult:
        observer = self.observer
        if observer is not None:
            if data.get("block_type") == "text" and isinstance(data.get("text"), str):
                self.response_chunks.append(data["text"])
                self.response_streamed = True
                observer.output(data["text"])
            elif data.get("block_type") == "thinking" and isinstance(data.get("text"), str):
                self.response_streamed = True
                observer.reasoning(data["text"])
        return HookResult()

    async def _tool_result_boundary(self, event: str, data: dict[str, Any]) -> HookResult:
        """Observation hooks run first and see a redacted copy of the tool result; the loop
        treats any ``result`` a hook sets, ``None`` included, as the text the model reads.
        Setting the actual result's text after the observers keeps redaction out of it."""
        text = self.tool_texts.pop(data.get("tool_call_id") or "", None)
        if text is None:
            return HookResult()
        return HookResult(action="modify", data={**data, "result": text})

    async def _entry_prompt(self, event: str, data: dict[str, Any]) -> HookResult:
        """The loop's prompt is the context's entry token. Ahead of redaction and the capture,
        observers receive the text of the turn's input instead; the loop ignores the change."""
        entry = self.context.entry_prompt
        if entry is None or data.get("prompt") != entry[0]:
            return HookResult()
        return HookResult(action="modify", data={**data, "prompt": entry[1]})

    async def _compaction(self, event: str, data: dict[str, Any]) -> HookResult:
        """Report that the request view was compacted; the transcript is unchanged."""
        observer = self.observer
        if observer is not None:
            context: dict[str, Any] = {"compacted": True}
            for field, key in (
                ("estimated_tokens_before", "before_tokens"),
                ("estimated_tokens_after", "after_tokens"),
                ("budget", "budget"),
            ):
                value = data.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    context[field] = value
            observer.progress({"context": context})
        return HookResult()

    def context_size(self, usage: UsageEntry | None) -> dict[str, int]:
        """The ``context_size`` progress payload for a model request that reported ``usage``.

        Like the context's own measurement, prompt size is ``tokens_in``, which already
        holds cache reads, plus cache writes; an unreported cache-write count adds nothing.
        A delegated observer drops the payload, so only primary work reports it.
        """
        size: dict[str, int] = {}
        if usage is not None and usage.tokens_in is not None:
            size["tokens"] = usage.tokens_in + (usage.cache_write_tokens or 0)
        budget = self.context.budget
        if budget is not None and budget > 0:
            size["budget"] = budget
        return size

    async def _block_stop(self, event: str, data: dict[str, Any]) -> HookResult:
        if self.observer is not None and data.get("block_type") == "thinking":
            self.observer.reasoning("", final=True)
        return HookResult()

    def require_observer(self) -> Observer:
        if self.observer is None:
            raise RuntimeError("No active turn owns this execution")
        return self.observer

    def correlate(self, call_id: str) -> str:
        return self._call_prefix + call_id

    async def call_tool(self, tool: Any, call_id: str, arguments: dict[str, Any]) -> ToolResolution:
        if tool.name not in self.skill_hooks.tools():
            raise AgentError(
                "invalid_input",
                "input",
                "The skill scope does not permit this tool.",
                "Use tools within the active skill's allowed-tools restriction.",
                details={"tool": tool.name},
            )
        await self.skill_hooks.run("PreToolUse", name=tool.name, arguments=arguments)
        resolution = await self.require_observer().call_tool(tool, call_id, arguments)
        if resolution.error is None or resolution.error.code != "approval_denied":
            await self.skill_hooks.run(
                "PostToolUse", name=tool.name, arguments=arguments, response=resolution_text(resolution)
            )
        return resolution

    async def delegate(
        self,
        instruction: str,
        *,
        model: str | None = None,
        model_role: str | None = None,
        tools: tuple[str, ...] | None = None,
        instructions: str | None = None,
        skill_hooks: tuple[SkillHooks, ...] = (),
        child_id: str | None = None,
    ) -> str:
        from amplifier_foundation.tracing import generate_sub_session_id

        from amplifier_agent_engine._engine.routing import delegated_model

        observer = self.require_observer()
        selected = await delegated_model(
            self.config.provider,
            observer.model,
            model=model,
            role=model_role,
        )
        available = self.skill_hooks.tools()
        if tools is not None and any(name not in available for name in tools):
            raise AgentError(
                "invalid_input",
                "input",
                "Delegation requested an unavailable tool.",
                "Delegate with tools from the current tool set.",
            )
        async with self._delegate_slots:
            if observer.cancelled:
                raise asyncio.CancelledError
            child_instructions = self.config.instructions
            inherited = instructions is not None
            if inherited:
                child_instructions = "\n\n".join(
                    value
                    for value in (system_instructions(self.config, self.config.smart_tools), instructions)
                    if value
                )
            child = AmplifierRuntime(
                replace(self.config, model=selected, instructions=child_instructions),
                session_id=child_id or generate_sub_session_id(agent_name="skill", parent_session_id=self.session_id),
                parent_id=self.session_id,
                capture=self.capture,
                pipe_drains=self.pipe_drains,
            )
            # Nested delegation multiplies cost, so children never get delegate.
            requested = available if tools is None else tools
            child.allowed_tools = tuple(sorted(name for name in requested if name != "delegate"))
            child.delegated = True
            child.smart_tools_section = not inherited
            child.inherited_skill_hooks = (*self.skill_hooks.active.values(), *skill_hooks)
            if (
                any(scope.commands for scope in child.inherited_skill_hooks)
                and child.allowed_tools is not None
                and "bash" not in child.allowed_tools
            ):
                raise AgentError(
                    "invalid_input",
                    "input",
                    "Delegation excludes bash required by active skill commands.",
                    "Include bash in the delegated tool set while these skill commands are active.",
                )
            child.parent_registry = self.registry
            child._call_prefix = str(uuid.uuid4()) + ":"
            effort = reasoning.delegated(
                self.config.provider, selected, observer.reasoning_ceiling, observer.reasoning_effort, self.provider
            )
            child_observer = DelegatedObserver(observer, selected, effort)
            self._children.add(child)
            try:
                await child.initialize(self._provider_factory)
                if observer.cancelled:
                    raise asyncio.CancelledError
                await child.execute(TurnInput([TextPart(instruction)]), child_observer)
                if child_observer.error is not None:
                    raise PolicyStop()
                return "".join(child_observer.parts)
            finally:
                child_observer.flush_reasoning()
                await child.close()
                self._children.discard(child)

    async def connect(self, config: ResolvedConfig) -> Any:
        """Build and check the provider ``config`` selects, without mounting it."""
        from amplifier_agent_engine._engine.selection import connected

        return await connected(self._provider_factory)(config, ProviderCoordinator(self))

    async def discard(self, provider: Any) -> None:
        if callable(getattr(provider, "close", None)):
            await provider.close()

    async def switch(self, config: ResolvedConfig, provider: Any, messages: list[dict[str, Any]] | None) -> None:
        """Mount ``provider`` in place of the current one, which is closed.

        ``messages`` replaces the conversation after the instructions when the
        selection changes provider. One provider is mounted at a time.
        """
        coordinator = self.core.coordinator
        previous, previous_config = self.provider, self.config
        await coordinator.unmount("providers", name=previous_config.provider)
        try:
            await coordinator.mount("providers", ProviderAdapter(self, provider, config), name=config.provider)
        except BaseException:
            await coordinator.mount(
                "providers", ProviderAdapter(self, previous, previous_config), name=previous_config.provider
            )
            raise
        self.config, self.provider = config, provider
        if messages is not None:
            current = await self.context.get_messages()
            await self.context.set_messages(copy.deepcopy(current[: self._instruction_count] + messages))
            self._turn_start = self._instruction_count + len(messages)
        self.context.forget_measurements()
        # The previous provider is already replaced; a failure closing it changes nothing.
        with contextlib.suppress(Exception):
            await self.discard(previous)

    async def model_capabilities(self, model: str) -> frozenset[str] | None:
        return await reported_capabilities(self.provider, model)

    async def snapshot(self) -> dict[str, Any]:
        messages = copy.deepcopy(await self.context.get_messages())
        snapshot = {
            "version": 1,
            "provider": self.config.provider,
            "messages": messages[self._instruction_count :],
        }
        strict_json(snapshot, "transcript.context")
        return snapshot

    async def restore(self, snapshot: dict[str, Any]) -> None:
        strict_json(snapshot, "transcript.context")
        if snapshot.get("version") != 1 or not isinstance(snapshot.get("messages"), list):
            raise AgentError(
                "internal_failed",
                "session",
                "The saved conversation uses an unsupported context format.",
                "Restore the transcript with a compatible installation.",
            )
        if snapshot.get("provider") != self.config.provider:
            raise AgentError(
                "selector_rejected",
                "selection",
                "The saved conversation belongs to a different provider.",
                "Resume with the original provider or create a new conversation.",
            )
        messages = copy.deepcopy(snapshot["messages"])
        if any(not isinstance(message, dict) or "role" not in message for message in messages):
            raise AgentError(
                "internal_failed",
                "session",
                "The saved conversation contains invalid messages.",
                "Restore an intact transcript before resuming this session.",
            )
        prefix = [
            {
                "role": "system",
                "content": system_message(
                    self.config, smart_tools=self.config.smart_tools and self.smart_tools_section
                ),
            }
        ]
        await self.context.set_messages(prefix + messages)
        self._instruction_count = len(prefix)
        self.context.entry_token = None
        self.context.entry_messages = []
        self._turn_start = len(prefix) + len(messages)

    async def execute(self, input: TurnInput, observer: Observer) -> None:
        self.observer = observer
        self.skill_hooks.begin(self.inherited_skill_hooks)
        self.context.skill_context.clear()
        self.context._reset_skill_context_anchors()
        self._call_ids.clear()
        self.unoffered_calls.clear()
        self.core.coordinator.cancellation.reset()
        self._turn_start = len(await self.context.get_messages())
        entry = self.context.prepare(input)
        try:
            from amplifier_agent_engine._engine.skill_agents import selection

            for header in self.skill_hooks.automatic_selection:
                if await selection(self, header) != observer.model:
                    raise AgentError(
                        "invalid_input",
                        "input",
                        "An automatic skill cannot refine the active primary model.",
                        "Remove auto-load and use context: fork to execute the skill on another model.",
                    )
            await self.core.execute(entry)
            if self.context.entry_token is not None:
                raise RuntimeError("The execution did not consume its structured entry")
            await self.skill_hooks.run("Stop")
        except AgentError as error:
            observer.fail(error)
            raise PolicyStop() from error
        finally:
            self.skill_hooks.clear()
            self.context.skill_context.clear()
            self.context._reset_skill_context_anchors()
            self.context.turn_active = False
            self.observer = None

    def request_cancel(self) -> None:
        self.core.coordinator.cancellation.request_immediate()
        for child in tuple(self._children):
            child.request_cancel()

    async def settle(self, resolutions: list[ToolResolution]) -> None:
        messages = await self.context.get_messages()
        calls = {
            call["id"]: call["tool"]
            for message in messages[self._turn_start :]
            for call in message.get("tool_calls", [])
        }
        known = {resolution.call_id: resolution for resolution in resolutions}
        existing = {
            message.get("tool_call_id") for message in messages[self._turn_start :] if message["role"] == "tool"
        }
        for call_id, name in calls.items():
            resolution = known.get(self.correlate(call_id))
            if resolution is None and call_id in existing:
                continue
            resolution = resolution or ToolResolution(call_id, "cancelled")
            blocks = self.context.tool_blocks.get(call_id) if resolution.outcome == "completed" else None
            content: str | list[dict[str, Any]] = (
                copy.deepcopy(blocks) if blocks is not None else resolution_text(resolution) or ""
            )
            if call_id in existing:
                for message in messages[self._turn_start :]:
                    if message.get("tool_call_id") == call_id:
                        message["content"] = content
            else:
                messages.append(
                    {
                        "role": "tool",
                        "name": name,
                        "tool_call_id": call_id,
                        "content": content,
                    }
                )
        if self.response_pending and self.response_chunks:
            messages.append(
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text} for text in self.response_chunks],
                }
            )
        if calls or (self.response_pending and self.response_chunks):
            await self.context.set_messages(messages)
        self.response_pending = False
        self.response_chunks = []

    async def describe_images(self, resolutions: list[ToolResolution]) -> None:
        """Replace each image block this turn added with its one-line description.

        A tool message takes its resolution's text, as for a result without images.
        """
        texts = {
            resolution.call_id: resolution.content
            for resolution in resolutions
            if resolution.outcome == "completed" and resolution.content is not None
        }
        messages = await self.context.get_messages()
        changed = False
        for index in range(self._turn_start, len(messages)):
            message = messages[index]
            content = described_blocks(message.get("content"))
            if content == message.get("content"):
                continue
            if message.get("role") == "tool":
                content = texts.get(self.correlate(message.get("tool_call_id") or ""), content)
            messages[index] = {**message, "content": content}
            changed = True
        self.context.tool_blocks = {}
        if changed:
            await self.context.set_messages(messages)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for child in tuple(self._children):
                await child.close()
            if self.registry is not None:
                await self.registry.close()
        finally:
            try:
                if self._owns_pipe_drains:
                    await self.pipe_drains.close()
                await self.core.cleanup()
            finally:
                if self.provider is not None and callable(getattr(self.provider, "close", None)):
                    await self.provider.close()
