# Host Config Contract v1 (FROZEN 2026-10-02)

**Who builds against this:** host authors, the engine, every binding, every face. The
**host** is the application or environment running the agent, as distinct from the
code that calls the binding.

**What it freezes:** a closed schema for the knobs a host may set outside code.
Small, enumerated, and fail-loud, because configuration drift is a contract violation
rather than a warning.

[`agent-interface.v1`](agent-interface.v1.md) section 2 (`AgentOptions`) is the
programmatic path. This contract governs the **ambient** configuration around it,
meaning environment, files, and defaults, and how the two resolve.

## 1. Resolution order

```text
AgentOptions  >  process env (AMPLIFIER_*)  >  host config file  >  engine defaults
```

Resolved once at agent construction, and immutable for the agent's lifetime.

The registered keys are exactly:

```text
provider              a single value, section 2
model                 the default model, section 2
reasoning_effort      the default reasoning effort, section 2
sessions_directory    a path, section 4
approvals             "allow" | "deny", section 5
skills                skill source locations, section 6
smart_tools           a boolean, section 6
extra_request_params  per-provider, settings-only, section 3
context_intelligence  destinations for the observation capture, settings-only, section 4
```

- Booleans parse strictly. `"false"`, `"0"`, and `"no"` are false. Anything else that
  is not a boolean is refused. Ambiguous boolean parsing is a known failure class.
- A key outside that set is refused by name, with the nearest valid key as the remedy.
  The refusal covers host config, not the whole `AMPLIFIER_*` namespace: variables that
  belong to the binding-to-engine seam are not host config and are not read here.
- A key's value is parsed when resolution consults it. A value shadowed by a
  higher-precedence source is not read, and so is not refused.
- A key never silently changes its default within the major version.

## 2. Provider selection

`provider` is a single value. `github-copilot`, the one cross-family aggregator, is
still a single value.
It is available only when its package extra is installed; selecting it without the
extra fails as `engine_unavailable`.

`provider`, `model`, and `reasoning_effort` are the defaults for a new session's
selection, as `agent-interface.v1` section 5 defines.

When no layer sets `provider`, the engine default is the first provider, in this order,
whose credentials are found in the agent's environment and whose package is installed:

```text
openai  >  anthropic  >  gemini  >  openai-chatgpt  >  github-copilot
```

Providers that need a server or a deployment name are never chosen this way. When none
of these has credentials, construction fails `engine_unavailable`, and the remedy names
the credential variables and the `provider` setting. Found credentials are present, not
proven valid: a provider whose key is rejected fails, and the next provider is never
tried in its place.

When no layer sets `model`, the engine default is the chosen provider's default model,
published in the configuration docs. A provider without one, such as a deployment-named
or server-hosted provider, fails construction with `invalid_input` and a remedy to set
`model`. `reasoning_effort` takes the
values and default of that section.

For `openai`, the default model is `gpt-6.2-sol`, whether the provider is configured
explicitly or selected from credentials. Other providers' defaults and the
credential preference order are unchanged. An explicit model is not rewritten,
and a resumed session retains its saved provider, model and reasoning effort
rather than adopting the constructing agent's defaults.

To retain the previous OpenAI default for new sessions, set `model` to
`gpt-6.1-sol` in code, `AMPLIFIER_AGENT_MODEL`, or the host configuration file.
The reasoning default remains `medium`. For a model that takes reasoning effort,
a registered named effort known to be unsupported fails locally with
`selector_rejected` before dispatch; it is never silently lowered. Models that take
no reasoning effort run without one, as `agent-interface.v1` section 5 defines.

```text
reasoning_effort   env AMPLIFIER_AGENT_REASONING_EFFORT, file { "reasoning_effort": "low" }
```

A consulted value parses strictly. Any other value, including case and whitespace
variants, is refused by name.

Everything else about selection and routing lives in `agent-interface.v1` section 5:
internal, downward-only, and never configurable here. No user-facing routing table
exists.

## 3. Provider state posture

Providers are **stateless by default and by contract**: full input per request, server
retention disabled (for example, OpenAI Responses always sends `store: false` and no
`previous_response_id`), and reasoning continuity carried by local replay. Reasoning is
replayed unchanged until compaction removes the messages that carry it.

`extra_request_params`, a per-provider map, is the **settings-only** escape hatch for
deliberate overrides, including an explicit retention opt-in such as
`{ store = true }`.

It never appears on a command line or a face, and nothing in it can change session
semantics. An entry that sets the reasoning effort is refused by name, with
`reasoning_effort` as the remedy. The transcript remains the source of truth.

Request assembly may compact the view sent to the provider once it nears the model's
window: older tool results are truncated, then older messages are dropped, protecting
system content, the first and latest user prompts, and the most recent tool results.
The transcript itself is never compacted. Each tool result entering the transcript is
capped at `tool_result_max_bytes`.

## 4. Sessions directory

`sessions_directory` is the directory an agent keeps its sessions and all other engine
state in. Hosts address that state only through this directory and session ids. A
relative value resolves against the host process's current directory at agent
construction. Agents with the same sessions directory list, resume, and delete the same
sessions, whatever their working directories and whether they run in one process or
several; agents with different ones share nothing.

Absent everywhere, it is computed from the agent's working directory
(`agent-interface.v1` section 2):

```text
~/.amplifier-agent/projects/<slug>/

slug   the absolute working directory with each "/" and "\" replaced by "-" and each
       ":" removed, with a leading "-" added when it does not start with one

/home/me/app          ->  ~/.amplifier-agent/projects/-home-me-app/
C:\projects\web-app   ->  ~/.amplifier-agent/projects/-C-projects-web-app/
```

Durable transcripts persist under it. That is the state the statelessness invariant
(`agent-interface.v1` section 4) relies on.

Durable sessions use the Amplifier session layout:

```text
<sessions_directory>/sessions/<session_id>/
    transcript.jsonl                     the conversation, authoritative
    metadata.json
    context-intelligence/                observation capture
```

The observation capture names the sessions directory's last component as its project.
Hosts and tooling MAY read the layout. Only the engine writes it. Anything else under
the directory, and every migration, is internal.

`context_intelligence` names where the observation capture is forwarded. It is
**settings-only**: no environment form, never on a command line or a face, never in
`AgentOptions`. Absent, the capture stays local. Nothing in it can change session
semantics.

```text
context_intelligence.destinations.<name>  { url, api_key? | auth_mode, auth_resource?, include?, exclude? }
```

The engine reads nothing from any other Amplifier installation's configuration or
environment.

## 5. Approval policy

`approvals` sets the static policy of `agent-interface.v1` section 7 for an agent
constructed without one.

```text
approvals  "allow" | "deny"         env AMPLIFIER_AGENT_APPROVALS, file { "approvals": "allow" }
```

- A consulted value parses strictly. Any other value, including case and whitespace
  variants, is refused by name.
- Any `AgentOptions.approvals`, a handler or a static value, wins. Ambient
  configuration only fills an absent field.
- Absent everywhere, the agent has no approval channel.
- A handler is never ambient configuration, and no face request carries a policy.

## 6. Skills, smart tools, and user instructions

`skills` sets `AgentOptions.skills` (`agent-interface.v1` section 2) for an agent
constructed without it.

```text
skills  [location...]   env AMPLIFIER_AGENT_SKILLS, comma-separated
                        file { "skills": ["./skills", "git+https://host/owner/repository@ref#subdirectory=skills"] }
```

- Locations are those `AgentOptions.skills` takes, and resolve and fail the same way.
  Relative locations resolve against the agent's working directory.
- In the environment, entries are separated by commas and trimmed. An empty entry is
  refused.
- Any `AgentOptions.skills` wins. Ambient configuration only fills an absent field.

`smart_tools` sets `AgentOptions.smart_tools` (`agent-interface.v1` section 2) for an
agent constructed without it.

```text
smart_tools  true | false   env AMPLIFIER_AGENT_SMART_TOOLS, file { "smart_tools": false }
```

- A consulted value parses as a boolean, strictly (section 1). Absent everywhere, it is
  true.
- Any `AgentOptions.smart_tools` wins. Ambient configuration only fills an absent field.
- It is independent of `skills`: setting `skills` at any layer never turns it off.

The user's `AGENTS.md` is the file of that name in the directory of the host
configuration file: `~/.amplifier-agent/`, or the directory of `AMPLIFIER_AGENT_CONFIG`.
Every session's system prompt carries it before the working directory's `AGENTS.md`
files, also when `AgentOptions.instructions` is set. It is read when the session starts
or resumes, and skipped when absent, empty, or unreadable.

## 7. Versioning

`host-config/1`, independent of the other contracts and of releases.

Every change is a dated, owner-ratified amendment in the changelog below.

## Excluded

No promotion path:

- Bundle, module, hook, and orchestrator composition
- Routing configuration
- Modes and recipes. No config key addresses them, ever.
- Per-request configuration on any face
- Approval handlers in ambient configuration

## Backlogged

Candidate clauses. Each names the evidence that promotes it.

- **Smart-tool registry and discovery config.** The separate registry project ships
  and needs host-side wiring.

## Changelog

Dated, owner-ratified amendments only.

- 2026-10-02: v1 FROZEN by owner ratification.
- 2026-10-05: Breaking, amended in place by owner ratification: `storage` and
  `workspace` replaced by `sessions_directory`, its default computed from the agent's
  working directory (section 4).
- 2026-10-05: Versioning, by owner ratification: the additive-only rule is removed.
  Every change is a dated amendment here; a breaking one is also listed under
  **Breaking** in `CHANGELOG.md`.
- 2026-10-06: Additive, by owner ratification: `reasoning_effort` (sections 1 and 2).
- 2026-10-06: Breaking, by owner ratification: an `extra_request_params` entry that sets
  the reasoning effort is refused (section 3).
- 2026-10-06: Behavior change, by owner ratification: `provider`, `model`, and
  `reasoning_effort` are defaults for a new session rather than ceilings (sections 1
  and 2), following the `agent-interface.v1` amendment of the same date.
- 2026-10-12: Behavior change, by owner ratification: reasoning is replayed unchanged
  until compaction removes the messages that carry it, rather than bounded by turn age
  and size, so a request is a prefix of the next (section 3).
- 2026-10-21: Behavior change, by owner ratification: the engine default provider is the
  first provider with credentials in a fixed order, and the default model is that
  provider's default (section 2). An agent whose environment has an Anthropic key and
  no OpenAI key resolves as before.
- 2026-11-06: Additive, by owner ratification: the `skills` key, and the user's
  `AGENTS.md` beside the host configuration file (sections 1 and 6).
- 2026-11-16: Additive, by owner ratification: the `smart_tools` key, true when absent
  (sections 1 and 6), with the `agent-interface.v1` amendment of the same date.
- 2026-11-18: Breaking, amended in place by owner ratification: the implicit `openai`
  model for new sessions changes from `gpt-6.1-sol` to `gpt-6.2-sol` (section 2).
  Explicit models and saved session selections are not rewritten. Pin
  `gpt-6.1-sol` to retain the previous default; an unpinned caller naming an effort
  outside the new model's provider-owned list receives a local `selector_rejected`
  rather than a substituted effort.
- 2026-11-30: Corrective, by owner ratification: section 2 no longer states that
  `gpt-6.2-sol` rejects `high`. Its provider-owned list is `low` through `max`, the
  same as `gpt-6.1-sol`.
