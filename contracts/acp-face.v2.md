# ACP face v2: steering (CANDIDATE)

## Scope

An editor user correcting an agent during a tool call should not have to
cancel the session's foreground work, discard its remaining plan, and start
another turn. The correction belongs to the running conversation. Starting
a second independent turn is not required.

This proposal adopts the [ACP v2 prompt lifecycle](https://agentclientprotocol.com/protocol/v2/prompt-lifecycle)
for connections that negotiate v2. It does not change `acp-face.v1` or the
`busy` result of a second `start_turn`. An implementation must not advertise
protocol version 2 on the strength of steering alone: the other mandatory v2
operations, message shapes, and session lifecycle rules also apply.

## Submission and delivery

- The editor sends `session/prompt` to the target session. Active foreground
  work alone is not an error. When immediate insertion is not possible, held
  submissions retain their receive order and their requests stay pending.
- At insertion the agent returns `messageId` and reports the user message
  with that same ID. Either can reach the editor first. The response means
  insertion, not model consumption and not completion of foreground work.
- For steering, the next model decision in the addressed foreground work
  includes the inserted correction. A model request already in flight is
  not rewritten. If that request would finish the work without considering
  an inserted correction, the agent schedules another decision rather than
  silently discarding the correction. A correction does not itself cancel
  a tool or undo a side effect.
- A correction addressed to a parent remains in the parent's conversation
  while it awaits a child. It is not broadcast to children. When the parent
  makes its next decision it sees both the child result and the correction.
- Cancellation or close drops received but uninserted prompts with `-32800`.
  An inserted prompt still receives its successful response. Foreground
  completion is reported separately by `state_update` with `idle` and the
  stop reason. Retries follow ACP v2's `idempotencyKey` rules.

## Acceptance evidence

Drive the ACP executable over stdio. Hold a tool call open, submit a
correction, release the tool, and check that the next model input contains
the correction exactly once in the same foreground work. Repeat with a
delegated child: the child does not receive the parent's correction; the
parent uses it on return. A real-model evaluation checks the corrected
outcome, not just an acknowledgment on the wire.

Deterministic tests cover ordered submissions, cancellation on either side
of insertion, retry with the same key, and a correction racing the final
model response. A v1 client still sees the existing prompt lifecycle.