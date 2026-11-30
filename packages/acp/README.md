# Amplifier Agent ACP face

The Amplifier Agent Python binding over the [Agent Client Protocol](https://agentclientprotocol.com), for editors that
start their agent as a subprocess. The `amplifier-agent-acp` executable takes no arguments, speaks ACP on
stdin and stdout, and reads its settings from the host configuration in its environment.

Follow the [installation guide](https://github.com/microsoft/amplifier-agent/blob/main/docs/install.md#acp-face). To
run it from an editor without installing it first, configure the editor to start:

```bash
uvx --from "git+https://github.com/microsoft/amplifier-agent@v0.30.2#subdirectory=packages/acp" amplifier-agent-acp
```

with this environment:

```bash
AMPLIFIER_AGENT_PROVIDER=anthropic
AMPLIFIER_AGENT_MODEL=claude-sonnet-5-5
ANTHROPIC_API_KEY="..."
```

With protocol v1, each ACP session gets its own durable session, working in the session's `cwd`. The session's approvals picker, `ask`,
`allow-reads` (the default), or `allow-all`, decides which tool calls run without asking; under `allow-reads`, reads and
searches inside the session's directories run and every other call is put to the editor as a permission request.
`AMPLIFIER_AGENT_APPROVALS=allow` or `deny` answers them all without asking. Results carry a diff for each file a
built-in tool changed. See the
[ACP quickstart](https://github.com/microsoft/amplifier-agent/blob/main/docs/acp/quickstart.md) for editor setup and
[ACP limits](https://github.com/microsoft/amplifier-agent/blob/main/docs/acp/limits.md) for what the face cannot carry.

Tool announcements and permission requests carry matching resolved tool identities.
The capability explicitly declares direct tool arguments; see the
[ACP reference](https://github.com/microsoft/amplifier-agent/blob/main/docs/acp/reference.md#tool-calls).

## Experimental v2 sessions

ACP uses a private binding hook for experimental steering, not a public Python `Turn` operation. Check the
`protocolVersion` in the `initialize` result: a binding without the hook selects v1. On v2, `session/prompt` returns a `messageId`
when input is inserted, not when work finishes. Match that ID to the `user_message` update; wait for
`state_update` with `state: "idle"` and inspect `stopReason` for the outcome. Another prompt during work
steers the active turn. Retry the same submission with the same `idempotencyKey` to avoid inserting it twice.
`session/cancel` stops active work and drops pending insertions; it does not retract acknowledged messages.

By default v2 sessions are ephemeral. `session/list` and `session/resume` address sessions open on this connection.
Resume with `replayFrom: {"type":"start"}` for retained messages followed by a state snapshot. Closing the
session discards its history and retry keys. V2 accepts text and resource links; it does not advertise v1's
model picker, MCP transports, additional directories, or image support.

For durable sessions, send `_meta: {"com.microsoft.amplifier.durable-sessions": true}` on `initialize`
and check for the same flag in the v2 result. Use `session/new` with `cwd`, optional `additionalDirectories`
and stdio or HTTP `mcpServers`. After reconnecting, negotiate again and call `session/resume` with the
stored `sessionId`, `cwd` and workspace options. Add `replayFrom: {"type":"start"}` to rebuild the transcript
from stored turns. `session/list` with `cwd` lists durable sessions in that directory. Closing releases the
handle. A retry in the same durable session returns the original message ID, even after reconnecting.
If the engine did not commit a turn, replay includes its acknowledged user messages with
`_meta["com.microsoft.amplifier.interrupted"]: true`, not its unfinished output or tool activity.
Cancelling a steering request before insertion releases its key for retry.
If the face stopped between reserving a key and recording acceptance, it reports an unknown outcome
instead of running the prompt again. Inspect the transcript and any tool effects before using a new key.
Sessions created with older versions have no saved keys for submissions made before this feature.

New and resumed sessions return `configOptions`. Use each option's `configId` and selected `value` with
`session/set_config_option`; listen for `config_option_update` after model discovery. Permission requests
include the same call in `subject.toolCall` and `toolCall`. If an inserted prompt fails, its terminal idle
update carries `stopReason: "error"` and `error: {code, message, data}`. `code` is numeric; `data.code`
identifies the binding failure, alongside `data.category` and `data.retryable`.
