# Tools

The model decides when a tool should run. The agent invokes it. Every tool has exactly one
**executor**, the party that performs the effect and reports what happened.

```
built-in   the agent executes, beneath this interface
caller     your process executes, in your own code
mcp        a configured MCP server executes, in a third process
```

All three reach the model as one flat set, and every tool event names its source. Source
determines executor, so reading a `tool_call` tells you where the effect will land before
it lands.

Your code is never executed anywhere but your process, and no effect happens without a
preceding `tool_call` naming its source. The rules below apply to every executor.

## Resolved identity

An engine-authored owned extension, `com.microsoft.amplifier.tool`, may accompany
`ToolCall` and its corresponding `ApprovalRequest`:

```json
{"version": 1, "kind": "builtin", "name": "write_file"}
{"version": 1, "kind": "mcp", "server": "configured-server", "name": "original.tool"}
```

The engine derives it from the resolved registered executor. For MCP, `server` is the
configured server name and `name` is the original catalog name, before presentation-name
flattening. Caller tools and unresolved identities omit it. Arguments, titles, caller
`safety` claims and reusable-approval keys cannot author or override this field. The
paired call and request carry separate copies of the same identity. Identity identifies
the executor; it grants no permission and does not attest remote account ownership or
an effect's outcome. Bindings, HTTP events and saved tool activity preserve the owned
field. Older history may lack it; consumers must not reconstruct it from a name.

## Declaring a tool

```
name          stable, unique within the agent
description   what it does, for the model
input_schema  JSON Schema, carrying $schema
safety        optional, descriptive
handler       your function, returning text or a list of text and image parts
```

Caller tool names contain 1 to 64 letters, digits, underscores, or hyphens. Names must be
unique across caller, built-in, and MCP tools. Duplicate names, a caller declaration
without a handler, or a string that is not a built-in name are refused at construction.

`safety` is descriptive metadata. It does not decide anything by itself. Authority over
effects lives in [approvals](approvals.md).

## Built-in tools and skills

The agent supplies filesystem, shell, search, web, and delegation tools:

```text
read_file   write_file   edit_file   apply_patch   glob
grep        bash         web_fetch   web_search    delegate
```

`edit_file` replaces exact strings; `apply_patch` applies one patch that can edit, add,
delete, and rename several files. When both are in the set, each model request offers
one: `apply_patch` when the model id contains `gpt-` and contains neither `gpt-4` nor
`oss`, otherwise `edit_file`. The choice follows the model of each request, so it
changes with [`set_model`](sessions.md#switching-models) and in delegated work.

`tools` is the whole set. Absent, it is every built-in; given, it is exactly its
entries: caller declarations and built-in names, so `[]` is no tools and
`[*BUILTIN_TOOLS, mine]` is every built-in plus yours. A caller tool may take the name
of a built-in that is not in the set. Skills whose commands run automatically need
`"bash"` in the set. Built-ins run with the host process's permissions. Use an
approval handler to decide which requested effects may run.

Relative filesystem paths and shell commands use the agent's
[working directory](agents.md#working-directory). Shell commands use the agent's
[environment](agents.md#environment) and complete when the shell exits, even if a
process they started in the background still holds their output open; output written
after the shell exits is discarded. Timeouts run from 1 to 3,600 seconds, defaulting to
30. A timeout stops the command's process tree and reports `failed` with the output
captured so far. `run_in_background` starts a detached process and returns its PID at
once; background processes outlive the agent. Approval also applies to tools requested
by a delegated task.

Built-ins also bound their own output: `bash` keeps 100,000 bytes, `read_file` reads
at most 2,000 lines per call, `grep` returns at most 500 entries, and `web_fetch` at
most 200 KiB. A larger `limit` or `head_limit` argument is read as these.

`read_file` returns a PNG, JPEG, GIF, or WebP file, recognized by its contents, as one
image part. It reaches the model, or fails `image_unsupported`, exactly as an image in a
caller tool's result does; see [exactly one resolution](#exactly-one-resolution). An
image that does not decode, an image read with `offset` or `limit`, and any image read
on Windows fail the call with a message naming the reason.

`web_fetch` reaches only public addresses. It refuses loopback, private, link-local, and
other non-public destinations, whether named directly, through DNS, or by a redirect.

`delegate` accepts an instruction and optional model or `model_role`, plus an optional
list of inherited tool names. `general` keeps the current model; `economy` chooses
within a verified price ordering and keeps the current model when no comparison is
available. A named model and a role cannot be combined. Delegated work, forked skills
included, never gets `delegate`, even when `tools` names it.

A `functions.` prefix on a name in `tools` is ignored, and a name outside the current tool set fails the call with the
available names. Up to 4 delegations, forked skills included, run at the same time; more wait for a free slot.

`skills` adds the `load_skill` tool, named agents, and approved command hooks. See
[skills](skills.md). With [smart tools](smart-tools.md) on, the default, `load_skill` is
present even when `skills` is empty.

## A call

```
call { call_id, name, source, arguments, deadline? }
```

`arguments` arrive decoded, as strict JSON, never as a JSON-encoded string.
Your handler also receives the correlated `call_id` and optional deadline. Deadlines
are absolute UTC times; an absent deadline does not imply a binding-level timeout.

Arguments that do not match the tool's `input_schema` never reach approval or your handler.
The `tool_call` is emitted, then a `tool_result` with outcome `cancelled` and error code
`invalid_input`, whose message names the tool, the failing JSON path such as `$.items[2]`,
and what the schema expected. Under the default `tool_error_policy` of `"continue"`, the
model receives that result and can correct its call in the same turn. Under `"stop"`, the
turn ends as `failure` with the same error.

A call to a tool the request did not offer has no source and never runs, so it emits no
tool events. Under `"continue"`, the model receives a result saying the tool was not found
and can choose an offered tool in the same turn. Under `"stop"`, the turn ends as `failure`
with `provider_failed`, whose details name the requested `tool` and the `offered` tools.

## Exactly one resolution

```
resolution { call_id, outcome, content?, error?, truncated?, original_bytes? }

completed   it ran and produced a result
failed      it ran and failed
cancelled   it did not run to completion
unknown     the executor cannot say whether the effect happened
```

A resolution arriving after the call is settled is ignored.

A handler returns a string, or a list of text and image parts as defined in
[turns](turns.md#input). The image parts reach the model with the text. A malformed
part fails `tool_result_invalid`. In the resolution's `content`, and so in every event,
each image is one line naming its media type and decoded size; its bytes never appear:

```text
[image: image/png, 9584 bytes]
```

When the selected model or provider cannot accept images in tool results, the turn
fails `image_unsupported` in `terminal`; see [providers](../providers.md#images). The
conversation then keeps the result's text with the one-line description in place of
each image, so later turns in the session are not refused for it.

The text of a completed result is capped at `AgentOptions.tool_result_max_bytes`
(131072 by default; `None` in Python or `null` in TypeScript for no cap), whatever its
executor. Image parts pass whole and do not count toward the cap. The kept content ends
with one line such as `...[tool output reached limit: kept 131072 of 41841565 bytes]`,
and the resolution carries `truncated` and `original_bytes`. The bytes beyond the cap
reach no event, transcript, or model.

```
tool_callback_failed      the executor could not be reached, or died with no result
tool_result_invalid       malformed result, wrong call_id, or a second resolution
tool_failed               the executor reported that the tool failed
tool_completion_unknown   the executor cannot say whether the effect happened
```

## Recovering within a turn

By default, the model receives ordinary `tool_failed` and `tool_completion_unknown`
results, and `invalid_input` for arguments that do not match the tool's schema, and
continues the same turn, so it can correct the call, try another way, or explain what
went wrong. The other errors end the turn as `failure`. Set
`AgentOptions.tool_error_policy="stop"` in Python or `toolErrorPolicy: "stop"` in
TypeScript to end the turn on every error above and on `invalid_input` arguments,
except `tool_completion_unknown` when cancellation was already accepted.

A nonzero shell exit or a timeout remains `failed`; a cancelled shell command remains
`unknown`. Captured stdout and stderr accompany the error, including output captured
before timeout.
A successful final answer does not turn those tool results into successes.

After an unknown outcome, only model responses and built-in local inspection tools
(`read_file`, `glob`, `grep`) may start during that turn. New shell, write, caller,
MCP, delegated, and skill effects are blocked, including calls waiting for approval.
Already executing effects drain. Attempting a blocked effect produces a `cancelled`
tool result and terminal `tool_recovery_blocked`, referencing the uncertain call.
Inspect actual effects before requesting further work in a new turn.

Invalid results, unreachable executors, cancellation, and skill guard failure remain
terminal. A denied approval returns to the model under either policy, and other
[approval outcomes](approvals.md#when-the-answer-is-not-allow) end the turn. Inspection
still requires approval and passes skill guards. Recovery and approval policy are
independent; neither automatically retries an uncertain effect.

## Uncertainty is passed through

An uncertain outcome stays uncertain. An effect that may already have landed is never
retried, and never described as rolled back.

## MCP servers

```
mcp_servers: [
  { name, transport: "stdio", command, args?, env? }
  { name, transport: "http",  url, headers? }
]
```

An MCP server runs in its own process and executes its own tools. Its tools carry source
`mcp` and are subject to everything above.

MCP tool names use `mcp_<server>_<tool>`. A server-declared execution error follows
the configured tool error policy. Losing the connection after dispatch produces an
unknown outcome and never replays the call.
Text and structured MCP results are preserved in the tool result's text representation.
MCP image content becomes image parts.

Servers connect and expose their tools during agent construction. A connection that
fails, or is not ready within 30 seconds, prevents construction with
`engine_unavailable`. `stdio` commands must be executable on the agent's host. They
start in the agent's [working directory](agents.md#working-directory), and `env`
extends the agent's [environment](agents.md#environment). HTTP transport uses a
Streamable HTTP MCP endpoint and optional authentication headers.
