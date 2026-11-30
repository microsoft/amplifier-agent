"""Reconnect at the crash boundary between engine commit and ACP drain."""

import contextlib
import json
import sqlite3

from acp import RequestError
from amplifier_agent_acp._v2 import Live, _reconcile
import pytest

from tests.support.engine import provision


async def test_retry_cannot_acknowledge_failed_journal_write(connect, monkeypatch, tmp_path):
    provision(monkeypatch, [{"text": "done"}])
    remember = Live.remember

    def fail_echo(self, entry, key=None):
        if key == "once":
            raise sqlite3.OperationalError("simulated journal failure")
        remember(self, entry, key)

    monkeypatch.setattr(Live, "remember", fail_echo)
    async with connect() as (client, recorder):
        rpc = client._conn
        await rpc.send_request(
            "initialize",
            {
                "protocolVersion": 2,
                "info": {"name": "editor", "version": "1"},
                "_meta": {"com.microsoft.amplifier.durable-sessions": True},
            },
        )
        sid = (await rpc.send_request("session/new", {"cwd": str(tmp_path)}))["sessionId"]
        params = {"sessionId": sid, "prompt": [{"type": "text", "text": "work"}], "idempotencyKey": "once"}
        with pytest.raises(RequestError):
            await rpc.send_request("session/prompt", params)
        with pytest.raises(RequestError, match="outcome unknown"):
            await rpc.send_request("session/prompt", params)
        await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("state") == "idle")


async def test_resume_repairs_unmarked_journal_once(connect, monkeypatch, tmp_path):
    init = {
        "protocolVersion": 2,
        "info": {"name": "editor", "version": "1"},
        "_meta": {"com.microsoft.amplifier.durable-sessions": True},
    }
    cwd = {"cwd": str(tmp_path)}
    provision(monkeypatch, [{"tool": {"name": "read_file", "arguments": {"file_path": "hello.txt"}}}, {"text": "done"}])
    (tmp_path / "hello.txt").write_text("hello")
    monkeypatch.setenv("AMPLIFIER_AGENT_APPROVALS", "allow")
    async with connect() as (client, recorder):
        rpc = client._conn
        await rpc.send_request("initialize", init)
        sid = (await rpc.send_request("session/new", cwd))["sessionId"]
        prompt = [{"type": "text", "text": "Read hello.txt"}]
        mid = (await rpc.send_request("session/prompt", {"sessionId": sid, "prompt": prompt}))["messageId"]
        await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("stopReason") == "end_turn")

    (path,) = tmp_path.rglob("acp-v2.sqlite3")
    with contextlib.closing(sqlite3.connect(path)) as db, db:
        # Leave exactly what a legacy journal contained if the face stopped after announcing the call.
        turn, row, announcement = db.execute(
            "SELECT turn, rowid, body FROM updates WHERE json_extract(body, '$.status')='pending'"
        ).fetchone()
        assert db.execute("SELECT turn FROM complete_turns").fetchall() == [(turn,)]
        db.execute("DROP TABLE complete_turns")
        db.execute("INSERT INTO prompts VALUES ('interrupted', NULL)")
        db.execute("DELETE FROM updates WHERE rowid > ?", (row,))
        correction = {
            "sessionUpdate": "user_message",
            "content": [{"type": "text", "text": "Use it"}],
            "messageId": "edit",
        }
        db.execute("INSERT INTO updates VALUES (?, ?, ?)", (turn, "edit", json.dumps(correction)))
        interrupted = {**correction, "messageId": "orphan"}
        db.execute("INSERT INTO updates VALUES (?, ?, ?)", ("lost", "orphan", json.dumps(interrupted)))
        db.execute("INSERT INTO updates VALUES (?, NULL, ?)", ("lost", announcement))
        db.execute("INSERT INTO prompts VALUES ('accepted', 'orphan')")

    async def resume():
        async with connect() as (client, recorder):
            await client._conn.send_request("initialize", init)
            await client._conn.send_request(
                "session/resume", {**cwd, "sessionId": sid, "replayFrom": {"type": "start"}}
            )
            with pytest.raises(RequestError, match="outcome unknown"):
                await client._conn.send_request(
                    "session/prompt", {"sessionId": sid, "prompt": prompt, "idempotencyKey": "interrupted"}
                )
            assert await client._conn.send_request(
                "session/prompt", {"sessionId": sid, "prompt": interrupted["content"], "idempotencyKey": "accepted"}
            ) == {"messageId": "orphan"}
            await client._conn.send_request("session/close", {"sessionId": sid})
            return [
                u
                for m in recorder.wire
                if (u := m.get("params", {}).get("update", {})).get("sessionUpdate")
                in {"user_message", "tool_call_update", "agent_message"}
            ]

    updates = await resume()
    assert [u["sessionUpdate"] for u in updates] == [
        "user_message",
        "tool_call_update",
        "user_message",
        "tool_call_update",
        "agent_message",
        "user_message",
    ]
    first, call, edit, settlement, answer, orphan = updates
    assert orphan == {**interrupted, "_meta": {"com.microsoft.amplifier.interrupted": True}}
    assert first["messageId"] == mid
    assert first["content"] == prompt
    assert call == json.loads(announcement)
    assert edit == correction
    assert settlement["toolCallId"] == call["toolCallId"]
    assert settlement["status"] == "completed"
    assert answer["content"][0]["text"] == "done"
    assert await resume() == updates


def test_reconcile_split_streams_without_moving_corrections():
    def message(kind, mid, text):
        return {"sessionUpdate": kind, "messageId": mid, "content": [{"type": "text", "text": text}]}

    first = message("agent_thought", "thought", "one two")
    before = message("agent_message", "before", "same")
    correction = message("user_message", "correction", "again")
    partial = message("agent_message", "after", "sam")
    committed = [
        message("agent_thought", "1", "one "),
        message("agent_thought", "2", "two"),
        message("agent_message", "3", "samesame"),
    ]
    assert _reconcile([first, before, correction, partial], committed) == [
        first,
        before,
        correction,
        message("agent_message", "after", "same"),
    ]
    assert _reconcile([first, before, correction], committed) == [
        first,
        before,
        correction,
        message("agent_message", "3", "same"),
    ]
