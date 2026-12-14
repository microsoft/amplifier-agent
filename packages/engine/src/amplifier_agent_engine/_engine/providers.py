"""Construct ecosystem providers behind immutable connection and request policy."""

from __future__ import annotations

import asyncio
import contextvars
import copy
import functools
import inspect
import os
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from amplifier_agent_engine._engine.configuration import ResolvedConfig
from amplifier_agent_engine._engine.provider_connections import require
from amplifier_agent_engine._engine.provider_inputs import (
    context_text,
    conversation_parts,
    data_url,
    preserve_context,
    response_roles,
    text_parts,
    wire_tool_content,
)
from amplifier_agent_engine._engine.provider_policy import annotate_response, input_budget, rejected, request_failed
from amplifier_agent_engine._records import AgentError

if TYPE_CHECKING:

    class _CompletionHost:
        async def complete(self, request: Any, **kwargs: Any) -> Any: ...

    class _NativeHost(_CompletionHost):
        def _convert_to_chat_response(self, response: Any, **kwargs: Any) -> Any: ...

    class _ResponsesHost(_NativeHost):
        extra_request_params: dict[str, Any]

        def _convert_messages(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any: ...

else:
    _CompletionHost = _NativeHost = _ResponsesHost = object

# The Copilot provider module's own mount waits this long for the model catalog.
_COPILOT_CATALOG_TIMEOUT_SECONDS = 10.0


class _SelectionPolicy(_CompletionHost):
    async def complete(self, request: Any, **kwargs: Any) -> Any:
        try:
            return await super().complete(request, **kwargs)
        except Exception as exc:
            message = str(exc).lower()
            if "model_not_found" in message or (getattr(exc, "status_code", None) == 404 and "model" in message):
                raise rejected(kwargs.get("model") or getattr(request, "model", None)) from exc
            raise


class _NativeResponse(_SelectionPolicy, _NativeHost):
    _agent_provider_id: str

    def _convert_to_chat_response(self, response: Any, **kwargs: Any) -> Any:
        converted = super()._convert_to_chat_response(response, **kwargs)
        return annotate_response(converted, response, self._agent_provider_id, kwargs.get("model", ""))


class _ResponsesPolicy(_NativeResponse, _ResponsesHost):
    def _convert_messages(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
        convert = functools.partial(super()._convert_messages, **kwargs)
        return response_roles(messages, convert)

    @staticmethod
    def _has_nontext_budget_input(params: dict[str, Any]) -> bool:
        from amplifier_module_provider_openai import OpenAIProvider

        # Encrypted reasoning bytes have no token ratio, like media; the provider's
        # local byte budget must neither refuse nor calibrate on them.
        items = params.get("input")
        if isinstance(items, (list, tuple)) and any(
            isinstance(item, dict) and item.get("type") == "reasoning" and item.get("encrypted_content")
            for item in items
        ):
            return True
        return OpenAIProvider._has_nontext_budget_input(params)

    async def complete(self, request: Any, **kwargs: Any) -> Any:
        # Background execution otherwise turns retention on implicitly for some models.
        kwargs["background"] = bool(self.extra_request_params.get("background", False))
        return await super().complete(preserve_context(request, native_roles=True), **kwargs)


_CHAT_EFFORT: contextvars.ContextVar[str | None] = contextvars.ContextVar("chat_completions_effort", default=None)


def _responses_client(api_key: str, base_url: str) -> Any:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)
    _preserve_response_fields(client)
    return client


def _preserve_response_fields(client: Any) -> None:
    original: Any = client.responses.create
    supported = inspect.signature(original).parameters
    original_stream: Any = client.responses.stream
    stream_supported = inspect.signature(original_stream).parameters

    def parameters(kwargs: dict[str, Any], fields: Any) -> dict[str, Any]:
        extra = kwargs.pop("extra_body", None) or {}
        for key in list(kwargs):
            if key not in fields:
                extra[key] = kwargs.pop(key)
        return {**kwargs, **({"extra_body": extra} if extra else {})}

    async def create(**kwargs: Any) -> Any:
        # Preserve newer API fields when another ecosystem package pins an older SDK.
        return await original(**parameters(kwargs, supported))

    def stream(**kwargs: Any) -> Any:
        return original_stream(**parameters(kwargs, stream_supported))

    client.responses.create = create
    client.responses.stream = stream


def _raw_payloads() -> bool:
    """Developer diagnostic: full LLM request and response payloads on llm:request and llm:response events."""
    return os.environ.get("AMPLIFIER_AGENT_ENGINE_RAW_LLM_PAYLOADS") == "1"


# Retry settings every module reads (min_retry_delay, max_retry_delay); empty keeps each module's defaults.
RETRY_BACKOFF: dict[str, float] = {}


async def create_provider(config: ResolvedConfig, coordinator: Any) -> Any:
    name, connection = config.provider, config.connection
    params: dict[str, Any] = {
        "default_model": config.model,
        "extra_request_params": copy.deepcopy(config.extra_request_params),
        **RETRY_BACKOFF,
    }
    if coordinator is None:
        # Discovery lists without a coordinator and within a deadline, so an unreachable
        # endpoint fails at once instead of spending the deadline in backoff.
        params["max_retries"] = 0
    key, url = config.api_key, config.base_url
    if name in {"anthropic", "openai", "gemini"}:
        credential = {
            "anthropic": "ANTHROPIC_API_KEY",
            "openai": "OPENAI_API_KEY",
            "gemini": "GOOGLE_API_KEY or GEMINI_API_KEY",
        }[name]
        require(key, name, f"Set {credential} before constructing the agent.")
    if name == "anthropic":
        from amplifier_module_provider_anthropic import AnthropicProvider

        class AnthropicAdapter(_NativeResponse, AnthropicProvider):
            _agent_provider_id = "anthropic"

            def _convert_messages(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                converted = super()._convert_messages(messages, **kwargs)
                for message in converted:
                    content = message.get("content")
                    for block in content if isinstance(content, list) else []:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            block["content"] = wire_tool_content(block.get("content"))
                return converted

            async def complete(self, request: Any, **kwargs: Any) -> Any:
                return await super().complete(preserve_context(request, native_roles=False), **kwargs)

            def _convert_to_chat_response(self, response: Any, **kwargs: Any) -> Any:
                if getattr(response, "stop_reason", None) is None:
                    raise RuntimeError("Anthropic response ended without a terminal stop reason.")
                return super()._convert_to_chat_response(response, **kwargs)

            def _budget_input_limit(self, model_id: str, caps: Any) -> int | None:
                # The pre-send fit admits the 1M window for a model the engine budgets past 200K.
                # The flag otherwise only shapes the window get_info reports, so it is set for
                # this synchronous computation alone.
                configured = self._enable_1m_context
                self._enable_1m_context = configured or input_budget(name, model_id) is not None
                try:
                    return super()._budget_input_limit(model_id, caps)
                finally:
                    self._enable_1m_context = configured

        return AnthropicAdapter(
            api_key=key,
            coordinator=coordinator,
            config={
                **params,
                "base_url": url,
                "fallback_on_overload": False,
                "refusal_fallback_enabled": False,
                "persist_fallback_state": False,
                "rate_limit_state_path": "",
                "raw": _raw_payloads(),
            },
        )
    if name == "openai":
        from amplifier_module_provider_openai import OpenAIProvider

        class OpenAIAdapter(_ResponsesPolicy, OpenAIProvider):
            _agent_provider_id = "openai"

            def _uses_standard_openai_endpoint(self) -> bool:
                # The provider withholds native input counting from subclasses. This one
                # adds request policy only, so its injected client's route decides.
                return self._has_standard_openai_endpoint()

            def _budget_input_limit(self, params: dict[str, Any]) -> int:
                # The pre-send fit admits the full window for a model the engine budgets past the
                # standard-price tier. The request's model decides, since a session or turn may name
                # a model other than the provider's default. The flag otherwise only shapes what
                # discovery reports, so it is set for this synchronous computation alone.
                configured = self.enable_long_context
                self.enable_long_context = configured or input_budget(name, str(params.get("model") or "")) is not None
                try:
                    return super()._budget_input_limit(params)
                finally:
                    self.enable_long_context = configured

        return OpenAIAdapter(
            api_key=key,
            coordinator=coordinator,
            config={**params, "reasoning_replay_scope": "all", "raw": _raw_payloads()},
            client=_responses_client(key or "", url or ""),
        )
    if name == "gemini":
        from amplifier_module_provider_gemini import GeminiProvider
        from google import genai
        from google.genai.types import HttpOptions, HttpRetryOptions

        from amplifier_agent_engine._engine.gemini_stream import preserve_function_signatures

        class GeminiAdapter(_NativeResponse, GeminiProvider):
            _agent_provider_id = "gemini"
            _agent_native_model: str | None = None
            _agent_model_list_error: Exception | None = None

            async def complete(self, request: Any, **kwargs: Any) -> Any:
                failure = self._agent_model_list_error
                if failure is not None:
                    # The module would raise its stored listing failure, which a 404 makes read as an unknown model.
                    model = kwargs.get("model") or self.default_model
                    raise request_failed(
                        self._agent_provider_id,
                        model,
                        failure,
                        "The provider's model list request failed.",
                        "Check provider credentials and availability, and that the endpoint serves the model list, "
                        "before starting another turn.",
                        provider_message=str(failure),
                    )
                self._agent_native_model = None
                return await super().complete(preserve_context(request, native_roles=False), **kwargs)

            async def load_model_list(self) -> None:
                """Load the model list the module reads each model's window from.

                The module loads it on its first ``complete``, after the context has already sized the
                request against no window. The module keeps a failed attempt until a refresh, so a call
                after a failure refreshes. While the latest attempt has failed, ``complete`` fails with it.
                """
                retry = self._agent_model_list_error is not None
                self._agent_model_list_error = None
                try:
                    await self._model_catalog(refresh=retry)
                except Exception as error:
                    self._agent_model_list_error = error

            def _convert_to_chat_response(self, response: Any, **kwargs: Any) -> Any:
                actual = getattr(response, "model_version", None) or self._agent_native_model
                if actual:
                    kwargs["model"] = actual
                return super()._convert_to_chat_response(response, **kwargs)

            def _convert_messages(self, messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                # The signature copy below must not reach the caller's messages.
                replay = copy.deepcopy(messages)
                for message in replay:
                    content = message.get("content")
                    if not isinstance(content, list):
                        continue
                    signatures = {
                        block.get("id"): block["signature"]
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "tool_call" and block.get("signature")
                    }
                    for call in message.get("tool_calls") or []:
                        if call.get("id") in signatures:
                            call["signature"] = signatures[call["id"]]
                return super()._convert_messages(replay, **kwargs)

        provider = GeminiAdapter(api_key=key, coordinator=coordinator, config=params)
        provider._client = genai.Client(
            api_key=key,
            vertexai=False,
            http_options=HttpOptions(base_url=url, retry_options=HttpRetryOptions(attempts=1)),
        )
        preserve_function_signatures(provider._client, lambda model: setattr(provider, "_agent_native_model", model))
        # The provider counts input natively only through a client it trusts to share the
        # fixed Developer API route its counter posts to.
        route = urlparse(url or "")
        provider._count_route_client = provider._client
        provider._client_uses_canonical_developer_route = (
            route.scheme == "https"
            and route.hostname == "generativelanguage.googleapis.com"
            and route.port in (None, 443)
            and route.path.rstrip("/") == ""
        )
        return provider
    if name == "azure-openai":
        from amplifier_module_provider_azure_openai import _create_azure_provider
        from amplifier_module_provider_openai import OpenAIProvider

        require(url, name, "Set AZURE_OPENAI_ENDPOINT before constructing the agent.")
        credential = None
        token_provider: Any = None
        if not key:
            from azure.identity.aio import ClientSecretCredential, ManagedIdentityCredential

            if all(connection.get(k) for k in ("tenant_id", "client_id", "client_secret")):
                credential = ClientSecretCredential(
                    connection["tenant_id"], connection["client_id"], connection["client_secret"]
                )
            else:
                credential = ManagedIdentityCredential(client_id=connection.get("client_id"))

            async def acquire_token() -> str:
                token = await credential.get_token("https://cognitiveservices.azure.com/.default")
                return token.token

            token_provider = acquire_token

        class AzureAdapter(_ResponsesPolicy, OpenAIProvider):
            _agent_provider_id = "azure-openai"

        provider = _create_azure_provider(
            AzureAdapter,
            api_key=key,
            base_url=(url or "").rstrip("/") + "/openai/v1/",
            token_provider=token_provider,
            config={**params, "reasoning_replay_scope": "all"},
            coordinator=coordinator,
        )
        _preserve_response_fields(provider.client)
        if credential is not None:
            original_close = provider.close

            async def close() -> None:
                try:
                    await original_close()
                finally:
                    await credential.close()

            provider.close = close
        return provider
    if name == "ollama":
        from amplifier_module_provider_ollama import OllamaProvider

        class OllamaAdapter(_SelectionPolicy, OllamaProvider):
            async def complete(self, request: Any, **kwargs: Any) -> Any:
                adapted = preserve_context(request, native_roles=False)
                for message in adapted.messages:
                    parts = text_parts(message.content)
                    if parts is not None and len(parts) > 1:
                        message.content = context_text(message.role, parts)
                return await super().complete(adapted, **kwargs)

            def _build_streaming_response(
                self,
                content: str,
                thinking: str,
                accumulated_tool_calls: list[dict[str, Any]],
                final_chunk: dict[str, Any] | None,
                include_thinking: bool,
            ) -> Any:
                response = super()._build_streaming_response(
                    content, thinking, accumulated_tool_calls, final_chunk, include_thinking
                )
                native = final_chunk or {}
                usage = (
                    response.usage.model_copy(
                        update={
                            "input_tokens": native.get("prompt_eval_count"),
                            "output_tokens": native.get("eval_count"),
                        }
                    )
                    if response.usage
                    else None
                )
                return response.model_copy(update={"usage": usage, "agent_actual_model": native.get("model")})

        return OllamaAdapter(host=url, api_key=key, config={**params, "auto_pull": False}, coordinator=coordinator)
    if name == "vllm":
        from amplifier_module_provider_vllm import VLLMProvider

        class VLLMAdapter(_ResponsesPolicy, VLLMProvider):
            _agent_provider_id = "vllm"

        return VLLMAdapter(
            base_url=url,
            api_key=key or "not-needed",
            config={**params, "enable_state": False},
            coordinator=coordinator,
            client=_responses_client(key or "not-needed", url or ""),
        )
    if name == "chat-completions":
        from amplifier_module_provider_chat_completions import ChatCompletionsProvider
        from openai import AsyncOpenAI

        require(url, name, "Set CHAT_COMPLETIONS_BASE_URL before constructing the agent.")

        class ChatCompletionsAdapter(_SelectionPolicy, ChatCompletionsProvider):
            # The module never reads ChatRequest.reasoning_effort, so a named value
            # joins the request settings it merges, for that request only.
            _agent_settings: dict[str, Any]

            @property
            def _extra_request_params(self) -> dict[str, Any]:
                effort = _CHAT_EFFORT.get()
                return {**self._agent_settings, **({"reasoning_effort": effort} if effort else {})}

            @_extra_request_params.setter
            def _extra_request_params(self, value: dict[str, Any]) -> None:
                self._agent_settings = value

            async def complete(self, request: Any, **kwargs: Any) -> Any:
                marker = _CHAT_EFFORT.set(getattr(request, "reasoning_effort", None))
                try:
                    return await super().complete(request, **kwargs)
                finally:
                    _CHAT_EFFORT.reset(marker)

            def _convert_messages_to_wire(self, messages: list[Any]) -> list[dict[str, Any]]:
                result = []
                for message in messages:
                    parts = conversation_parts(message.content)
                    if parts is not None and not getattr(message, "tool_calls", None) and message.role != "tool":
                        content = [
                            {"type": "image_url", "image_url": {"url": data_url(part)}}
                            if part["type"] == "image"
                            else part
                            for part in parts
                        ]
                        result.append({"role": message.role, "content": content})
                    else:
                        result.extend(super()._convert_messages_to_wire([message]))
                return result

        params["extra_request_params"] = {"store": False, **params["extra_request_params"]}
        provider = ChatCompletionsAdapter(config=params, coordinator=coordinator)
        provider._base_url = url or ""
        provider._api_key = key or "not-needed"
        provider._client = AsyncOpenAI(base_url=url, api_key=key or "not-needed", max_retries=0)
        return provider
    if name == "openai-chatgpt":
        return _chatgpt(config, coordinator, params)
    if name == "github-copilot":
        return await _copilot(config, coordinator, params)
    raise AssertionError(f"Unregistered provider {name}")


def _chatgpt(config: ResolvedConfig, coordinator: Any, params: dict[str, Any]) -> Any:
    from amplifier_core.llm_errors import AuthenticationError
    from amplifier_module_provider_openai_chatgpt.oauth import is_token_valid, load_tokens, refresh_tokens
    from amplifier_module_provider_openai_chatgpt.provider import ChatGPTProvider

    tokens: Any = copy.deepcopy(config.connection.get("tokens"))
    require(
        tokens,
        config.provider,
        "Complete ChatGPT OAuth login outside the agent before constructing it.",
    )
    account = tokens.get("account_id")
    path = config.connection["token_path"]

    class Provider(_SelectionPolicy, ChatGPTProvider):
        def _build_payload(self, request: Any, *, default_model: str | None = None) -> Any:
            from amplifier_core.message_models import Message

            adapted = preserve_context(request, native_roles=True)
            build = super()._build_payload
            payload = {}

            def convert(messages: list[dict[str, Any]]) -> Any:
                adapted.messages = [Message.model_validate(message) for message in messages]
                payload.update(build(adapted, default_model=default_model))
                return payload["input"]

            payload["input"] = response_roles([message.model_dump() for message in adapted.messages], convert)
            return payload

        async def _ensure_valid_tokens(self, fresh_from_file: bool = False) -> None:
            if fresh_from_file:
                current = load_tokens(path=path)
                if not current or current.get("account_id") != account:
                    raise AuthenticationError("The selected ChatGPT account needs login.", provider="openai-chatgpt")
                self._tokens = copy.deepcopy(current)
            if is_token_valid(self._tokens):
                return
            refresh = (self._tokens or {}).get("refresh_token")
            if not refresh:
                raise AuthenticationError("The selected ChatGPT account needs login.", provider="openai-chatgpt")
            refreshed = await refresh_tokens(refresh, path=path)
            if not refreshed or refreshed.get("account_id") != account:
                raise AuthenticationError("The selected ChatGPT account needs login.", provider="openai-chatgpt")
            self._tokens = refreshed

    params = {key: value for key, value in params.items() if key != "max_retries"}
    return Provider(config={**params, "login_on_mount": False}, coordinator=coordinator, tokens=tokens)


async def _copilot(config: ResolvedConfig, coordinator: Any, params: dict[str, Any]) -> Any:
    try:
        from amplifier_module_provider_github_copilot import GitHubCopilotProvider
        from amplifier_module_provider_github_copilot.sdk_adapter.client import CopilotClientWrapper, scrub_sdk_env
        from copilot import CopilotClient, RuntimeConnection
    except ImportError as exc:
        raise AgentError(
            "engine_unavailable",
            "lifecycle",
            "The github-copilot provider is not installed.",
            "Install amplifier-agent[github-copilot].",
            details={"provider": "github-copilot"},
        ) from exc

    # SDK 2 defaults to an in-process runtime; the provider's isolation needs a spawned child process.
    runtime = RuntimeConnection.for_spawned_stdio(
        env=scrub_sdk_env(config.connection["environment"]),
        base_directory=config.connection["home"],
    )
    # On a cold cache the constructor downloads the Copilot runtime, which must not block the event loop.
    try:
        client = await asyncio.to_thread(
            CopilotClient,
            mode="coding-agent",
            runtime=runtime,
            github={"token": config.api_key} if config.api_key else None,
        )
    except (RuntimeError, OSError) as exc:
        raise AgentError(
            "engine_unavailable",
            "lifecycle",
            f"The Copilot runtime could not be prepared: {exc}",
            "Allow network access to GitHub releases so the runtime can be downloaded, then construct the agent again.",
            details={"provider": "github-copilot"},
        ) from exc
    try:
        await client.start()
        auth = await client.get_auth_status()
        require(
            auth.is_authenticated,
            config.provider,
            "Set a Copilot token or complete SDK login before constructing the agent.",
        )
    except BaseException:
        await client.stop()
        raise

    class Provider(_SelectionPolicy, GitHubCopilotProvider):
        async def close(self) -> None:
            try:
                await super().close()
            finally:
                await client.stop()

    provider = Provider(config=params, coordinator=coordinator, client=CopilotClientWrapper(sdk_client=client))
    # Mounting loads the model catalog the first turn's reasoning effort check reads; the engine does not mount.
    try:
        await provider.warm_model_metadata(_COPILOT_CATALOG_TIMEOUT_SECONDS, at_mount=True)
    except BaseException:
        await provider.close()
        raise
    return provider
