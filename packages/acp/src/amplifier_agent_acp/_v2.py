"""Negotiated v2 sessions. A submission owns insertion; a separate task owns foreground work."""

import asyncio
import contextlib
from dataclasses import dataclass, field
from importlib.metadata import version
import json
import logging
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from acp import RequestError
from acp.connection import Connection
from acp.experimental.v2 import schema
from acp.schema import HttpMcpServer, McpServerStdio, PermissionOption, RequestPermissionResponse, ToolCallUpdate
from amplifier_agent import AgentError, AgentOptions, TextPart, Turn, TurnInput

from amplifier_agent_acp._agent import AcpAgent, McpServers, _directory, _Held
from amplifier_agent_acp._approval_policy import instance_owner, negotiated
from amplifier_agent_acp._errors import busy, internal, not_held, request_error
from amplifier_agent_acp._tool_identity import capability as tool_identity_capability
from amplifier_agent_acp._updates import Update, replay

Wire = dict[str, Any]
logger = logging.getLogger(__name__)
DURABLE = "com.microsoft.amplifier.durable-sessions"


def _servers(raw: Any) -> McpServers:
    servers: McpServers = []
    if raw is not None and not isinstance(raw, list):
        raise RequestError.invalid_params()
    for item in raw or []:
        if not isinstance(item, dict):
            raise RequestError.invalid_params()
        if item.get("type", "stdio") == "stdio":
            servers.append(McpServerStdio.model_validate({"args": [], "env": [], **item}))
        elif item.get("type") == "http":
            servers.append(HttpMcpServer.model_validate({"headers": [], **item}))
        else:
            raise RequestError.invalid_params({"supportedTransports": ["stdio", "http"]})
    return servers


def _config(data: Wire) -> Wire:
    for option in data["configOptions"]:
        option["configId"] = option.pop("id")
    return data


def _reconcile(saved: list[Wire], committed: list[Wire]) -> list[Wire]:
    """Keep the observed wire order; append only the activity the drain had not delivered."""
    messages = {"agent_message", "agent_thought"}
    # Corrections can split one engine activity across several wire IDs. Conversely,
    # adjacent reasoning blocks can share a wire ID. Match text, not message counts.
    seen = {kind: "".join(e["content"][0]["text"] for e in saved if e["sessionUpdate"] == kind) for kind in messages}
    offsets = dict.fromkeys(messages, 0)
    has_prompt = any(e["sessionUpdate"] == "user_message" for e in saved)
    tools = {(e["toolCallId"], e.get("status")) for e in saved if e["sessionUpdate"] == "tool_call_update"}
    result = saved.copy()
    for entry in committed:
        kind = entry["sessionUpdate"]
        if kind == "user_message" and has_prompt:
            # The journal has the original blocks and ID, not the engine's flattened input.
            continue
        if kind == "tool_call_update" and (entry["toolCallId"], entry.get("status")) in tools:
            continue
        if kind in messages:
            text = entry["content"][0]["text"]
            start = offsets[kind]
            count = min(len(text), len(seen[kind]) - start)
            if seen[kind].startswith(text[:count], start):
                offsets[kind] += count
                text = text[count:]
            if not text:
                continue
            if result and result[-1]["sessionUpdate"] == kind:
                entry = result.pop()
                text = entry["content"][0]["text"] + text
            entry = {**entry, "content": [{"type": "text", "text": text}]}
        result.append(entry)
    return result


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
    journal: Path | None = None
    turn_id: str | None = None
    stream: Wire | None = None
    echo_done: asyncio.Event | None = None

    @classmethod
    def durable(cls, held: _Held) -> "Live":
        from amplifier_agent._binding._factory import sessions_directory

        root = sessions_directory(AgentOptions(working_directory=held.view.working_directory))
        path = root / "sessions" / held.session.info.session_id / "acp-v2.sqlite3"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS updates (turn TEXT, id TEXT UNIQUE, body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS complete_turns (turn TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS prompts (key TEXT PRIMARY KEY, message TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS turn_order (turn TEXT PRIMARY KEY)")
            with db:
                db.execute(
                    "INSERT OR IGNORE INTO turn_order SELECT turn FROM updates GROUP BY turn ORDER BY min(rowid)"
                )
        return cls(held, journal=path)

    def remember(self, entry: Wire, key: str | None = None) -> None:
        mid = entry.get("messageId")
        if self.journal is not None and self.turn_id is not None:
            with contextlib.closing(sqlite3.connect(self.journal)) as db, db:
                db.execute("INSERT OR IGNORE INTO turn_order VALUES (?)", (self.turn_id,))
                db.execute(
                    "INSERT INTO updates VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                    (self.turn_id, mid, json.dumps(entry)),
                )
                if key is not None:
                    db.execute("UPDATE prompts SET message=? WHERE key=?", (mid, key))
        if mid and self.history and self.history[-1].get("messageId") == mid:
            self.history[-1] = entry
        else:
            self.history.append(entry)

    def withdraw(self, key: str | None) -> None:
        if key is not None and self.journal is not None:
            with contextlib.closing(sqlite3.connect(self.journal)) as db, db:
                db.execute("DELETE FROM prompts WHERE key=? AND message IS NULL", (key,))


class V2Agent(AcpAgent):
    def __init__(self, connection: Connection) -> None:
        super().__init__()
        self.connection = connection
        self.live: dict[str, Live] = {}
        self.durable = False

    def initialize_v2(self, params: Wire, requested: int) -> Wire:
        if requested == 2:
            schema.InitializeRequest.model_validate(params)
        meta = params.get("_meta") or {}
        self.durable = isinstance(meta, dict) and meta.get(DURABLE) is True
        self._approval_instance = instance_owner(meta) if self.durable else None
        return {
            "protocolVersion": 2,
            "info": {"name": "amplifier-agent", "version": version("amplifier-agent-acp")},
            "capabilities": {
                **({"_meta": tool_identity_capability()} if self.durable else {}),
                "session": {"mcp": {"stdio": {}, "http": {}}, "additionalDirectories": {}} if self.durable else {},
            },
            **({"_meta": {DURABLE: True, **(negotiated() if self._approval_instance else {})}} if self.durable else {}),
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
                or (not self.durable and params.get("mcpServers", []) not in (None, []))
                or params.get("systemPrompt") is not None
            ):
                raise RequestError.invalid_params()
            _directory(cwd)
            directories = params.get("additionalDirectories")
            if directories is not None and (
                not isinstance(directories, list)
                or not all(isinstance(d, str) for d in directories)
                or (directories and not self.durable)
            ):
                raise RequestError.invalid_params()
            servers = _servers(params.get("mcpServers"))
            if method == "session/new":
                if self.durable:
                    result = await self.new_session(cwd, directories, servers)
                    self.live[result.session_id] = Live.durable(self._held(result.session_id))
                    return _config(result.model_dump(by_alias=True, exclude_none=True))
                await self._require_credentials()
                sid = str(uuid4())
                held = await self._open(sid, cwd, None, None, True, persistence="ephemeral")
                self.live[sid] = Live(held)
                return {"sessionId": sid}
            sid = params.get("sessionId")
            cursor = params.get("replayFrom")
            if not isinstance(sid, str) or (
                cursor is not None and (not isinstance(cursor, dict) or cursor.get("type") != "start")
            ):
                raise RequestError.invalid_params()
            if self.durable and sid not in self.live:
                held = await self._acquire(sid, cwd, directories, servers)
                if sid not in self.live:
                    s = Live.durable(held)
                    assert s.journal is not None
                    with contextlib.closing(sqlite3.connect(s.journal)) as db:
                        committed_ids = {record.turn_id for record in held.session.history}
                        interrupted: list[Wire] = []
                        before: dict[str, list[Wire]] = {}
                        for (tid,) in db.execute("SELECT turn FROM turn_order ORDER BY rowid"):
                            if tid in committed_ids:
                                before[tid], interrupted = interrupted, []
                            else:
                                for (body,) in db.execute(
                                    "SELECT body FROM updates WHERE turn=? ORDER BY rowid", (tid,)
                                ):
                                    entry = json.loads(body)
                                    if entry["sessionUpdate"] == "user_message":
                                        interrupted.append(
                                            {**entry, "_meta": {"com.microsoft.amplifier.interrupted": True}}
                                        )
                        for record in held.session.history:
                            s.history.extend(before.get(record.turn_id, []))
                            key = (record.turn_id,)
                            saved = [
                                json.loads(body)
                                for (body,) in db.execute("SELECT body FROM updates WHERE turn=? ORDER BY rowid", key)
                            ]
                            if not db.execute("SELECT 1 FROM complete_turns WHERE turn=?", key).fetchone():
                                committed = [
                                    entry
                                    for item in replay(held.view, record, sid)
                                    if (entry := self._project(item)) is not None
                                ]
                                saved = _reconcile(saved, committed)
                                # Persist recovered IDs and the marker together, even for pre-journal turns.
                                with db:
                                    db.execute("DELETE FROM updates WHERE turn=?", key)
                                    db.executemany(
                                        "INSERT INTO updates VALUES (?, ?, ?)",
                                        ((record.turn_id, e.get("messageId"), json.dumps(e)) for e in saved),
                                    )
                                    db.execute("INSERT INTO complete_turns VALUES (?)", key)
                            s.history.extend(saved)
                        s.history.extend(interrupted)
                    self.live[sid] = s
        if method == "session/list":
            cwd = params.get("cwd")
            if params.get("cursor") is not None or (
                cwd is not None and not (isinstance(cwd, str) and Path(cwd).is_absolute())
            ):
                raise RequestError.invalid_params()
            if self.durable:
                return (await self.list_sessions(cwd)).model_dump(by_alias=True, exclude_none=True)
            return {
                "sessions": [
                    {"sessionId": sid, "cwd": str(s.held.view.working_directory)}
                    for sid, s in self.live.items()
                    if not s.closing and (cwd is None or s.held.view.working_directory == Path(cwd))
                ]
            }
        if self.durable and method == "session/set_config_option":
            request = schema.SetSessionConfigOptionIdRequest.model_validate(params)
            s = self.live.get(request.session_id)
            if s is None or s.closing:
                raise not_held(request.session_id)
            if request.config_id != "approvals" and (s.pending or s.foreground):
                raise busy(request.session_id)
            result = await self.set_config_option(request.config_id, request.session_id, request.value)
            return _config(result.model_dump(by_alias=True, exclude_none=True))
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
            if self.durable:
                self._offer_models(sid, s.held)
                return _config(
                    {
                        "configOptions": [
                            o.model_dump(by_alias=True, exclude_none=True)
                            for o in s.held.config_options(self._models_now())
                        ]
                    }
                )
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
            ready = asyncio.Event()
            if key is not None and s.journal is not None:
                with contextlib.closing(sqlite3.connect(s.journal)) as db, db:
                    row = db.execute("SELECT message FROM prompts WHERE key=?", (key,)).fetchone()
                    if row is not None:
                        if row[0] is None:
                            raise RequestError(
                                -32000, "Prompt outcome unknown. Inspect session history before resubmitting."
                            )
                        return row[0]
                    if turn is not None and not text.strip():
                        raise RequestError.invalid_params()
                    # Reserve before calling the engine: a crash can leave external effects without an echo.
                    db.execute("INSERT INTO prompts VALUES (?, NULL)", (key,))
            if turn is not None:
                if not text.strip():
                    raise RequestError.invalid_params()
                s.echo_done = ready
                try:
                    await turn._steer(text)
                except asyncio.CancelledError:
                    ready.set()
                    # The engine returns normally if insertion already won the cancellation race.
                    s.withdraw(key)
                    raise
                except (AgentError, RuntimeError):
                    ready.set()
                    # The binding signals a turn that ended before insertion. Drain its final updates first.
                    if s.foreground:
                        await asyncio.shield(s.foreground)
                    turn = None
                except BaseException:
                    ready.set()
                    raise
            fresh = turn is None
            if turn is None:
                s.held.view.begin_turn()
                try:
                    turn = await s.held.session.start_turn(TurnInput([TextPart(text)]))
                except AgentError as error:
                    s.withdraw(key)
                    raise request_error(error) from None
                s.held.turn = turn
                if s.journal is not None:
                    s.turn_id = turn.info.turn_id
            mid = str(uuid4())
            task = asyncio.current_task()
            assert task is not None
            s.pending.discard(task)
            if key is not None and s.journal is None:
                s.inserted[key] = mid
            # Durable retries join the in-flight task or read the committed journal, never the memory cache.
            if fresh:
                ready = asyncio.Event()
                s.foreground = asyncio.create_task(self.drain(sid, s, turn, ready))
            try:
                await self.emit(sid, {"sessionUpdate": "user_message", "content": blocks, "messageId": mid}, key)
                if fresh:
                    await self.emit(sid, {"sessionUpdate": "state_update", "state": "running"})
            finally:
                ready.set()
            return mid

    async def drain(self, sid: str, s: Live, turn: Turn, ready: asyncio.Event) -> None:
        reason = "error"
        failure = internal()
        try:
            await ready.wait()
            result = await self._run(sid, s.held, turn)
            s.stopping = True
            if s.echo_done is not None:
                await s.echo_done.wait()
            if s.journal is not None and s.turn_id is not None and result.state in {"success", "cancelled"}:
                with contextlib.closing(sqlite3.connect(s.journal)) as db, db:
                    db.execute("INSERT INTO complete_turns VALUES (?)", (s.turn_id,))
            reason = {"success": "end_turn", "cancelled": "cancelled"}.get(result.state, "error")
            if result.error is not None:
                failure = request_error(result.error)
        except AgentError as error:
            failure = request_error(error)
        except RequestError as error:
            failure = error
        except Exception:
            logger.exception("Foreground work failed")
        finally:
            try:
                s.stopping = True
                if s.echo_done is not None:
                    await s.echo_done.wait()
                terminal: Wire = {"sessionUpdate": "state_update", "state": "idle", "stopReason": reason}
                if self.durable and reason == "error":
                    terminal["error"] = failure.to_error_obj()
                await self.emit(sid, terminal)
            finally:
                s.held.turn = None
                s.turn_id = None
                s.foreground = None
                s.echo_done = None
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

    async def emit(self, sid: str, update: Wire, key: str | None = None) -> None:
        s = self.live[sid]
        async with s.output:
            kind = update["sessionUpdate"]
            if kind in {"agent_message", "agent_thought"}:
                if s.stream is not None and s.stream["sessionUpdate"] == kind:
                    previous = s.stream
                    update = {
                        **update,
                        "messageId": previous["messageId"],
                        "content": [
                            {"type": "text", "text": previous["content"][0]["text"] + update["content"][0]["text"]}
                        ],
                    }
                s.stream = update
            elif kind in {"user_message", "tool_call_update", "state_update"}:
                s.stream = None
            if update["sessionUpdate"] == "state_update":
                s.state = update
            else:
                s.remember(update, key)
            await self.notify(sid, update)

    async def _send(self, session_id: str, update: Update) -> None:
        entry = self._project(update)
        if entry is not None:
            await self.emit(session_id, entry)

    @staticmethod
    def _project(update: Update) -> Wire | None:
        data = update.model_dump(mode="json", by_alias=True, exclude_none=True)
        kind = data["sessionUpdate"]
        if kind in {"user_message_chunk", "agent_message_chunk", "agent_thought_chunk"}:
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
            return None
        elif kind == "config_option_update":
            return _config(data)
        return data

    async def _ask(
        self, session_id: str, tool_call: ToolCallUpdate, options: list[PermissionOption]
    ) -> RequestPermissionResponse:
        call = tool_call.model_dump(by_alias=True, exclude_none=True)
        data = await self.connection.send_request(
            "session/request_permission",
            {
                "sessionId": session_id,
                "title": tool_call.title or "Approve tool call?",
                "subject": {"type": "tool_call", "toolCall": call},
                **({"toolCall": call} if self.durable else {}),
                "options": [option.model_dump(by_alias=True, exclude_none=True) for option in options],
            },
        )
        return RequestPermissionResponse.model_validate(data)

    async def shutdown(self) -> None:
        for s in list(self.live.values()):
            s.closing = True
            await self.stop(s)
        await super().shutdown()
