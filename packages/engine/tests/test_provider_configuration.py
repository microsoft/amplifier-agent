import copy
from decimal import Decimal
import json
from types import SimpleNamespace

from amplifier_agent_engine._engine.configuration import resolve, select
from amplifier_agent_engine._engine.provider_policy import annotate_response, response_usage, settings
from amplifier_agent_engine._engine.providers import create_provider
from amplifier_agent_engine._records import AgentError, AgentOptions
import pytest


def test_settings_snapshot_and_layer_precedence(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text(
        '{"provider":"openai","model":"file-model","sessions_directory":' + json.dumps(str(tmp_path / "billing")) + ","
        '"extra_request_params":{"openai":{"store":"false","metadata":{"team":"one"}}}}'
    )
    monkeypatch.setenv("AMPLIFIER_AGENT_CONFIG", str(config))
    monkeypatch.setenv("AMPLIFIER_AGENT_MODEL", "environment-model")
    monkeypatch.setenv("OPENAI_API_KEY", "first-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://first.example/v1")
    options = AgentOptions(model="code-model")
    resolved = resolve(options)
    options.model = "changed-model"
    monkeypatch.setenv("OPENAI_API_KEY", "second-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://second.example/v1")
    config.write_text("{}")
    assert (resolved.provider, resolved.model, resolved.sessions_directory) == (
        "openai",
        "code-model",
        tmp_path / "billing",
    )
    assert resolved.api_key == "first-key"
    assert resolved.base_url == "https://first.example/v1"
    assert resolved.extra_request_params == {"store": False, "metadata": {"team": "one"}}


def test_misspelled_host_environment_names_remedy(monkeypatch):
    monkeypatch.setenv("AMPLIFIER_AGENT_MODLE", "model")
    with pytest.raises(AgentError) as caught:
        resolve(AgentOptions())
    assert caught.value.details == {"field": "AMPLIFIER_AGENT_MODLE"}
    assert "AMPLIFIER_AGENT_MODEL" in caught.value.remedy


@pytest.mark.parametrize(
    "field",
    [
        "input",
        "instructions",
        "conversation",
        "previous_response_id",
        "tools",
        "toolConfig",
        "systemInstruction",
        "cachedContent",
        "extra_body",
    ],
)
def test_request_overrides_cannot_replace_semantics(field):
    with pytest.raises(AgentError) as caught:
        settings("openai", {field: {"id": "remote"}})
    assert field in caught.value.message


def test_gemini_unknown_setting_is_not_silently_ignored():
    with pytest.raises(AgentError, match="unsupported request setting"):
        settings("gemini", {"temperatur": 0.5})


def test_unknown_ceiling_order_is_refused_without_restricting_identical_selection():
    assert select("custom-model", "custom-model", "vllm") == "custom-model"
    with pytest.raises(AgentError) as caught:
        select("other-model", "custom-model", "vllm")
    assert caught.value.code == "selector_rejected"
    assert select("gpt-5-mini", "gpt-5", "openai") == "gpt-5-mini"
    with pytest.raises(AgentError):
        select("gpt-5", "gpt-5-mini", "openai")


def test_usage_preserves_unknown_large_counters_and_decimal():
    response = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=2**60 + 7,
            output_tokens=None,
            cache_read_tokens=0,
            cache_write_tokens=None,
            cost_usd=Decimal("0.00000000000000000017"),
        )
    )
    result = response_usage(response, "openai", "gpt-5")
    assert result is not None
    assert result.tokens_in == 2**60 + 7
    assert result.tokens_out is None
    assert result.cache_read_tokens == 0
    assert result.cache_write_tokens is None
    assert result.cost == {"USD": Decimal("0.00000000000000000017")}
    response.usage.cost_usd = 0.1
    with pytest.raises(AgentError, match="inexact cost"):
        response_usage(response, "openai", "gpt-5")


@pytest.mark.parametrize(
    ("native_read", "native_write"),
    [(0, 4640), (300, 0), (None, None)],
)
def test_anthropic_cache_counters_keep_reported_zero(native_read, native_write):
    from amplifier_module_provider_anthropic import AnthropicProvider
    from anthropic.types import Message, TextBlock, Usage

    native = Message(
        id="message",
        type="message",
        role="assistant",
        model="claude-sonnet-4-5",
        content=[TextBlock(type="text", text="done")],
        stop_reason="end_turn",
        usage=Usage(
            input_tokens=10,
            output_tokens=2,
            cache_read_input_tokens=native_read,
            cache_creation_input_tokens=native_write,
        ),
    )
    converted = AnthropicProvider(api_key="test-key", config={})._convert_to_chat_response(native)
    result = response_usage(
        annotate_response(converted, native, "anthropic", "claude-sonnet-4-5"), "anthropic", "claude-sonnet-4-5"
    )
    assert result is not None
    assert (result.cache_read_tokens, result.cache_write_tokens) == (native_read, native_write)


@pytest.mark.parametrize("fault", ["drop", "duplicate", "reshape"])
def test_native_input_conversion_refuses_loss_or_marker_leak(fault):
    from amplifier_agent_engine._engine.provider_inputs import response_roles

    def convert(messages):
        marker = messages[0]["content"]
        converted = {"role": "user", "content": [{"type": "input_text", "text": marker}]}
        if fault == "drop":
            return []
        if fault == "duplicate":
            return [converted, converted.copy()]
        return [{"role": "user", "content": [{"type": "input_text", "text": "prefix " + marker}]}]

    with pytest.raises(AgentError) as caught:
        response_roles([{"role": "user", "content": [{"type": "text", "text": "supplied"}]}], convert)
    assert caught.value.code == "provider_failed"
    assert caught.value.remedy


@pytest.mark.parametrize("role", ["assistant", "user"])
def test_native_response_output_reaches_provider_with_its_original_role(role):
    from amplifier_agent_engine._engine.provider_inputs import response_roles

    output = [
        {"type": "reasoning", "id": "reasoning-1", "encrypted_content": "opaque", "summary": []},
        {
            "type": "message",
            "id": "message-1",
            "role": "assistant",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": "Answer", "annotations": []}],
        },
    ]
    messages = [{"role": role, "content": "Answer", "metadata": {"openai:output_items": output}}]
    before = copy.deepcopy(messages)
    expected = output if role == "assistant" else [{"role": "user", "content": "Answer"}]

    def convert(received):
        # The provider owns native replay and ordinary conversion of copied
        # metadata on nonassistant messages. Preserve its inputs for either path.
        assert received == before
        return copy.deepcopy(expected)

    assert response_roles(messages, convert) == expected
    assert messages == before


async def _constructed(monkeypatch, provider, model, base_url_env, base_url):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    if base_url is None:
        monkeypatch.delenv(base_url_env, raising=False)
    else:
        monkeypatch.setenv(base_url_env, base_url)
    return await create_provider(resolve(AgentOptions(provider=provider, model=model)), None)


@pytest.mark.parametrize(
    ("base_url", "counted"),
    [(None, True), ("https://api.openai.com/v1/", True), ("https://proxy.example/v1", False)],
)
async def test_openai_native_input_count_follows_client_route(monkeypatch, base_url, counted):
    provider = await _constructed(monkeypatch, "openai", "gpt-6.1-sol", "OPENAI_BASE_URL", base_url)
    assert provider._provider_count_available() is counted


@pytest.mark.parametrize(
    ("base_url", "reason"),
    [(None, None), ("https://proxy.example", "unsupported_route")],
)
async def test_gemini_native_input_count_follows_client_route(monkeypatch, base_url, reason):
    provider = await _constructed(monkeypatch, "gemini", "gemini-2.5-pro", "GOOGLE_GEMINI_BASE_URL", base_url)

    async def listed(self):
        return [
            {
                "id": "gemini-2.5-pro",
                "context_window": 1_048_576,
                "max_output_tokens": 65_536,
                "generation_methods": ["generateContent", "countTokens"],
            }
        ]

    # The provider counts only a model its model list describes; every count loads the list first.
    monkeypatch.setattr(type(provider), "_fetch_discovery_models", listed)
    await provider.list_models()
    assert provider._native_counting_unavailable_reason("gemini-2.5-pro") == reason


@pytest.mark.parametrize(("provider", "model"), [("anthropic", "claude-sonnet-5-5"), ("openai", "gpt-6.1-sol")])
@pytest.mark.parametrize(("value", "raw"), [(None, False), ("1", True), ("0", False), ("true", False), ("", False)])
async def test_raw_llm_payloads_need_explicit_developer_opt_in(monkeypatch, provider, model, value, raw):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    if value is None:
        monkeypatch.delenv("AMPLIFIER_AGENT_ENGINE_RAW_LLM_PAYLOADS", raising=False)
    else:
        monkeypatch.setenv("AMPLIFIER_AGENT_ENGINE_RAW_LLM_PAYLOADS", value)
    base_url_env = "ANTHROPIC_BASE_URL" if provider == "anthropic" else "OPENAI_BASE_URL"
    constructed = await _constructed(monkeypatch, provider, model, base_url_env, None)
    assert constructed.raw is raw
