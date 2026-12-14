"""Controlled provider protocols with observable input and streaming barriers."""

from __future__ import annotations

import json
import socket

import aiohttp
import httpx
from openai import DefaultAsyncHttpxClient
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
import yarl

MODELS = {"anthropic": "claude-sonnet-5", "openai": "gpt-5", "gemini": "gemini-2.5-flash"}
KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GOOGLE_API_KEY"}
# The models the Gemini fixture lists, as the Developer API reports them. The Gemini provider module reads its
# model limits from this list before it generates or counts.
GEMINI_LISTED = (
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-3.5-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    "gemini-4-neon",
)
URL_ENV = {
    "anthropic": "ANTHROPIC_BASE_URL",
    "openai": "OPENAI_BASE_URL",
    "gemini": "GOOGLE_GEMINI_BASE_URL",
}


def _forbid_outbound(monkeypatch):
    """Fail any socket that leaves the machine, returning the addresses refused."""
    connect, resolve = socket.socket.connect, socket.getaddrinfo
    blocked = []

    def local_resolve(host, *args, **kwargs):
        assert host in {"127.0.0.1", "::1", "localhost", b"127.0.0.1", b"::1", b"localhost"}
        return resolve(host, *args, **kwargs)

    def local_connect(sock, address):
        if address[0] not in {"127.0.0.1", "::1"}:
            blocked.append(address)
            raise AssertionError("Protocol tests forbid outbound sockets.")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket, "getaddrinfo", local_resolve)
    with socket.socket() as probe, pytest.raises(AssertionError, match="forbid outbound"):
        probe.connect(("192.0.2.1", 443))
    assert len(blocked) == 1
    blocked.clear()
    return blocked


def qualified_openai_route(monkeypatch, url):
    """Keep the SDK's canonical endpoint while dispatching only to the local fixture."""
    blocked = _forbid_outbound(monkeypatch)
    send = DefaultAsyncHttpxClient.send

    async def local_send(client, request, **kwargs):
        assert request.url.host == "api.openai.com"
        assert request.url.path in {"/v1/responses", "/v1/responses/input_tokens"}
        request.url = type(request.url)(url + request.url.path)
        return await send(client, request, **kwargs)

    monkeypatch.setattr(DefaultAsyncHttpxClient, "send", local_send)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    return blocked


def qualified_gemini_route(monkeypatch, fixture_url):
    """Keep the Gemini Developer API endpoint while dispatching only to the local fixture.

    Generation goes through the SDK's aiohttp session and native input counting through httpx.
    """
    blocked = _forbid_outbound(monkeypatch)
    session_request, send = aiohttp.ClientSession.request, httpx.AsyncClient.send

    def local(target):
        parsed = yarl.URL(str(target))
        assert parsed.host == "generativelanguage.googleapis.com"
        return fixture_url + parsed.raw_path_qs

    def local_request(session, method, url, **kwargs):
        return session_request(session, method, local(url), **kwargs)

    async def local_send(client, request, **kwargs):
        request.url = httpx.URL(local(request.url))
        return await send(client, request, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "request", local_request)
    monkeypatch.setattr(httpx.AsyncClient, "send", local_send)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", "https://generativelanguage.googleapis.com")
    for name in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE"):
        monkeypatch.delenv(name, raising=False)
    return blocked


def _has_result(body):
    encoded = json.dumps(body)
    return any(word in encoded for word in ('"tool_result"', '"function_call_output"', '"functionResponse"'))


def provider_service(
    provider,
    requests,
    release=None,
    failure=None,
    tool=None,
    reasoning=False,
    usage=True,
    late_signature=False,
    partial_failure=False,
    reported_model=None,
    request_validator=None,
    frame_transform=None,
    drop=None,
    failing=None,
    listings=None,
    list_failure=None,
    list_failing=None,
):
    """``drop`` closes the connection mid-response: ``"before_output"``, ``"after_reasoning"``,
    or ``"after_output"``. ``failing`` limits ``failure``, ``partial_failure`` and ``drop`` to
    that many first requests. Gemini's model list requests are appended to ``listings``;
    ``list_failure`` is the status the list answers, for its ``list_failing`` first requests
    when that is set."""

    async def complete(request):
        body = await request.json()
        if request.url.path.endswith(":countTokens"):
            return JSONResponse({"totalTokens": 100})
        requests.append(body)
        fails = failing is None or len(requests) <= failing
        if request_validator is not None and (problem := request_validator(body)):
            return JSONResponse({"error": {"message": problem, "type": "invalid_request_error"}}, status_code=400)
        if provider == "anthropic":
            assert request.headers.get("x-api-key") == "fixture-api-key"
        elif provider == "openai":
            assert request.headers.get("authorization") == "Bearer fixture-api-key"
        else:
            assert request.headers.get("x-goog-api-key") == "fixture-api-key"
            for message in body.get("contents", []):
                for part in message.get("parts", []):
                    if "functionCall" in part and not part.get("thoughtSignature"):
                        return JSONResponse(
                            {
                                "error": {
                                    "code": 400,
                                    "status": "INVALID_ARGUMENT",
                                    "message": "Function call is missing a thought_signature.",
                                }
                            },
                            status_code=400,
                        )
        if failure and fails:
            return JSONResponse(
                {
                    "error": {
                        "type": "api_error",
                        "message": "The fixture rejected this request.",
                        "code": failure,
                        "status": "UNAVAILABLE",
                    }
                },
                status_code=failure,
            )
        selected = body.get("model", request.path_params.get("model", MODELS[provider]))
        selected = selected.removesuffix(":streamGenerateContent").removesuffix(":generateContent")
        selected_tool = tool if tool and not _has_result(body) else None
        frames = {"anthropic": _anthropic, "openai": _openai, "gemini": _gemini}[provider](
            reported_model or selected,
            selected_tool,
            reasoning,
            usage,
            {"value": "fixture"},
            late_signature=late_signature,
        )

        async def events():
            if drop == "before_output" and fails:
                raise ConnectionResetError("The fixture dropped the connection.")
            for frame in frames:
                if frame_transform is not None:
                    frame = frame_transform(frame, len(requests))
                prefix = f"event: {frame['type']}\n" if "type" in frame else ""
                yield prefix + "data: " + json.dumps(frame) + "\n\n"
                if drop == "after_reasoning" and fails and "Considering." in json.dumps(frame):
                    raise ConnectionResetError("The fixture dropped the connection.")
                if "Wire " in json.dumps(frame) and fails:
                    if drop == "after_output":
                        raise ConnectionResetError("The fixture dropped the connection.")
                    if partial_failure:
                        return
                if release is not None and "Wire " in json.dumps(frame) and "reply" not in json.dumps(frame):
                    await release.wait()

        return StreamingResponse(events(), media_type="text/event-stream")

    paths = {
        "anthropic": ["/v1/messages"],
        "openai": ["/responses", "/v1/responses"],
        "gemini": ["/v1beta/models/{model:path}", "/v1/models/{model:path}"],
    }[provider]
    routes = [Route(path, complete, methods=["POST"]) for path in paths]
    if provider == "gemini":
        seen = [] if listings is None else listings

        async def listing(request):
            seen.append(request.url.path)
            if list_failure is not None and (list_failing is None or len(seen) <= list_failing):
                error = {"code": list_failure, "message": "The fixture rejected this request.", "status": "UNAVAILABLE"}
                return JSONResponse({"error": error}, status_code=list_failure)
            return JSONResponse({"models": [_gemini_model(model) for model in GEMINI_LISTED]})

        routes = [Route(path, listing, methods=["GET"]) for path in ("/v1beta/models", "/v1/models")] + routes
    if provider == "openai":

        async def count(request):
            return JSONResponse({"input_tokens": 100})

        routes.append(Route("/v1/responses/input_tokens", count, methods=["POST"]))
    return Starlette(routes=routes)


def _gemini_model(model):
    return {
        "name": f"models/{model}",
        "displayName": model,
        "inputTokenLimit": 1_048_576,
        "outputTokenLimit": 65_536,
        "supportedGenerationMethods": ["generateContent", "countTokens", "createCachedContent", "batchGenerateContent"],
        "thinking": True,
    }


def _anthropic(model, tool, reasoning, usage, arguments=None, late_signature=False):
    measured = {
        "input_tokens": 17,
        "output_tokens": 0,
        "cache_read_input_tokens": 3,
        "cache_creation_input_tokens": 5,
    }
    start = {
        "id": "msg_fixture",
        "type": "message",
        "role": "assistant",
        "content": [],
        "model": model,
        "stop_reason": None,
        "stop_sequence": None,
        "usage": measured if usage else {"input_tokens": 0, "output_tokens": 0},
    }
    yield {"type": "message_start", "message": start}
    index = 0
    if reasoning:
        yield {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        }
        yield {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "thinking_delta", "thinking": "Considering."},
        }
        yield {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "signature_delta", "signature": "fixture-signature"},
        }
        yield {"type": "content_block_stop", "index": index}
        index += 1
    if tool:
        yield {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "tool_use", "id": "call_fixture", "name": tool, "input": {}},
        }
        yield {
            "type": "content_block_delta",
            "index": index,
            "delta": {
                "type": "input_json_delta",
                "partial_json": json.dumps(arguments, allow_nan=False),
            },
        }
    else:
        yield {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "text", "text": ""},
        }
        for text in ("Wire ", "reply"):
            yield {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "text_delta", "text": text},
            }
    yield {"type": "content_block_stop", "index": index}
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 2},
    }
    yield {"type": "message_stop"}


def _openai(model, tool, reasoning, usage, arguments=None, late_signature=False):
    response = {
        "id": "resp_fixture",
        "object": "response",
        "created_at": 1,
        "model": model,
        "status": "in_progress",
        "output": [],
        "error": None,
        "incomplete_details": None,
        "parallel_tool_calls": True,
        "temperature": 1,
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1,
        "store": False,
    }
    seq = 0

    def event(kind, **values):
        nonlocal seq
        seq += 1
        return {"type": kind, "sequence_number": seq, **values}

    yield event("response.created", response=response.copy())
    output = []
    if reasoning:
        item = {
            "id": "rs_fixture",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Considering."}],
            "encrypted_content": "opaque-fixture-reasoning",
        }
        output.append(item)
        yield event("response.output_item.added", output_index=0, item={**item, "summary": []})
        yield event(
            "response.reasoning_summary_part.added",
            item_id=item["id"],
            output_index=0,
            summary_index=0,
            part={"type": "summary_text", "text": ""},
        )
        yield event(
            "response.reasoning_summary_text.delta",
            item_id=item["id"],
            output_index=0,
            summary_index=0,
            delta="Considering.",
        )
        yield event(
            "response.reasoning_summary_text.done",
            item_id=item["id"],
            output_index=0,
            summary_index=0,
            text="Considering.",
        )
        yield event("response.output_item.done", output_index=0, item=item)
    index = len(output)
    if tool:
        item = {
            "id": "fc_fixture",
            "type": "function_call",
            "call_id": "call_fixture",
            "name": tool,
            "arguments": json.dumps(arguments, allow_nan=False),
            "status": "completed",
        }
        yield event(
            "response.output_item.added",
            output_index=index,
            item={**item, "arguments": "", "status": "in_progress"},
        )
        yield event(
            "response.function_call_arguments.delta",
            item_id=item["id"],
            output_index=index,
            delta=item["arguments"],
        )
        yield event(
            "response.function_call_arguments.done",
            item_id=item["id"],
            output_index=index,
            arguments=item["arguments"],
        )
    else:
        item = {
            "id": "msg_fixture",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Wire reply", "annotations": []}],
        }
        yield event(
            "response.output_item.added",
            output_index=index,
            item={**item, "content": [], "status": "in_progress"},
        )
        yield event(
            "response.content_part.added",
            item_id=item["id"],
            output_index=index,
            content_index=0,
            part={"type": "output_text", "text": "", "annotations": []},
        )
        for text in ("Wire ", "reply"):
            yield event(
                "response.output_text.delta",
                item_id=item["id"],
                output_index=index,
                content_index=0,
                delta=text,
            )
        yield event(
            "response.output_text.done",
            item_id=item["id"],
            output_index=index,
            content_index=0,
            text="Wire reply",
        )
        yield event(
            "response.content_part.done",
            item_id=item["id"],
            output_index=index,
            content_index=0,
            part=item["content"][0],
        )
    yield event("response.output_item.done", output_index=index, item=item)
    output.append(item)
    final = {
        **response,
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": 25,
            "output_tokens": 2,
            "total_tokens": 27,
            "input_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 5},
            "output_tokens_details": {"reasoning_tokens": 0},
        }
        if usage
        else None,
    }
    yield event("response.completed", response=final)


def _gemini(model, tool, reasoning, usage, arguments=None, late_signature=False):
    if reasoning:
        yield {
            "candidates": [
                {
                    "content": {
                        "role": "model",
                        "parts": [
                            {
                                "text": "Considering.",
                                "thought": True,
                                "thoughtSignature": "c2lnbmF0dXJl",
                            }
                        ],
                    }
                }
            ],
            "modelVersion": model,
        }
    if tool:
        parts = [
            {
                "functionCall": {"name": tool, "args": arguments},
                "thoughtSignature": "c2lnbmF0dXJl",
            }
        ]
        if late_signature:
            parts[0].pop("thoughtSignature", None)
        yield {
            "candidates": [{"content": {"role": "model", "parts": parts}}],
            "modelVersion": model,
        }
        if late_signature:
            yield {
                "candidates": [{"content": {"role": "model", "parts": [{"thoughtSignature": "c2lnbmF0dXJl"}]}}],
                "modelVersion": model,
            }
    else:
        for text in ("Wire ", "reply"):
            yield {
                "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}],
                "modelVersion": model,
            }
    final = {
        "candidates": [{"content": {"role": "model", "parts": []}, "finishReason": "STOP"}],
        "modelVersion": model,
    }
    if usage:
        final["usageMetadata"] = {
            "promptTokenCount": 20,
            "candidatesTokenCount": 2,
            "totalTokenCount": 22,
            "cachedContentTokenCount": 3,
            "thoughtsTokenCount": 0,
        }
    yield final
