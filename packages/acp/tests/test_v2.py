"""Exercise the v2 JSON-RPC boundary with an insertion gate instead of a provider."""

import asyncio
import importlib
import sys

from acp import RequestError
from amplifier_agent import Session, Turn, TurnResult
from amplifier_agent_acp._v2 import V2Agent
import pytest

INIT = {"protocolVersion": 2, "info": {"name": "editor", "version": "1"}}


async def test_without_private_steering_negotiates_v1(connect, monkeypatch):
    from amplifier_agent._binding import _factory

    monkeypatch.delattr(Turn, "_steer")
    monkeypatch.delattr(_factory, "sessions_directory")
    monkeypatch.delitem(sys.modules, "amplifier_agent_acp._v2")
    importlib.import_module("amplifier_agent_acp._v2")
    async with connect() as (client, _):
        result = await client._conn.send_request("initialize", INIT)
        assert result["protocolVersion"] == 1


async def test_durable_reconnect_and_terminal_error(connect, monkeypatch, tmp_path):
    from tests.support.engine import provision

    init = {**INIT, "_meta": {"com.microsoft.amplifier.durable-sessions": True}}
    cwd = {"cwd": str(tmp_path)}
    provision(monkeypatch, [{"text": "remember this"}])
    async with connect() as (client, recorder):
        rpc = client._conn
        assert (await rpc.send_request("initialize", init))["_meta"] == init["_meta"]
        result = await rpc.send_request("session/new", cwd)
        session = {"sessionId": result["sessionId"]}
        assert any(o["configId"] == "model" for o in result["configOptions"])
        changed = await rpc.send_request(
            "session/set_config_option", {**session, "configId": "approvals", "value": "ask"}
        )
        assert any(o["configId"] == "approvals" and o["currentValue"] == "ask" for o in changed["configOptions"])
        prompt = {**session, "prompt": [{"type": "text", "text": "first prompt"}]}
        assert (await rpc.send_request("session/prompt", prompt))["messageId"]
        await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("stopReason") == "end_turn")

    provision(monkeypatch, [{"failure": True}])
    async with connect() as (client, recorder):
        rpc = client._conn
        await rpc.send_request("initialize", init)
        listed = await rpc.send_request("session/list", cwd)
        assert [s["sessionId"] for s in listed["sessions"]] == [session["sessionId"]]
        resumed = await rpc.send_request("session/resume", {**cwd, **session, "replayFrom": {"type": "start"}})
        assert resumed["configOptions"]
        updates = [m["params"]["update"] for m in recorder.wire if m.get("method") == "session/update"]
        assert [
            u["content"][0]["text"] for u in updates if u["sessionUpdate"] in {"user_message", "agent_message"}
        ] == ["first prompt", "remember this"]
        assert (await rpc.send_request("session/prompt", prompt))["messageId"]
        terminal = await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("stopReason") == "error")
        error = terminal["params"]["update"]["error"]
        assert isinstance(error["code"], int)
        assert error["data"]["code"]
        assert error["message"]


@pytest.mark.parametrize("work", ["text", "read_file", "delegate"])
async def test_real_turn_consumes_correction(connect, monkeypatch, tmp_path, work):
    from amplifier_agent_engine._engine import assembly

    from tests.support.scripted_provider import ScriptedFactory

    entered, release = asyncio.Event(), asyncio.Event()
    probes = []
    (tmp_path / "sample.txt").write_text("ORCHID")
    delegate = work == "delegate"

    async def factory(config, coordinator):
        if coordinator.session_id.startswith("probe-"):
            return await ScriptedFactory(None)(config, coordinator)
        child = bool(probes)
        tool = (
            {"name": "delegate", "arguments": {"instruction": "Report status"}}
            if delegate
            else {"name": "read_file", "arguments": {"file_path": "sample.txt"}}
        )
        step = {"text": "first"} if work == "text" else {"tool": tool}
        probe = ScriptedFactory([{"text": "child done"}] if child else [step, {"text": "corrected"}])
        probes.append(probe)
        provider = await probe(config, coordinator)
        complete = provider.complete

        async def gated(request, **kwargs):
            if child == delegate and not entered.is_set():
                entered.set()
                await release.wait()
            return await complete(request, **kwargs)

        provider.complete = gated
        return provider

    monkeypatch.setattr(assembly, "_provider_factory", factory)
    # Let the engine finish before the accepted insertion resumes in the face.
    drained = asyncio.Event()
    steer, run = Turn._steer, V2Agent._run

    async def delayed_echo(self, text):
        await steer(self, text)
        await drained.wait()

    async def observe_drain(self, sid, held, turn):
        try:
            return await run(self, sid, held, turn)
        finally:
            drained.set()

    monkeypatch.setattr(Turn, "_steer", delayed_echo)
    monkeypatch.setattr(V2Agent, "_run", observe_drain)
    monkeypatch.setenv("AMPLIFIER_AGENT_APPROVALS", "allow")
    async with asyncio.timeout(20), connect() as (client, recorder):
        rpc = client._conn
        init = {**INIT, "_meta": {"com.microsoft.amplifier.durable-sessions": True}}
        assert (await rpc.send_request("initialize", init))["protocolVersion"] == 2
        cwd = {"cwd": str(tmp_path)}
        opened = await rpc.send_request("session/new", cwd)
        session = {"sessionId": opened["sessionId"]}

        def prompt(text):
            return rpc.send_request(
                "session/prompt", {**session, "prompt": [{"type": "text", "text": text}], "idempotencyKey": text}
            )

        first = await prompt("Start work")
        await entered.wait()
        with pytest.raises(RequestError) as invalid:
            await prompt(" \t\n")
        queued = asyncio.Event()
        from amplifier_module_loop_streaming.steering import SteeringQueue

        original = SteeringQueue.steer

        def observe(queue, text):
            original(queue, text)
            queued.set()

        monkeypatch.setattr(SteeringQueue, "steer", observe)
        correction = "Use the revised title"
        submission = asyncio.create_task(prompt(correction))
        try:
            await queued.wait()
            assert not submission.done()
        finally:
            release.set()
        await submission
        assert invalid.value.code == -32602
        await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("stopReason") == "end_turn")
        parent = probes[0].requests
        assert len(parent) == 2
        assert sum(m.get("content") == correction and m["role"] == "user" for m in parent[1]["messages"]) == 1
        if delegate:
            assert "child done" in str(parent[1]["messages"])
            assert correction not in str(probes[1].requests)
        elif work == "read_file":
            assert "ORCHID" in str(parent[1]["messages"])
        states = [
            m["params"]["update"]["state"]
            for m in recorder.wire
            if m.get("params", {}).get("update", {}).get("sessionUpdate") == "state_update"
        ]
        assert states == ["running", "idle"]
        ordered = [m["params"]["update"] for m in recorder.wire if m.get("method") == "session/update"]
        assert next(
            i for i, u in enumerate(ordered) if u.get("messageId") == (submission.result())["messageId"]
        ) < next(i for i, u in enumerate(ordered) if u.get("state") == "idle")

        def messages(recorder):
            transcript = {}
            for envelope in recorder.wire:
                update = envelope.get("params", {}).get("update", {})
                if update.get("sessionUpdate") in {"user_message", "agent_message", "agent_thought"}:
                    transcript[update["messageId"]] = update
            return list(transcript.values())

        live = messages(recorder)
        answers = [m["content"][0]["text"] for m in live if m["sessionUpdate"] == "agent_message"]
        assert "".join(answers) == ("firstcorrected" if work == "text" else "corrected")
        assert [m["content"][0]["text"] for m in live if m["sessionUpdate"] == "user_message"] == [
            "Start work",
            correction,
        ]
    async with connect() as (client, recorder):
        await client._conn.send_request("initialize", init)
        await client._conn.send_request("session/resume", {**session, **cwd, "replayFrom": {"type": "start"}})
        assert messages(recorder) == live
        for text, expected in [("Start work", first), (correction, submission.result())]:
            assert (
                await client._conn.send_request(
                    "session/prompt", {**session, "prompt": [{"type": "text", "text": text}], "idempotencyKey": text}
                )
                == expected
            )
        assert messages(recorder) == live
        await client._conn.send_request("session/close", session)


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

    monkeypatch.setattr(Turn, "_steer", steer)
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


async def test_durable_retry_after_steering_withdrawal(connect, monkeypatch, tmp_path):
    from tests.support.engine import provision

    provision(monkeypatch, [{"text": "ok"}])
    waiting, withdrawn = asyncio.Event(), asyncio.Event()
    original_run = V2Agent._run

    async def hold_drain(self, sid, held, turn):
        await withdrawn.wait()
        return await original_run(self, sid, held, turn)

    async def pending(self, text):
        waiting.set()
        try:
            await asyncio.Future()
        finally:
            withdrawn.set()

    monkeypatch.setattr(Turn, "_steer", pending)
    monkeypatch.setattr(V2Agent, "_run", hold_drain)
    init = {**INIT, "_meta": {"com.microsoft.amplifier.durable-sessions": True}}
    cwd = {"cwd": str(tmp_path)}
    async with asyncio.timeout(15), connect() as (client, _):
        rpc = client._conn
        await rpc.send_request("initialize", init)
        sid = (await rpc.send_request("session/new", cwd))["sessionId"]
        prompt = {"sessionId": sid, "prompt": [{"type": "text", "text": "start"}]}
        await rpc.send_request("session/prompt", prompt)
        retry = {**prompt, "prompt": [{"type": "text", "text": "correction"}], "idempotencyKey": "retry"}
        task = asyncio.create_task(rpc.send_request("session/prompt", retry))
        await waiting.wait()
        await rpc.send_request("session/close", {"sessionId": sid})
        with pytest.raises(RequestError) as error:
            await task
        assert error.value.code == -32800
    async with connect() as (client, recorder):
        rpc = client._conn
        await rpc.send_request("initialize", init)
        await rpc.send_request("session/resume", {**cwd, "sessionId": sid})
        mid = (await rpc.send_request("session/prompt", retry))["messageId"]
        await recorder.until(lambda m: m.get("params", {}).get("update", {}).get("messageId") == mid)
        assert await rpc.send_request("session/prompt", retry) == {"messageId": mid}
