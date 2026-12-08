from types import SimpleNamespace

from amplifier_agent_engine._engine.images import (
    content_block,
    conversation_inputs,
    copilot_drops_images,
    described_blocks,
    provider_refusal,
    refuses_images,
    rejects_request,
    reported_capabilities,
    request_refusal,
    tool_result_images,
)
from amplifier_agent_engine._engine.provider_inputs import response_roles
from amplifier_agent_engine._records import (
    AgentError,
    ConversationMessage,
    ImagePart,
    TextPart,
    TurnInput,
    TurnRecord,
    TurnResult,
)
from amplifier_core.llm_errors import AuthenticationError, InvalidRequestError, RateLimitError
from amplifier_core.message_models import ChatRequest, Message
from amplifier_module_provider_anthropic import AnthropicProvider
from amplifier_module_provider_gemini import GeminiProvider
from amplifier_module_provider_openai import OpenAIProvider
from openai import AsyncOpenAI
import pytest

PNG = "iVBORw0KGgo="


def test_content_blocks_are_core_blocks():
    assert content_block(TextPart("Look")) == {"type": "text", "text": "Look"}
    assert content_block(ImagePart(media_type="image/png", data=PNG)) == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": PNG},
    }


def test_responses_conversion_keeps_image_order():
    message = {
        "role": "user",
        "content": [
            {"type": "text", "text": "Before"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}},
            {"type": "text", "text": "After"},
        ],
    }

    def convert(messages):
        return [{"role": item["role"], "content": item["content"]} for item in messages]

    assert response_roles([message], convert) == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Before"},
                {"type": "input_image", "image_url": f"data:image/png;base64,{PNG}"},
                {"type": "input_text", "text": "After"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("provider", "model", "vision"),
    [
        (AnthropicProvider, "claude-sonnet-5", True),
        (OpenAIProvider, "gpt-5.2", True),
        (OpenAIProvider, "o3-mini", False),
        (OpenAIProvider, "a-deployment-name", None),
    ],
)
async def test_capability_tables_answer_without_listing(provider, model, vision):
    instance = provider.__new__(provider)
    capabilities = await reported_capabilities(instance, model)
    assert (None if capabilities is None else "vision" in capabilities) is vision


async def test_listing_reports_only_the_listed_model():
    async def listing():
        return [SimpleNamespace(id="listed", capabilities=["tools", "vision"])]

    async def failing():
        raise RuntimeError("offline")

    assert await reported_capabilities(SimpleNamespace(list_models=listing), "listed") == {"tools", "vision"}
    assert await reported_capabilities(SimpleNamespace(list_models=listing), "unlisted") is None
    assert await reported_capabilities(SimpleNamespace(list_models=failing), "listed") is None
    assert await reported_capabilities(SimpleNamespace(), "listed") is None


@pytest.mark.parametrize(
    ("capabilities", "expected"), [([], None), (None, None), (["tools"], {"tools"}), (["vision"], {"vision"})]
)
async def test_empty_listing_metadata_is_unknown_not_a_negative_capability(capabilities, expected):
    async def listing():
        return [SimpleNamespace(id="listed", capabilities=capabilities)]

    assert await reported_capabilities(SimpleNamespace(list_models=listing), "listed") == expected


async def test_capability_lookup_uses_advertised_unfiltered_catalog():
    async def listing(filters=None):
        return [SimpleNamespace(id="hidden", capabilities=["vision"])] if filters == {} else []

    provider = SimpleNamespace(
        get_model_list_info=lambda: {
            "version": 1,
            "source": "provider-api",
            "filters_keyword": "filters",
            "unfiltered": {},
            "override": "replace",
        },
        list_models=listing,
    )
    assert await reported_capabilities(provider, "hidden") == {"vision"}


async def test_unsupported_capability_listing_metadata_is_unknown_without_listing():
    from unittest.mock import AsyncMock

    listing = AsyncMock()
    provider = SimpleNamespace(get_model_list_info=lambda: {"version": 2}, list_models=listing)
    assert await reported_capabilities(provider, "selected") is None
    listing.assert_not_awaited()
    refusal = provider_refusal("vllm", "selected", "Model does not support images")
    assert refusal.code == "image_unsupported"


class StatusError(Exception):
    status_code = 400


def test_only_request_refusals_name_images():
    assert rejects_request(InvalidRequestError("bad request", status_code=400))
    assert rejects_request(StatusError("bad request"))
    assert not rejects_request(AuthenticationError("denied", status_code=401))
    assert not rejects_request(RateLimitError("slow down", status_code=429))
    assert not rejects_request(RuntimeError("other"))


@pytest.mark.parametrize(
    "message",
    [
        "Invalid content type. image_url is only supported by certain models.",
        "Error code: 400 - {'error': {'message': 'Qwen/Qwen3-8B is not a multimodal model'}}",
        "registry.ollama.ai/library/llama3:latest does not support images",
        "image input is not supported - hint: if this is unexpected, you may need to provide the mmproj",
        "Model does not support images. Please use a model that does.",
        "Failed to deserialize the JSON body: unknown variant `image_url`, expected `text`",
        "At most 0 image(s) may be provided in one request.",
        "Images are not supported for this model",
        "This model does not support vision",
        "Vision is not supported by this endpoint",
        "Unsupported content type 'image' for this model",
    ],
)
def test_image_capability_refusals_are_recognized(message):
    assert refuses_images(message)


@pytest.mark.parametrize(
    "message",
    [
        "max_tokens is too large: 900000",
        "messages.0.content.1.image.source.base64: image exceeds 5 MB maximum",
        "Image too large: 9000 pixels exceeds 8000 per side",
        "invalid request body, failed to validate schema: image_url media type image/bmp",
        "Invalid content type for field metadata",
    ],
)
def test_other_refusals_are_not_image_capability_refusals(message):
    assert not refuses_images(message)


def test_described_blocks_replace_only_images_in_order():
    content = [
        {"type": "text", "text": "Before"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}},
        {"type": "text", "text": "After"},
    ]
    assert described_blocks(content) == [
        {"type": "text", "text": "Before"},
        {"type": "text", "text": "[image: image/png, 8 bytes]"},
        {"type": "text", "text": "After"},
    ]
    assert described_blocks("Plain") == "Plain"


def test_turns_refused_for_images_no_longer_hold_them():
    image = TurnInput([ImagePart(media_type="image/png", data=PNG)])
    refused = AgentError("image_unsupported", "input", "Refused.", "Choose another model.")
    failed = AgentError("provider_failed", "provider", "Failed.", "Retry.")
    history = [
        TurnRecord("kept", image, TurnResult("success")),
        TurnRecord("refused", image, TurnResult("failure", error=refused)),
        TurnRecord("failed", image, TurnResult("failure", error=failed)),
    ]
    assert conversation_inputs(history) == [image, image]
    assert not copilot_drops_images(TurnInput([TextPart("Again")]), history[1:2])


IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}


@pytest.mark.parametrize(
    ("provider", "model", "supported"),
    [
        ("anthropic", "claude-sonnet-5", True),
        ("openai", "gpt-5", True),
        ("azure-openai", "gpt-5", False),
        ("openai", "gpt-6.2-astra", True),
        ("openai", "gpt-6.2-sol", True),
        ("openai", "unregistered-model", False),
        ("openai", "o3-mini", False),
        ("chat-completions", "local", False),
        ("ollama", "llava", False),
        ("vllm", "served", False),
        ("openai-chatgpt", "gpt-5", False),
        ("github-copilot", "claude-sonnet-4", False),
    ],
)
def test_tool_result_image_support_follows_each_provider_conversion(provider, model, supported):
    native = SimpleNamespace(name=provider, _has_standard_openai_endpoint=lambda: True)
    assert tool_result_images(provider, model, native) is supported
    request = SimpleNamespace(
        messages=[
            {"role": "user", "content": "Look"},
            {"role": "tool", "tool_call_id": "call", "content": [{"type": "text", "text": "Caption"}, IMAGE]},
        ]
    )
    refusal = request_refusal(provider, model, request, native)
    assert (refusal is None) is supported
    if refusal is not None:
        assert refusal.code == "image_unsupported"
        assert refusal.remedy


@pytest.mark.parametrize("provider", ["openai", "azure-openai"])
@pytest.mark.parametrize("role", ["user", "assistant", "system", "tool"])
@pytest.mark.parametrize("qualified", [False, True])
def test_responses_images_follow_the_actual_provider_route_and_message_position(provider, role, qualified):
    native = SimpleNamespace(name=provider, _has_standard_openai_endpoint=lambda: qualified)
    request = SimpleNamespace(messages=[{"role": role, "content": [IMAGE]}])
    error = request_refusal(provider, "gpt-6.2-sol", request, native)
    supported = provider == "openai" and qualified and role in {"user", "tool"}
    assert (error is None) is supported
    if error is not None:
        assert error.code == "image_unsupported"
        assert error.remedy
    assert request.messages[0]["content"] == [IMAGE]


@pytest.mark.parametrize(
    ("name", "model", "endpoint"),
    [
        ("openai", "gpt-6.2-sol", "https://api.openai.com/v1"),
        ("openai", "gpt-6.2-astra", "https://api.openai.com/v1"),
        ("openai", "gpt-5", "https://api.openai.com/v1"),
        ("openai", "gpt-5.1", "https://api.openai.com/v1"),
        ("openai", "gpt-5.5-2026-04-23", "https://api.openai.com/v1"),
        ("openai", "o3-mini", "https://api.openai.com/v1"),
        ("openai", "gpt-6.2-sol", "https://proxy.example/v1"),
        ("azure-openai", "gpt-6.2-sol", "https://api.openai.com/v1"),
    ],
)
async def test_image_support_agrees_with_the_real_native_conversion(name, model, endpoint):
    async with AsyncOpenAI(api_key="fixture-api-key", base_url=endpoint) as client:
        native = OpenAIProvider(api_key="fixture-api-key", client=client, config={"default_model": model})
        native.name = name
        messages = [
            {
                "role": "assistant",
                "tool_calls": [{"id": "call", "type": "function", "function": {"name": "record", "arguments": "{}"}}],
                "content": [],
            },
            {"role": "tool", "tool_call_id": "call", "content": [{"type": "text", "text": "Caption"}, IMAGE]},
        ]
        converted = native._convert_messages(messages, model=model)
        output = next(item["output"] for item in converted if item.get("type") == "function_call_output")
        carries_image = isinstance(output, list) and any(block.get("type") == "input_image" for block in output)
        assert tool_result_images(name, model, native) is carries_image


def test_copilot_refuses_images_outside_the_newest_user_message():
    newest = SimpleNamespace(messages=[{"role": "user", "content": "Before"}, {"role": "user", "content": [IMAGE]}])
    earlier = SimpleNamespace(
        messages=[
            {"role": "user", "content": [IMAGE]},
            {"role": "assistant", "content": "Seen"},
            {"role": "user", "content": "Again"},
        ]
    )
    assert request_refusal("github-copilot", "claude-sonnet-4", newest) is None
    refusal = request_refusal("github-copilot", "claude-sonnet-4", earlier)
    assert refusal is not None
    assert refusal.code == "image_unsupported"
    assert "newest user message" in refusal.message


def test_copilot_images_known_before_the_stream():
    image = ImagePart(media_type="image/png", data=PNG)
    current = TurnInput([TextPart("Look"), image])
    assert not copilot_drops_images(current, [])
    assert not copilot_drops_images(TurnInput([], history=[ConversationMessage("user", [image])]), [])
    assert copilot_drops_images(TurnInput([TextPart("Look")], history=[ConversationMessage("user", [image])]), [])
    assert copilot_drops_images(
        TurnInput([], history=[ConversationMessage("user", [image]), ConversationMessage("user", [TextPart("And")])]),
        [],
    )
    earlier = TurnRecord("turn", current, TurnResult("success"))
    assert copilot_drops_images(TurnInput([TextPart("Again")]), [earlier])


@pytest.fixture
def gemini(monkeypatch):
    """A Gemini provider on the standard Developer API route, or on another route when told to."""
    for name in ("GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE"):
        monkeypatch.delenv(name, raising=False)

    def make(standard_route=True):
        if not standard_route:
            monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://proxy.example")
        return GeminiProvider(api_key="[REDACTED:SECRET]", config={})

    return make


def gemini_request(*messages):
    return ChatRequest(messages=[Message(**message) for message in messages])


def image(media_type="image/png"):
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": PNG}}


def called(content):
    return [
        {"role": "user", "content": "Look"},
        {"role": "assistant", "content": [{"type": "tool_call", "id": "call", "name": "look", "input": {}}]},
        {"role": "tool", "tool_call_id": "call", "name": "look", "content": content},
    ]


@pytest.mark.parametrize(
    ("model", "standard_route", "user", "tool"),
    [
        ("gemini-3.8-flash", True, True, True),
        ("gemini-4-hydrogen", True, True, True),
        ("gemini-4-neon", True, True, True),
        ("gemini-4-carbon", True, True, True),
        ("gemini-4-argon", True, True, False),
        ("gemini-2.5-flash", True, True, False),
        ("gemini-unlisted", True, False, False),
        ("gemini-3.8-flash", False, False, False),
    ],
)
async def test_gemini_image_support_follows_the_provider_conversion(gemini, model, standard_route, user, tool):
    native = gemini(standard_route)
    capabilities = await reported_capabilities(native, model)
    assert capabilities is not None
    assert ("vision" in capabilities) is user
    assert tool_result_images("gemini", model, native) is tool
    user_request = gemini_request({"role": "user", "content": [{"type": "text", "text": "Look"}, image()]})
    assert (request_refusal("gemini", model, user_request, native) is None) is user
    refusal = request_refusal(
        "gemini", model, gemini_request(*called([{"type": "text", "text": "Here"}, image()])), native
    )
    assert (refusal is None) is tool
    if refusal is not None:
        assert refusal.code == "image_unsupported"
        assert refusal.remedy


@pytest.mark.parametrize(
    "model", ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-4-argon"]
)
def test_gemini_tool_result_decision_agrees_with_the_real_conversion(gemini, model):
    native = gemini()
    _, contents = native._convert_messages(called([{"type": "text", "text": "Here"}, image()]), model=model)
    response = next(
        part["function_response"] for item in contents for part in item["parts"] if "function_response" in part
    )
    carries_image = any("inline_data" in part for part in response.get("parts", []))
    assert tool_result_images("gemini", model, native) is carries_image


def test_gemini_carries_images_in_supplied_history_and_earlier_turns(gemini):
    request = gemini_request(
        {"role": "user", "content": [{"type": "text", "text": "First"}, image()]},
        {"role": "assistant", "content": "Seen"},
        *called([image("image/jpeg")]),
        {"role": "assistant", "content": "Seen again"},
        {"role": "user", "content": [image("image/webp"), {"type": "text", "text": "And this?"}]},
    )
    assert request_refusal("gemini", "gemini-3.8-flash", request, gemini()) is None


@pytest.mark.parametrize("position", ["user", "tool"])
def test_gemini_refuses_a_gif_it_would_replace_with_text(gemini, position):
    request = (
        gemini_request({"role": "user", "content": [image("image/gif")]})
        if position == "user"
        else gemini_request(*called([image("image/gif")]))
    )
    refusal = request_refusal("gemini", "gemini-3.8-flash", request, gemini())
    assert refusal is not None
    assert refusal.code == "image_unsupported"
    assert "image/gif" in refusal.message
    assert refusal.remedy


@pytest.mark.parametrize("role", ["system", "assistant"])
def test_gemini_refuses_images_outside_user_and_tool_messages(gemini, role):
    request = gemini_request({"role": "user", "content": "Look"}, {"role": role, "content": [image()]})
    refusal = request_refusal("gemini", "gemini-3.8-flash", request, gemini())
    assert refusal is not None
    assert refusal.code == "image_unsupported"


def test_gemini_without_the_provider_report_refuses_images():
    request = gemini_request({"role": "user", "content": [image()]})
    refusal = request_refusal("gemini", "gemini-3.8-flash", request, SimpleNamespace(name="gemini"))
    assert refusal is not None
    assert refusal.code == "image_unsupported"
    assert (
        request_refusal("gemini", "gemini-3.8-flash", gemini_request({"role": "user", "content": "Hi"}), None) is None
    )
