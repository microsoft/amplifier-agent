# Changelog

## Unreleased

### Fixed

- Session storage, `resume_session`, `delete_session`, and ACP `session/load`, `session/resume`, and `session/delete`
  now validate caller-supplied `session_id` values against `[a-z0-9][a-z0-9-]{7,63}` (failing `session_id_invalid` /
  ACP `-32602`) and enforce resolved-path containment and symlink rejection on session and lock directories, preventing
  path traversal across project stores.

## 0.31.3 (2026-12-14)

### Changed

- `gemini` reads each model's limits from the endpoint's model list, after the Gemini provider module moved to API
  discovery. A `GOOGLE_GEMINI_BASE_URL` endpoint that does not serve the list fails every turn with `provider_failed`.
  See [endpoints](docs/providers.md#endpoints-and-accounts).

### Added

- Support for `gpt-6.3-astra` with the `openai` and `openai-chatgpt` providers, and with `azure-openai` for a deployment
  named `gpt-6.3-astra`.

### Fixed

- `openai-chatgpt` no longer lists reasoning effort `none` for models that do not take it, and naming it fails
  `selector_rejected` before the turn starts instead of failing in the provider.
- Tool calls on MCP servers work again with the current MCP module. Every call failed `tool_callback_failed`.
- The first request of a `gemini` session is sized to the model's context window again. With the current Gemini
  provider module it was compacted to a 200,000-token default.
- `gemini` retries a rate limit or a server error before any output streams, as the other providers do. See
  [errors](docs/concepts/errors.md).

## 0.31.2 (2026-12-08)

### Fixed

- `gemini` sessions accept images on `gemini-4-neon`, and images in tool results on `gemini-4-carbon`. See
  [images](docs/providers.md#images).
- Switching a session from `gemini` to `anthropic` no longer fails the next turn with `provider_failed`.
- `github-copilot` agents start again after the Copilot provider module moved to `microsoft-copilot-sdk` 2. The
  TypeScript package no longer bundles the Copilot runtime: the first `github-copilot` agent downloads it.

## 0.31.1 (2026-12-07)

### Changed

- `anthropic` models with a 1M context window, except `claude-haiku-5-5`, get a 500,000-token context budget. See
  [context budget](docs/providers.md#context-budget).

### Fixed

- `read_file` returns PNG, JPEG, GIF, and WebP files to the model as images.
- `gemini` sessions accept images on `gemini-4-carbon`, `gemini-4-argon`, `gemini-4-hydrogen`, `gemini-3.8-flash`, and
  the other models the Gemini provider module lists for image input. `gemini-4-hydrogen` and `gemini-3.8-flash` also
  accept images in tool results. See [images](docs/providers.md#images).

## 0.31.0 (2026-11-30)

### Breaking

- New `openai` sessions default to `gpt-6.2-sol` instead of `gpt-6.1-sol`. Explicit and resumed selections keep their
  model. To keep the old default, set `model` to `gpt-6.1-sol`. See [configuration](docs/configuration.md).
- `openai` and `azure-openai` list and accept only the reasoning efforts the provider allows for each model. An effort
  listed before may now fail `selector_rejected`. `openai-chatgpt` keeps its own checks.
- OpenAI images need a known image model on the standard `https://api.openai.com/v1` endpoint. Elsewhere, a turn with
  images fails `image_unsupported` instead of sending the model a text notice. See [providers](docs/providers.md).
- A call to a tool the request did not offer no longer ends the turn. Under the default `tool_error_policy` of
  `"continue"`, the model receives a "not found" result and the turn continues, with no tool events for the call. Under
  `"stop"`, the turn ends `provider_failed` as before, and its details list the `offered` tools. See
  [tools](docs/concepts/tools.md).

### Fixed

- Start agents with `amplifier-module-tool-bash` at `bf36c12` or later, which failed with "The installed execution
  dependencies could not be initialized." On Windows, a command's time limit or cancellation now ends every process
  it started.
- Fail a turn with images on an Ollama model that does not report `vision` with `image_unsupported`, instead of sending
  the model a text notice.

## 0.30.2 (2026-11-18)

### Fixed

- The model receives each tool's result again with `amplifier-module-loop-streaming` at `f920750` or later. That loop
  reads any `result` a `tool:post` hook sets, `None` included, as the text the model reads, and the engine's hook
  cleared it to undo capture redaction, so every tool result reached the model as `null`. The hook now sets the tool's
  actual result text, which every loop revision reads the same way.

## 0.30.1 (2026-11-17)

### Fixed

- ACP tool announcements and permission requests carry the same engine-authored
  built-in or MCP identity, title and arguments. The advertised profile explicitly
  identifies direct tool arguments, so clients can verify the selected executor
  without parsing tool names or trusting model-supplied claims. Mismatched requests
  are cancelled before asking the client. Existing approval choices and restrictions
  remain unchanged. See [the ACP reference](docs/acp/reference.md#tool-calls).

- The observation capture records each turn's input as the `prompt` of its `prompt:submit` and `execution:start`
  events, with each image as a line naming its media type and size. It previously recorded an internal identifier, so
  Context Intelligence could not show or search what was asked.

## 0.30.0 (2026-11-17)

### Added

- Engine-owned MCP calls can carry `reusable_approval` evidence for the exact tool,
  schema, arguments, configured connection authority, environment and workspace.
  Stdio rechecks the current invocation at SDK admission; HTTP also rechecks before
  its final checked send. Calls never reconnect under an existing approval.
  Unsupported bindings retain ordinary Once/Deny requests. Instance remains the
  single owner of remembered rules. See [approvals](docs/concepts/approvals.md).

## 0.29.0 (2026-11-17)

### Added

- Approval requests for built-in Bash carry an optional `reusable_approval` record, in Python, TypeScript, and HTTP,
  with an engine-authored key a caller can use to remember its decisions across sessions. The key covers the command,
  timeout, execution mode, standard input, resolved shell, working directory, and configuration. It omits the
  environment and the tool registry, so it stays the same across launches and engine releases. Just before Bash starts,
  the engine rechecks the whole invocation, including the environment, and refuses it without running if anything
  changed. Each allow still authorizes only the current request. Caller tools, skill guard commands, and MCP calls carry
  no record. See [approvals](docs/concepts/approvals.md).
- The ACP face accepts an Instance-owned approval policy negotiated on `initialize`. With it, the face keeps no session
  rules, offers only Allow and Deny, and forwards the record in `toolCall._meta`. Static Allow and Deny and the native
  approval modes keep their behavior, and clients that do not negotiate see no change. See
  [the ACP reference](docs/acp/reference.md#instance-owned-policy).

## 0.28.0 (2026-11-16)

### Added

- Smart tools, on by default: every agent has the `amplifier-smart-tools` skill beside its own skills, and its system
  prompt describes smart tools, also when `instructions` is set. A caller skill named `amplifier-smart-tools` takes the
  default's place. The engine bundles the skill and refreshes it from `microsoft/amplifier-smart-tools` in the
  background, at most once a day, under the sessions directory. Turn it off with `smart_tools=False`
  (`smartTools: false` in TypeScript), `AMPLIFIER_AGENT_SMART_TOOLS=false`, or `"smart_tools": false` in the host
  configuration file. The HTTP face counts the skill as a tool, so an agent with `tools=[]` and no approval policy needs
  smart tools turned off.

## 0.27.0 (2026-11-16)

### Changed

- The engine accepts any `amplifier-core` 2.x from 2.0.1, and its Amplifier modules and providers follow the default
  branch of their repositories instead of fixed commits.
- The ACP face requires `agent-client-protocol` 1.x from 1.0.0 instead of 1.0.0rc3.
- The engine accepts `jsonschema` 4.x from 4.20.0. The HTTP face accepts `starlette` 1.x from 1.0.0 and `uvicorn` 0.x
  from 0.31.1.
- `economy` delegation from `claude-opus-5` or `claude-sonnet-5` chooses `claude-sonnet-5-5`, which the Anthropic
  provider prices at or below `claude-sonnet-5` in every dimension.
- `gpt-5.4` and `gpt-5.5` cost more above 272K input tokens, so delegation no longer orders them by price:
  `economy` keeps the current model, and naming one under the other is refused with `selector_rejected`.
- `web_fetch` refuses loopback, private, link-local, and other non-public destinations, including through DNS and
  redirects. See [tools](docs/concepts/tools.md).

### Fixed

- Model discovery reports no reasoning efforts, instead of unknown support, for GitHub Copilot models without thinking.
- Model discovery reports the input window of OpenAI models whose input cap is below their total context.
- A transient provider failure after output began ends the turn with `provider_failed` and `retryable: true` for every
  provider, including providers that stop their own retries once output has streamed.

## 0.26.2 (2026-11-07)

### Fixed

- Compact long text-block user messages in request views, including resumed conversations, while preserving the authoritative transcript and first/latest user requests.
- Preserve model discovery and image admission with canonical provider catalogs, including selected-account isolation and providers with unknown image capabilities.

## 0.26.1 (2026-11-06)

### Fixed

- Preserve provider-owned canonical Responses output and its original role during conversation replay. Provider validation still rejects canonical assistant output attached to an invalid role.

## 0.26.0 (2026-11-06)

### Breaking

- Approval requests no longer time out. They stay open until answered or the turn is cancelled, and the `approval_timeout` error code is removed. See [approvals](docs/concepts/approvals.md).

### Added

- ACP face: `amplifier-agent-acp` runs the agent in editors that speak the Agent Client Protocol. See the [ACP quickstart](docs/acp/quickstart.md).
- `session.history` records each turn's reasoning, output, and tool calls as `TurnRecord.activity`. See [sessions](docs/concepts/sessions.md#what-a-turn-showed).
- Sessions have a `title`, `working_directory`, `created_at`, and `updated_at`. See [sessions](docs/concepts/sessions.md).
- Host configuration sets skills with `skills` or `AMPLIFIER_AGENT_SKILLS`, and an `AGENTS.md` beside the configuration file adds your own instructions to every session. See [configuration](docs/configuration.md#skills).

## 0.25.0 (2026-10-23)

### Breaking

- A denied tool call no longer ends the turn. The tool does not run, the model receives a `cancelled` result with
  `approval_denied` and the response's `reason`, and the turn continues, under either `tool_error_policy`. This holds
  for a handler's `deny` and for the static `"deny"` policy, so a `"deny"` turn that used to end `rejected` can now
  end `success`, and the HTTP face answers it with the model's reply in place of 403. To stop the turn, answer
  `cancel`. A denied skill hook command still ends the turn `rejected`. See [approvals](docs/concepts/approvals.md).
- Tool call arguments that do not match the tool's `input_schema` no longer end the turn. The call emits its
  `tool_call`, never reaches approval or the handler, and resolves `cancelled` with `invalid_input`, whose message
  names the tool, the failing JSON path, and what the schema expected. Under the default `tool_error_policy` of
  `"continue"` the model receives it and can correct the call; under `"stop"` the turn ends `failure` as before. See
  [tools](docs/concepts/tools.md).

### Added

- The TypeScript package runs on macOS 11 or newer on Apple silicon. It carries the macOS arm64 runtime next to the
  Linux x86-64 runtime and loads the one for the host.
- `ApprovalRequest.arguments`, the exact arguments the tool will receive, never truncated or redacted, so an approval
  handler can decide on them without reading the event stream. See [approvals](docs/concepts/approvals.md).

## 0.24.0 (2026-10-22)

### Changed

- With no `provider` configured, the agent uses the first provider with credentials, in the order openai, anthropic,
  gemini, openai-chatgpt, github-copilot, and that provider's default model. With no `model` configured, the model is
  the provider's default. An environment with an Anthropic key and no OpenAI key resolves as before. See
  [configuration](docs/configuration.md).

### Added

- HTTP turns: `POST /v1/amplifier/turns` streams every turn event, `"approvals": "ask"` puts each allowed effect to
  the caller through `POST /v1/amplifier/approvals/{request_id}`, and tool results carry the files they changed. See
  [HTTP turns](docs/http/turns.md).
- HTTP face: select `<provider>/<model>` and `reasoning_effort` per request. `/v1/models` lists every selectable
  model with its limits and reasoning efforts. See [HTTP reference](docs/http/reference.md#request).
- HTTP face: stream reasoning as `reasoning_content`, and report cache writes as
  `prompt_tokens_details.cache_write_tokens`.
- HTTP face: an `Amplifier-Session-Id` header keeps a durable session on the server and continues it from the last user
  message. See [sessions](docs/http/reference.md#sessions).
- A `context_size` [progress](docs/concepts/events.md) event after each primary model request reports the request's
  input tokens and the context budget. The HTTP face carries the last one in `usage` as
  `com.microsoft.amplifier.context`.
- HTTP face: accept `reasoning_content` on assistant messages, so a client can send back what the face returned.

## 0.23.1 (2026-10-19)

### Changed

- Support Python 3.12 through 3.14 (`requires-python = ">=3.12,<3.15"`). Several dependencies have no 3.15 wheels, so
  installs on 3.15 failed without a compiler. Projects that depend on this one should set the same upper bound; see
  [install](docs/install.md#python).

## 0.23.0 (2026-10-13)

### Changed

- Run up to 4 [`delegate`](docs/concepts/tools.md#built-in-tools-and-skills) calls at the same time, forked skills
  included. Reasoning from delegated work now arrives one complete block at a time.
- Accept `functions.`-prefixed tool names in a `delegate` call's `tools`, and report an unknown name as a failed tool
  call that lists the available tools, in place of ending the turn.
- Rework the default system prompt and the `delegate` description: delegate only large, self-contained work or when
  asked, do not cut work short, and check the result against the task's stated requirements before finishing.
- Append the [`AGENTS.md`](docs/concepts/agents.md#agentsmd) files from the repository root to the working directory
  to every session's system prompt, also when `instructions` is set. The default prompt no longer asks the model to
  look for convention files.
- Offer the new built-in [`apply_patch`](docs/concepts/tools.md#built-in-tools-and-skills) tool in place of `edit_file`
  to `gpt` models.
- Delegated work, forked skills included, no longer gets the
  [`delegate`](docs/concepts/tools.md#built-in-tools-and-skills) tool, and runs a forked skill it loads inline, so
  delegation is never nested. A skill agent definition's `agents` field is accepted and has no effect.
- Improve the built-in `bash` tool: longer timeouts, background commands, and fuller guidance for the model.
- Start every session with a default system prompt and environment block when
  [`instructions`](docs/concepts/agents.md#agentoptions) is not set.
- Give `openai` `gpt-6` models a 500,000-token context budget, compacting at 400,000. Requests above OpenAI's
  272,000-token input tier are billed at its long-context rate. See [context budget](docs/providers.md#context-budget).
- Place the compaction notice once, where the view ended when compaction took effect, so later requests extend the
  previous one and keep hitting the provider's prompt cache.
- Retry transient provider failures, such as rate limits, server errors, dropped connections, and timeouts, with
  backoff before any output streams. A failure after output began ends the turn with a retryable
  [`provider_failed`](docs/concepts/errors.md#where-a-failure-shows-up).
- Replay reasoning from earlier turns unchanged until compaction drops it, so the first request of each turn extends
  the previous one and hits the provider's prompt cache. Replayed reasoning now counts toward the compaction estimate.
  See [statelessness](docs/providers.md#statelessness).

## 0.22.0 (2026-10-06)

### Breaking

- Refuse `extra_request_params` entries that set the reasoning effort, such as `reasoning`, `thinking`, or `thinking_config`.
  Remove them and set [`reasoning_effort`](docs/concepts/models.md#reasoning-effort) instead.

### Added

- [`list_providers` and `list_models`](docs/concepts/models.md#discovering-providers-and-models), so an application
  can show each provider's [credential status](docs/providers.md#credential-status) and live model list with no agent.
  The HTTP face serves them under [`/v1/providers`](docs/http/reference.md#providers).
- [`reasoning_effort`](docs/concepts/models.md#reasoning-effort) on agent, session, and turn, from `none` to `max`,
  with `AMPLIFIER_AGENT_REASONING_EFFORT`, `turn_started.reasoning_effort`, and each `list_models`
  record's accepted `reasoning_efforts`.
- [`session.set_model`](docs/concepts/sessions.md#switching-models) (`setModel` in TypeScript) switches a session's
  provider, model, and reasoning effort between turns, keeping the conversation. See
  [switching providers](docs/providers.md#switching-providers).
- `provider`, `model`, and the effective `reasoning_effort` on `SessionRecord`, from `session.info` and `list_sessions`.
- Support for `claude-sonnet-5-5` with the `anthropic` provider.

### Changed

- Default the [model](docs/configuration.md#resolution) to `claude-sonnet-5-5`. Under `claude-opus-5-5`, `economy`
  delegation runs on `claude-sonnet-5-5`.
- Let `anthropic`, `azure-openai`, `chat-completions`, `ollama`, and `github-copilot` requests run without a time limit,
  rather than failing `provider_failed` after 5 to 60 minutes. Cancel the turn to stop a slow request.
- Default the reasoning effort to `"medium"`. Anthropic models that take it now run with adaptive thinking,
  and Gemini 3.x models at thinking level `medium`. OpenAI's own default was already `medium`.
  Name a lower `reasoning_effort` that the model takes to reduce it.
- Treat the agent's `provider`, `model`, and `reasoning_effort` as defaults for new sessions, and honor a
  [model or reasoning effort](docs/concepts/models.md) named for a session or turn even when it is higher, rather than
  failing `selector_rejected`. Internal routing and delegated work still never go above the named model.
- Resume a durable session on its saved provider, model, and reasoning effort rather than the resuming agent's,
  and fork a session onto its current selection.
- Require Starlette 1.3.1 or later in `amplifier-agent-http`.

### Fixed

- Fix a rare segfault when a program exits under CPU load.
- Stop `github-copilot` models from repeating tool calls that already completed.

## 0.21.0 (2026-10-05)

### Breaking

- Replace `storage` and `workspace` with [`sessions_directory`](docs/configuration.md#sessions-directory).
  To keep existing sessions, set it to `<old storage>/workspaces/<old workspace>`.
- Default `tool_error_policy` to `"continue"`. Set `"stop"` for the old behavior.
- Name the observation capture's project after the sessions directory, and drop `"workspace"` from `metadata.json`.

### Added

- [`working_directory`](docs/concepts/agents.md#working-directory), `additional_directories`, and `environment` options,
  so one process can run agents in different folders with different credentials.
- Support for `gpt-6.1-sol` with the `openai` provider.

### Fixed

- Stop running shell commands promptly when a turn is cancelled.

## 0.20.0 (2026-10-02)

### Breaking

- New API for the Python and TypeScript bindings and the HTTP face, aligned with the [contracts](contracts/README.md).
  Nothing from 0.17 carries over. Start from [the docs](docs/index.md).
