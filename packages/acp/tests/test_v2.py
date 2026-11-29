"""Exercise the v2 JSON-RPC boundary with an insertion gate instead of a provider."""

import asyncio

from acp import RequestError
from amplifier_agent import Session, Turn, TurnResult
from amplifier_agent_acp._v2 import V2Agent
import pytest

INIT = {"protocolVersion": 2, "info": {"name": "editor", "version": "1"}}


@pytest.mark.parametrize("stop", ["session/cancel", "session/close"])
async def test_insert_retry_replay_and_stop(connect, monkeypatch, tmp_path, stop):
    inserted = []
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def start_turn(self, input):
        inserted.append(input.content[0].text)
        return object.__new__(Turn)

    async def steer(self, text):
        started.set()
        await release.wait()
        inserted.append(text)

    async def run(self, sid, held, turn):
        await finished.wait()
        return TurnResult("cancelled")

    async def cancel(self):
        finished.set()

    monkeypatch.setattr(Turn, "steer", steer, raising=False)
    monkeypatch.setattr(Turn, "cancel", cancel)
    monkeypatch.setattr(Session, "start_turn", start_turn)
    monkeypatch.setattr(V2Agent, "_run", run)
    async with asyncio.timeout(15), connect() as (client, recorder):
        rpc = client._conn
        result = await rpc.send_request("initialize", INIT)
        assert result["protocolVersion"] == 2
        assert result["capabilities"] == {"session": {}}
        cwd = {"cwd": str(tmp_path)}
        session = await rpc.send_request("session/new", cwd)
        assert await rpc.send_request("session/list", {}) == {"sessions": [{**session, **cwd}]}

        def prompt(text):
            return rpc.send_request(
                "session/prompt", {**session, "prompt": [{"type": "text", "text": text}], "idempotencyKey": text}
            )

        def updates():
            return [m["params"]["update"] for m in recorder.wire if m.get("method") == "session/update"]

        first = await prompt("first")
        second = asyncio.create_task(prompt("second"))
        await started.wait()
        assert not second.done()
        assert inserted == ["first"]
        retry = asyncio.create_task(prompt("second"))
        release.set()
        assert await retry == await second == await prompt("second")
        assert inserted == ["first", "second"]
        messages = [u for u in updates() if u["sessionUpdate"] == "user_message"]
        assert [u["messageId"] for u in messages] == [first["messageId"], (await second)["messageId"]]
        await rpc.send_request("session/resume", {**session, **cwd, "replayFrom": {"type": "start"}})
        assert updates()[-4:] == [
            *messages,
            {"sessionUpdate": "replay_complete"},
            {"sessionUpdate": "state_update", "state": "running"},
        ]

        started.clear()
        release.clear()
        pending = asyncio.create_task(prompt("withdrawn"))
        await started.wait()
        if stop == "session/cancel":
            await rpc.send_notification(stop, session)
        else:
            await rpc.send_request(stop, session)
        with pytest.raises(RequestError) as error:
            await pending
        assert error.value.code == -32800
        await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("stopReason") == "cancelled")
        assert inserted == ["first", "second"]
        await rpc.send_request("session/close", session)
        assert await rpc.send_request("session/list", {}) == {"sessions": []}
