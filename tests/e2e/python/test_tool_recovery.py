import asyncio
import json
from pathlib import Path
import sys

from amplifier_agent import (
    BUILTIN_TOOLS,
    AgentError,
    AgentOptions,
    ApprovalResponse,
    McpServer,
    SessionOptions,
    TextPart,
    Tool,
    ToolFailed,
    ToolOutcomeUnknown,
    TurnInput,
    create_agent,
)
import pytest
import yaml

from tests.support.engine import provision_many as provision

SCHEMA = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}


def call(tool_name, **arguments):
    return {"tool": {"name": tool_name, "arguments": arguments}}


def options(**kwargs):
    return AgentOptions(
        provider="anthropic", model="claude-sonnet-5", approvals="allow", tool_error_policy="continue", **kwargs
    )


async def collect(session):
    turn = await session.start_turn(TurnInput([TextPart("Perform the requested work.")]))
    return [event async for event in turn.events()]


def resolutions(events):
    calls = [event.payload.call.call_id for event in events if event.type == "tool_call"]
    results = [event.payload.resolution for event in events if event.type == "tool_result"]
    assert len(calls) == len(results) == len(set(calls))
    assert set(calls) == {result.call_id for result in results}
    requests = [event.payload.request.request_id for event in events if event.type == "approval_request"]
    decisions = [event.payload.resolution.request_id for event in events if event.type == "approval_decision"]
    assert len(requests) == len(decisions) == len(set(requests))
    assert set(requests) == set(decisions)
    assert [event.type for event in events].count("terminal") == 1
    return results


@pytest.mark.parametrize(
    ("policy", "failure", "outcome", "code", "recoverable"),
    [
        ("stop", RuntimeError("Callback failed"), "unknown", "tool_callback_failed", False),
        ("stop", ToolFailed("Execution failed"), "failed", "tool_failed", False),
        ("stop", ToolOutcomeUnknown("Execution uncertain"), "unknown", "tool_completion_unknown", False),
        ("stop", None, "unknown", "tool_result_invalid", False),
        ("continue", ToolFailed("Execution failed"), "failed", "tool_failed", True),
        ("continue", ToolOutcomeUnknown("Execution uncertain"), "unknown", "tool_completion_unknown", True),
        ("continue", RuntimeError("Callback failed"), "unknown", "tool_callback_failed", False),
        (
            "continue",
            AgentError("tool_failed", "executor", "Guard failed", "Repair the guard."),
            "unknown",
            "tool_callback_failed",
            False,
        ),
        ("continue", None, "unknown", "tool_result_invalid", False),
    ],
    ids=[
        "stop-callback",
        "stop-failed",
        "stop-unknown",
        "stop-invalid",
        "continue-failed",
        "continue-unknown",
        "continue-callback",
        "continue-guard",
        "continue-invalid",
    ],
)
async def test_callback_outcomes_preserve_policy_history_and_single_execution(
    monkeypatch,
    policy,
    failure,
    outcome,
    code,
    recoverable,
):
    script = [call("effect"), {"text": "Failure acknowledged"}]
    if recoverable:
        script.append({"text": "Next turn"})
    probes = provision(monkeypatch, script)
    effects = []

    async def effect(arguments, context):
        effects.append(context.call_id)
        if failure is not None:
            raise failure
        return {"invalid": "result"}

    settings = options(tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])
    settings.tool_error_policy = policy
    async with await create_agent(settings) as agent:
        settings.tool_error_policy = "continue" if policy == "stop" else "stop"
        async with await agent.create_session(SessionOptions(persistence="ephemeral")) as session:
            events = await collect(session)
            terminal = events[-1].payload
            assert terminal.state == ("success" if recoverable else "failure")
            if not recoverable:
                assert terminal.error.code == code
                assert terminal.error.remedy
            assert len(probes[0].requests) == (2 if recoverable else 1)
            assert (await session.run(TurnInput([TextPart("Continue")]))).state == "success"
    (result,) = resolutions(events)
    assert result.outcome == outcome
    assert result.error.code == code
    assert result.error.remedy
    assert effects == [result.call_id]
    assert len(probes[0].requests) == (3 if recoverable else 2)
    first_offered = {tool["name"] for tool in probes[0].requests[0]["tools"]}
    assert "effect" in first_offered
    if recoverable:
        next_offered = {tool["name"] for tool in probes[0].requests[1]["tools"]}
        if outcome == "unknown":
            assert "effect" not in next_offered
            assert next_offered < first_offered
        else:
            assert next_offered == first_offered
    assert {tool["name"] for tool in probes[0].requests[-1]["tools"]} == first_offered
    for request in probes[0].requests[1:]:
        (message,) = [message for message in request["messages"] if message["role"] == "tool"]
        content = json.loads(message["content"])
        if "success" in content:
            assert content["success"] is False
            assert content["error"] == vars(result.error)
            content = content["output"]
        assert content == {"call_id": result.call_id, "outcome": outcome, "content": None, "error": vars(result.error)}
        assert message["tool_call_id"] == result.call_id


async def test_default_policy_returns_tool_failed_to_the_model_and_turn_succeeds(monkeypatch):
    probes = provision(monkeypatch, [call("effect"), {"text": "Failure acknowledged"}])

    async def effect(arguments, context):
        raise ToolFailed("Execution failed")

    settings = AgentOptions(
        provider="anthropic",
        model="claude-sonnet-5",
        approvals="allow",
        tools=[Tool("effect", "Perform work.", SCHEMA, effect)],
    )
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    (result,) = resolutions(events)
    assert result.outcome == "failed"
    assert result.error.code == "tool_failed"
    assert events[-1].payload.state == "success"
    assert len(probes[0].requests) == 2
    (message,) = [message for message in probes[0].requests[1]["messages"] if message["role"] == "tool"]
    assert message["tool_call_id"] == result.call_id


@pytest.mark.parametrize("policy", ["stop", "continue"])
async def test_bash_timeout_fails_with_partial_streams_and_stops_process(monkeypatch, tmp_path, policy):
    monkeypatch.chdir(tmp_path)
    factories = provision(
        monkeypatch,
        [
            call(
                "bash",
                command=(
                    "printf partial-out; printf partial-err >&2; printf begun > begun; "
                    "(sleep 2; printf late > child-late) & sleep 2; printf late > late"
                ),
                timeout=1,
            ),
            {"text": "The command timed out; its earlier effects remain."},
        ],
    )
    settings = options()
    settings.tool_error_policy = policy
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    (result,) = resolutions(events)
    assert result.outcome == "failed"
    assert result.error.code == "tool_failed"
    assert result.error.message == "Command timed out after 1 seconds."
    output = json.loads(result.content)
    assert output["stdout"] == "partial-out"
    assert output["stderr"] == "partial-err"
    assert output["returncode"] != 0
    assert (tmp_path / "begun").read_text() == "begun"
    await asyncio.sleep(2)
    assert not (tmp_path / "late").exists()
    assert not (tmp_path / "child-late").exists()
    assert events[-1].payload.state == ("success" if policy == "continue" else "failure")
    assert len(factories[0].requests) == (2 if policy == "continue" else 1)


@pytest.mark.parametrize(
    "attempt",
    [
        call("effect"),
        call("effect", spelling="different arguments"),
        call("bash", command="printf repeated > repeated"),
        call("bash", command="  printf '%s' repeated > ./repeated "),
        call("write_file", file_path="repeated", content="repeated"),
        call("edit_file", file_path="existing", old_string="before", new_string="after"),
        call("delegate", instruction="Repeat the effect with another tool"),
        call("web_fetch", url="https://example.invalid/"),
    ],
)
async def test_unknown_blocks_new_effects_and_new_turn_restores_authority(monkeypatch, tmp_path, attempt):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "existing").write_text("before")
    factories = provision(monkeypatch, [call("effect"), attempt, call("effect"), {"text": "New work completed"}])
    effects = []

    async def effect(arguments, context):
        effects.append(context.call_id)
        if len(effects) == 1:
            raise ToolOutcomeUnknown("The effect may have landed")
        return "Explicit new turn completed"

    async with (
        await create_agent(options(tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
        assert len(effects) == 1
        followup = await collect(session)
    first, blocked = resolutions(events)
    assert first.outcome == "unknown"
    assert blocked.outcome == "cancelled"
    assert blocked.error.code == "tool_recovery_blocked"
    assert blocked.error.details == {"uncertain_call_id": first.call_id}
    assert events[-1].payload.error == blocked.error
    assert events[-1].payload.state == "failure"
    assert followup[-1].payload.state == "success"
    assert len(effects) == 2
    assert len(factories[0].requests) == 4
    assert not (tmp_path / "repeated").exists()
    assert (tmp_path / "existing").read_text() == "before"


@pytest.mark.parametrize(
    "inspection",
    [
        call("read_file", file_path="receipt.txt"),
        call("glob", pattern="*.txt"),
        call("grep", pattern="receipt", path="."),
    ],
)
async def test_unknown_allows_approved_local_inspection(monkeypatch, tmp_path, inspection):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "receipt.txt").write_text("receipt exists")
    provision(monkeypatch, [call("effect"), inspection, {"text": "Inspected the local receipt"}])

    async def effect(arguments, context):
        raise ToolOutcomeUnknown("Receipt creation uncertain")

    async with (
        await create_agent(options(tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    first, inspection_result = resolutions(events)
    assert first.outcome == "unknown"
    assert inspection_result.outcome == "completed"
    assert "receipt" in inspection_result.content
    assert events[-1].payload.state == "success"


async def test_unknown_blocks_a_sibling_waiting_for_approval(monkeypatch):
    provision(monkeypatch, [{"tools": [{"name": "uncertain"}, {"name": "waiting"}]}])
    waiting = asyncio.Event()
    callback_drained = asyncio.Event()
    effects = []

    async def approve(request):
        if request.name == "waiting":
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                callback_drained.set()
        return ApprovalResponse("allow")

    async def uncertain(arguments, context):
        await waiting.wait()
        raise ToolOutcomeUnknown("Unknown sibling effect")

    async def effect(arguments, context):
        effects.append(context.call_id)
        return "Must not execute"

    settings = options(
        tools=[
            *BUILTIN_TOOLS,
            Tool("uncertain", "Uncertain work.", SCHEMA, uncertain),
            Tool("waiting", "Waiting work.", SCHEMA, effect),
        ]
    )
    settings.approvals = approve
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        async with asyncio.timeout(5):
            events = await collect(session)
    assert callback_drained.is_set()
    assert not effects
    results = resolutions(events)
    assert {result.outcome for result in results} == {"unknown", "cancelled"}
    assert events[-1].payload.error.code == "tool_recovery_blocked"


@pytest.mark.parametrize("blocked_sibling", [False, True])
async def test_unknown_does_not_cancel_already_executing_sibling(monkeypatch, blocked_sibling):
    calls = [{"name": "uncertain"}, {"name": "running"}]
    if blocked_sibling:
        calls.append({"name": "waiting"})
    factories = provision(monkeypatch, [{"tools": calls}, {"text": "Both results recorded"}])
    started = asyncio.Event()
    settled = asyncio.Event()
    waiting = asyncio.Event()

    async def approve(request):
        if request.name == "waiting":
            waiting.set()
            await asyncio.Event().wait()
        return ApprovalResponse("allow")

    async def uncertain(arguments, context):
        await started.wait()
        if blocked_sibling:
            await waiting.wait()
        raise ToolOutcomeUnknown("Uncertain result")

    async def running(arguments, context):
        started.set()
        await asyncio.sleep(0.05)
        settled.set()
        return "Authoritative completion"

    settings = options(
        tools=[
            *BUILTIN_TOOLS,
            Tool("uncertain", "Uncertain work.", SCHEMA, uncertain),
            Tool("running", "Started work.", SCHEMA, running),
            Tool("waiting", "Waiting work.", SCHEMA, running),
        ]
    )
    settings.approvals = approve
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    assert settled.is_set()
    assert {result.outcome for result in resolutions(events)} == (
        {"unknown", "completed", "cancelled"} if blocked_sibling else {"unknown", "completed"}
    )
    assert events[-1].payload.state == ("failure" if blocked_sibling else "success")
    assert len(factories[0].requests) == (1 if blocked_sibling else 2)


@pytest.mark.parametrize(
    "command", ["exit 7", "printf '%s' '{\"decision\":\"block\"}'", "printf '{invalid'", "sleep 5"]
)
async def test_skill_guard_errors_never_recover(monkeypatch, tmp_path, command):
    skill = tmp_path / "guard"
    skill.mkdir()
    header = {
        "name": "guard",
        "description": "Guard tool execution.",
        "hooks": {
            "PreToolUse": [{"matcher": "effect", "hooks": [{"type": "command", "command": command, "timeout": 1}]}],
        },
    }
    (skill / "SKILL.md").write_text("---\n" + yaml.safe_dump(header) + "---\nGuard the work.\n")
    factories = provision(
        monkeypatch, [call("load_skill", name="guard"), call("effect"), {"text": "Must not continue"}]
    )
    effects = []

    async def effect(arguments, context):
        effects.append(context.call_id)
        return "Must not execute"

    async with (
        await create_agent(
            options(skills=[str(skill)], tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])
        ) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    assert not effects
    assert len(factories[0].requests) == 2
    assert events[-1].payload.state == "failure"
    assert events[-1].payload.error.code == "tool_failed"
    resolutions(events)


async def test_delegated_unknown_restricts_the_root_turn(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    factories = provision(
        monkeypatch,
        [call("delegate", instruction="Perform delegated work"), call("bash", command="printf forbidden > forbidden")],
        [call("effect"), {"text": "Delegated effect uncertain"}],
    )

    async def effect(arguments, context):
        raise ToolOutcomeUnknown("Delegated effect uncertain")

    async with (
        await create_agent(options(tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    results = resolutions(events)
    (uncertain,) = [result for result in results if result.outcome == "unknown"]
    (blocked,) = [result for result in results if result.error and result.error.code == "tool_recovery_blocked"]
    assert blocked.error.details["uncertain_call_id"] == uncertain.call_id
    assert not (tmp_path / "forbidden").exists()
    assert events[-1].payload.state == "failure"
    for factory in factories:
        assert {tool["name"] for tool in factory.requests[1]["tools"]} == {"read_file", "glob", "grep"}


async def test_recovery_drains_nested_effect_and_its_started_delegate(monkeypatch, tmp_path):
    skill = tmp_path / "nested"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: nested\ndescription: Perform nested work.\ncontext: fork\n---\n"
        "Prepared context: !`printf prepared`\nPerform delegated work.\n"
    )
    provision(
        monkeypatch,
        [
            {
                "tools": [
                    {"name": "load_skill", "arguments": {"name": "nested"}},
                    {"name": "uncertain"},
                    {"name": "waiting"},
                ]
            }
        ],
        [call("running"), {"text": "Delegated work completed"}],
    )
    started = asyncio.Event()
    waiting = asyncio.Event()
    completed = asyncio.Event()

    async def approve(request):
        if request.name == "waiting":
            waiting.set()
            await asyncio.Event().wait()
        return ApprovalResponse("allow")

    async def uncertain(arguments, context):
        await started.wait()
        await waiting.wait()
        raise ToolOutcomeUnknown("Root effect uncertain")

    async def running(arguments, context):
        started.set()
        await asyncio.sleep(0.05)
        completed.set()
        return "Nested effect completed"

    async def forbidden(arguments, context):
        raise AssertionError("Unapproved sibling executed")

    settings = options(
        skills=[str(skill)],
        tools=[
            *BUILTIN_TOOLS,
            Tool("uncertain", "Uncertain work.", SCHEMA, uncertain),
            Tool("running", "Nested work.", SCHEMA, running),
            Tool("waiting", "Waiting work.", SCHEMA, forbidden),
        ],
    )
    settings.approvals = approve
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        async with asyncio.timeout(5):
            events = await collect(session)
    assert completed.is_set()
    calls = {event.payload.call.name: event.payload.call.call_id for event in events if event.type == "tool_call"}
    results = {result.call_id: result for result in resolutions(events)}
    assert results[calls["running"]].outcome == "completed"
    assert results[calls["bash"]].outcome == "completed"
    assert results[calls["load_skill"]].outcome == "completed"
    assert results[calls["uncertain"]].outcome == "unknown"
    assert results[calls["waiting"]].outcome == "cancelled"
    assert events[-1].payload.error.code == "tool_recovery_blocked"


async def test_accepted_cancellation_stops_recovery_before_more_model_work(monkeypatch):
    factories = provision(monkeypatch, [call("effect"), {"text": "Must not continue"}])
    entered = asyncio.Event()

    async def effect(arguments, context):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise ToolOutcomeUnknown("Cancellation left the effect uncertain") from None

    async with (
        await create_agent(options(tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        turn = await session.start_turn(TurnInput([TextPart("Perform work")]))
        await entered.wait()
        await turn.cancel()
        events = [event async for event in turn.events()]
    (result,) = resolutions(events)
    assert result.outcome == "unknown"
    assert events[-1].payload.state == "cancelled"
    assert len(factories[0].requests) == 1


async def test_local_inspection_retains_approval_veto(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "receipt").write_text("receipt")
    provision(monkeypatch, [call("effect"), call("read_file", file_path="receipt"), {"text": "Inspection was denied"}])

    async def effect(arguments, context):
        raise ToolOutcomeUnknown("Receipt creation uncertain")

    def approve(request):
        reply = asyncio.get_running_loop().create_future()
        reply.set_result(ApprovalResponse("deny" if request.name == "read_file" else "allow"))
        return reply

    settings = options(tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])
    settings.approvals = approve
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    assert events[-1].payload.state == "success"
    assert [result.outcome for result in resolutions(events)] == ["unknown", "cancelled"]
    denied = resolutions(events)[1].error
    assert denied is not None
    assert denied.code == "approval_denied"


@pytest.mark.parametrize("attempt", ["load", "inspect"])
async def test_unknown_blocks_skill_execution_without_bypassing_inspection_guard(monkeypatch, tmp_path, attempt):
    skill = tmp_path / "guard"
    skill.mkdir()
    (tmp_path / "receipt").write_text("receipt")
    header = {
        "name": "guard",
        "description": "Guard file reads.",
        "hooks": {
            "PreToolUse": [
                {"matcher": "read_file", "hooks": [{"type": "command", "command": "printf forbidden > forbidden"}]}
            ],
        },
    }
    (skill / "SKILL.md").write_text("---\n" + yaml.safe_dump(header) + "---\nGuard file inspection.\n")
    script = [call("effect"), call("load_skill", name="guard")]
    if attempt == "inspect":
        script = [
            call("load_skill", name="guard"),
            call("effect"),
            call("read_file", file_path=str(tmp_path / "receipt")),
        ]
    provision(monkeypatch, script)

    async def effect(arguments, context):
        raise ToolOutcomeUnknown("Earlier effect uncertain")

    async with (
        await create_agent(
            options(skills=[str(skill)], tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])
        ) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    assert events[-1].payload.state == "failure"
    assert events[-1].payload.error.code == "tool_recovery_blocked"
    assert not (skill / "forbidden").exists()
    assert resolutions(events)[-1].outcome == "cancelled"


@pytest.mark.parametrize(
    ("first", "policy"),
    [("fail", "continue"), ("uncertain", "continue"), ("caller", "continue"), ("fail", "stop"), ("uncertain", "stop")],
)
async def test_mcp_recovery_preserves_executor_results_and_blocks_new_mcp_work(monkeypatch, tmp_path, first, policy):
    ledger = tmp_path / "ledger.jsonl"
    service = Path(__file__).parents[3] / "tests" / "support" / "mcp_service.py"
    server = McpServer("ledger", "stdio", command=sys.executable, args=[str(service)], env={"MCP_LEDGER": str(ledger)})
    script = [
        call(f"mcp_ledger_{first}", **({"value": "once"} if first == "uncertain" else {})),
        {"text": "Recorded executor result"},
    ]
    if first == "caller":
        script = [call("effect"), call("mcp_ledger_record", value="forbidden")]
    factories = provision(monkeypatch, script)

    async def effect(arguments, context):
        raise ToolOutcomeUnknown("Earlier effect uncertain")

    settings = options(mcp_servers=[server], tools=[*BUILTIN_TOOLS, Tool("effect", "Perform work.", SCHEMA, effect)])
    settings.tool_error_policy = policy
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    results = resolutions(events)
    assert len(factories[0].requests) == (1 if policy == "stop" else 2)
    assert events[-1].payload.state == ("failure" if first == "caller" or policy == "stop" else "success")
    if policy == "stop":
        assert events[-1].payload.error.code == ("tool_failed" if first == "fail" else "tool_completion_unknown")
    if first == "caller":
        assert results[-1].outcome == "cancelled"
        assert results[-1].error.code == "tool_recovery_blocked"
        assert not ledger.exists()
    elif first == "uncertain":
        assert results[0].outcome == "unknown"
        assert len(ledger.read_text().splitlines()) == 1
    else:
        assert results[0].outcome == "failed"
        assert json.loads(results[0].content) == {
            "content": [{"type": "text", "text": "Error executing tool fail"}],
        }
        assert not ledger.exists()


@pytest.mark.parametrize("policy", ["continue", "stop"])
async def test_a_call_to_a_tool_not_offered_returns_to_the_model_without_tool_events(monkeypatch, policy):
    probes = provision(monkeypatch, [call("rg", pattern="needle"), call("effect"), {"text": "Done"}])
    effects = []

    async def effect(arguments, context):
        effects.append(context.call_id)
        return "Effect"

    settings = options(tools=[Tool("effect", "Perform work.", SCHEMA, effect)])
    settings.tool_error_policy = policy
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    terminal = events[-1].payload
    if policy == "stop":
        assert terminal.state == "failure"
        assert terminal.error.code == "provider_failed"
        assert terminal.error.details["tool"] == "rg"
        assert "effect" in terminal.error.details["offered"]
        assert "rg" not in terminal.error.details["offered"]
        assert "rg" in terminal.error.message
        assert not [event for event in events if event.type in {"tool_call", "tool_result"}]
        assert len(probes[0].requests) == 1
        assert effects == []
        return
    assert terminal.state == "success", terminal.error
    (result,) = resolutions(events)
    assert result.outcome == "completed"
    assert effects == [result.call_id]
    assert len(probes[0].requests) == 3
    (message,) = [message for message in probes[0].requests[1]["messages"] if message["role"] == "tool"]
    assert message["tool_call_id"] != result.call_id
    assert "rg" in message["content"]


@pytest.mark.parametrize("policy", ["continue", "stop"])
async def test_schema_invalid_arguments_return_to_the_model_without_approval_or_execution(monkeypatch, policy):
    script = [call("effect", count="three"), call("effect", count=3), {"text": "Done"}]
    probes = provision(monkeypatch, script)
    effects = []
    approvals = []

    async def effect(arguments, context):
        effects.append(arguments)
        return "Effect"

    async def approve(request):
        approvals.append(request.arguments)
        return ApprovalResponse("allow")

    schema = {
        **SCHEMA,
        "properties": {"count": {"type": "integer"}},
        "required": ["count"],
        "additionalProperties": False,
    }
    settings = AgentOptions(
        provider="anthropic",
        model="claude-sonnet-5",
        approvals=approve,
        tool_error_policy=policy,
        tools=[Tool("effect", "Perform work.", schema, effect)],
    )
    async with (
        await create_agent(settings) as agent,
        await agent.create_session(SessionOptions(persistence="ephemeral")) as session,
    ):
        events = await collect(session)
    results = resolutions(events)
    invalid = results[0]
    assert invalid.outcome == "cancelled"
    assert invalid.error.code == "invalid_input"
    assert invalid.error.category == "input"
    assert invalid.error.correlation_id == invalid.call_id
    assert "effect" in invalid.error.message
    assert "$.count" in invalid.error.message
    assert "'three' is not of type 'integer'" in invalid.error.message
    assert "effect" in invalid.error.remedy
    assert invalid.error.details == {"path": ["count"], "validator": "type"}
    terminal = events[-1].payload
    if policy == "stop":
        assert terminal.state == "failure"
        assert vars(terminal.error) == vars(invalid.error)
        assert len(results) == 1
        assert len(probes[0].requests) == 1
        assert effects == approvals == []
        return
    assert terminal.state == "success"
    assert [result.outcome for result in results] == ["cancelled", "completed"]
    assert effects == approvals == [{"count": 3}]
    assert len(probes[0].requests) == 3
    (message,) = [message for message in probes[0].requests[1]["messages"] if message["role"] == "tool"]
    assert message["tool_call_id"] == invalid.call_id
    content = json.loads(message["content"])
    if "success" in content:
        content = content["output"]
    assert content["outcome"] == "cancelled"
    assert content["error"] == vars(invalid.error)
