"""Negotiated v2 sessions. A submission owns insertion; a separate task owns foreground work."""

import asyncio
import contextlib
from dataclasses import dataclass, field
from importlib.metadata import version
import logging
from pathlib import Path
from typing import Any, Protocol, cast
from uuid import uuid4

from acp import RequestError
from acp.connection import Connection
from acp.experimental.v2 import schema
from acp.schema import PermissionOption, RequestPermissionResponse, ToolCallUpdate
from amplifier_agent import AgentError, TextPart, Turn, TurnInput

from amplifier_agent_acp._agent import AcpAgent, _directory, _Held
from amplifier_agent_acp._errors import not_held, request_error
from amplifier_agent_acp._updates import Update

Wire = dict[str, Any]
logger = logging.getLogger(__name__)


class Steering(Protocol):
    async def steer(self, text: str) -> None: ...


@dataclass
class Live:
    held: _Held
    admission: asyncio.Lock = field(default_factory=asyncio.Lock)
    output: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: set[asyncio.Task[str]] = field(default_factory=set)
    keyed: dict[str, asyncio.Task[str]] = field(default_factory=dict)
    inserted: dict[str, str] = field(default_factory=dict)
    history: list[Wire] = field(default_factory=list)
    state: Wire = field(default_factory=lambda: {"sessionUpdate": "state_update", "state": "idle"})
    foreground: asyncio.Task[None] | None = None
    stopping: bool = False
    closing: bool = False


class V2Agent(AcpAgent):
    def __init__(self, connection: Connection) -> None:
        super().__init__()
        self.connection = connection
        self.live: dict[str, Live] = {}

    def initialize_v2(self, params: Wire, requested: int) -> Wire:
        if requested == 2:
            schema.InitializeRequest.model_validate(params)
        return {
            "protocolVersion": 2,
            "info": {"name": "amplifier-agent", "version": version("amplifier-agent-acp")},
            "capabilities": {"session": {}},
        }

    async def dispatch(self, method: str, params: Any, notification: bool) -> Any:
        if not isinstance(params, dict):
            raise RequestError.invalid_params()
        if notification and method != "session/cancel":
            return None
        if method in {"session/new", "session/resume"}:
            cwd = params.get("cwd")
            if (
                not isinstance(cwd, str)
                or params.get("mcpServers", []) not in (None, [])
                or params.get("systemPrompt") is not None
            ):
                raise RequestError.invalid_params()
            _directory(cwd)
            if params.get("additionalDirectories") not in (None, []):
                raise RequestError.invalid_params()
            if method == "session/new":
                await self._require_credentials()
                sid = str(uuid4())
                held = await self._open(sid, cwd, None, None, True, persistence="ephemeral")
                self.live[sid] = Live(held)
                return {"sessionId": sid}
        if method == "session/list":
            cwd = params.get("cwd")
            if params.get("cursor") is not None or (
                cwd is not None and not (isinstance(cwd, str) and Path(cwd).is_absolute())
            ):
                raise RequestError.invalid_params()
            return {
                "sessions": [
                    {"sessionId": sid, "cwd": str(s.held.view.working_directory)}
                    for sid, s in self.live.items()
                    if not s.closing and (cwd is None or s.held.view.working_directory == Path(cwd))
                ]
            }
        if method not in {"session/resume", "session/close", "session/cancel", "session/prompt"} or (
            method == "session/cancel" and not notification
        ):
            raise RequestError.method_not_found(method)
        sid = params.get("sessionId")
        if not isinstance(sid, str):
            raise RequestError.invalid_params()
        s = self.live.get(sid)
        if s is None or s.closing:
            if method == "session/cancel":
                return None
            if method == "session/close" and s is None:
                return {}
            raise not_held(sid)
        if method == "session/resume":
            cursor = params.get("replayFrom")
            if s.held.view.working_directory != Path(params["cwd"]) or (
                cursor is not None and (not isinstance(cursor, dict) or cursor.get("type") != "start")
            ):
                raise RequestError.invalid_params()
            async with s.output:
                if cursor is not None:
                    for entry in s.history:
                        await self.notify(sid, entry)
                    await self.notify(sid, {"sessionUpdate": "replay_complete"})
                await self.notify(sid, s.state)
            return {}
        if method in {"session/cancel", "session/close"}:
            if method == "session/close":
                s.closing = True
            await self.stop(s)
            if method == "session/close":
                await self.close_session(sid)
                self.live.pop(sid, None)
            return {}
        return {"messageId": await self.submit(sid, s, params)}

    async def submit(self, sid: str, s: Live, params: Wire) -> str:
        key = params.get("idempotencyKey")
        if key is not None and (not isinstance(key, str) or not 1 <= len(key) <= 255):
            raise RequestError.invalid_params()
        prompt = schema.PromptRequest.model_validate(params)
        blocks = [b.model_dump(mode="json", by_alias=True, exclude_none=True) for b in prompt.prompt]
        parts = []
        for b in blocks:
            if b["type"] == "text":
                parts.append(b["text"])
            elif b["type"] == "resource_link":
                parts.append(f"[{b['name']}]({b['uri']})")
            else:
                raise RequestError.invalid_params()
        if not parts:
            raise RequestError.invalid_params()
        if key in s.inserted:
            return s.inserted[key]
        task = s.keyed.get(key) if key is not None else None
        if task is None:
            task = asyncio.create_task(self.insert(sid, s, key, blocks, "\n".join(parts)))
            s.pending.add(task)
            if key is not None:
                s.keyed[key] = task
        try:
            # Request cancellation is best effort. Once committed, finish the echo and return success.
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task in s.pending:
                task.cancel()
            return await task
        finally:
            s.pending.discard(task)
            if key is not None and s.keyed.get(key) is task:
                del s.keyed[key]

    async def insert(self, sid: str, s: Live, key: str | None, blocks: list[Wire], text: str) -> str:
        async with s.admission:
            if s.stopping and s.foreground:
                await asyncio.shield(s.foreground)
            turn = s.held.turn
            if turn is not None:
                try:
                    await cast(Steering, turn).steer(text)
                except (AgentError, RuntimeError):
                    # The binding signals a turn that ended before insertion. Drain its final updates first.
                    if s.foreground:
                        await asyncio.shield(s.foreground)
                    turn = None
            fresh = turn is None
            if turn is None:
                s.held.view.begin_turn()
                try:
                    turn = await s.held.session.start_turn(TurnInput([TextPart(text)]))
                except AgentError as error:
                    raise request_error(error) from None
                s.held.turn = turn
            mid = str(uuid4())
            task = asyncio.current_task()
            assert task is not None
            s.pending.discard(task)
            if key is not None:
                s.inserted[key] = mid
            # No suspension between binding acceptance and committing the ID. Install the drain before yielding.
            ready = asyncio.Event()
            if fresh:
                s.foreground = asyncio.create_task(self.drain(sid, s, turn, ready))
            try:
                await self.emit(sid, {"sessionUpdate": "user_message", "content": blocks, "messageId": mid})
                if fresh:
                    await self.emit(sid, {"sessionUpdate": "state_update", "state": "running"})
            finally:
                ready.set()
            return mid

    async def drain(self, sid: str, s: Live, turn: Turn, ready: asyncio.Event) -> None:
        reason = "error"
        try:
            await ready.wait()
            result = await self._run(sid, s.held, turn)
            reason = {"success": "end_turn", "cancelled": "cancelled"}.get(result.state, "error")
        except Exception:
            logger.exception("Foreground work failed")
        finally:
            try:
                await self.emit(sid, {"sessionUpdate": "state_update", "state": "idle", "stopReason": reason})
            finally:
                s.held.turn = None
                s.foreground = None
                s.stopping = False

    async def stop(self, s: Live) -> None:
        for task in list(s.pending):
            task.cancel()
        if s.foreground is not None:
            foreground = s.foreground
            s.stopping = True
            await s.held.cancel()
            await asyncio.shield(foreground)

    async def notify(self, sid: str, update: Wire) -> None:
        with contextlib.suppress(ConnectionError):
            await self.connection.send_notification("session/update", {"sessionId": sid, "update": update})

    async def emit(self, sid: str, update: Wire) -> None:
        s = self.live[sid]
        async with s.output:
            if update["sessionUpdate"] == "state_update":
                s.state = update
            else:
                s.history.append(update)
            await self.notify(sid, update)

    async def _send(self, session_id: str, update: Update) -> None:
        data = update.model_dump(mode="json", by_alias=True, exclude_none=True)
        kind = data["sessionUpdate"]
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            # Whole messages can be replayed as replacements without appending duplicate chunks.
            data.update(sessionUpdate=kind.removesuffix("_chunk"), messageId=str(uuid4()), content=[data["content"]])
        elif kind in {"tool_call", "tool_call_update"}:
            data["sessionUpdate"] = "tool_call_update"
            for block in data.get("content", []):
                if block.get("type") == "diff":
                    path = block["path"]
                    operation = "modify" if block.get("oldText") is not None else "add"
                    block.clear()
                    block.update(type="diff", changes=[{"path": path, "operation": operation}])
        elif kind == "usage_update":
            return
        await self.emit(session_id, data)

    async def _ask(
        self, session_id: str, tool_call: ToolCallUpdate, options: list[PermissionOption]
    ) -> RequestPermissionResponse:
        data = await self.connection.send_request(
            "session/request_permission",
            {
                "sessionId": session_id,
                "title": tool_call.title or "Approve tool call?",
                "subject": {"type": "tool_call", "toolCall": tool_call.model_dump(by_alias=True, exclude_none=True)},
                "options": [option.model_dump(by_alias=True, exclude_none=True) for option in options],
            },
        )
        return RequestPermissionResponse.model_validate(data)

    async def shutdown(self) -> None:
        for s in list(self.live.values()):
            s.closing = True
            await self.stop(s)
        await super().shutdown()
