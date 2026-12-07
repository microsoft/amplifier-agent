# Maintaining the implementation

The [contracts](../../contracts/README.md) define behavior. Bindings present that
behavior; the engine implements it. The HTTP and ACP faces project the Python binding.

## Source layout

```text
pyproject.toml, uv.lock                     development workspace and shared tool configuration
packages/python/                            amplifier-agent SDK distribution
  src/amplifier_agent/                      public records, handles, and private engine adapter
packages/engine/                            amplifier-agent-engine distribution
  src/amplifier_agent_engine/               private values, execution policy, and process runtime
packages/http/                              amplifier-agent-http service distribution
  src/amplifier_agent_http/                 HTTP settings, routes, and Python binding projection
packages/acp/                               amplifier-agent-acp service distribution
  src/amplifier_agent_acp/                  ACP methods and Python binding projection
packages/typescript/                        independent npm binding and bundled engine executable
tests/, packages/*/test*/                   tests, laid out in checks.md
evaluations/                                real tasks with real models, in containers
scripts/                                    local checks and package/runtime builds
skills/                                     coding-agent skill for integrating the library
.agents/skills/                             agent workflows for features and bug fixes
.github/workflows/                          automated checks using the local commands
```

Each Python package has its own `pyproject.toml`, import namespace, dependencies,
source distribution, and wheel. The repository's root `pyproject.toml` is a uv
workspace and development-tool configuration; it produces no distribution.

`packages/python/` owns the public Python records and handles. Its private adapter
converts inputs, results, events, errors, and caller callbacks at the engine boundary.
It installs the engine as a dependency without including engine code in the SDK wheel.

`packages/engine/` owns configuration, execution, effects, history, and events. It
assembles the upstream `amplifier-core` kernel, loop, context module, and provider.
The context module compacts once a request reaches 80% of the budget derived from the
model's window, or of the engine's fixed budget for `openai` `gpt-6` and 1M-window
`anthropic` models; compaction affects only the request view, never the transcript. The
compaction notice sits where the view ended when compaction took effect, so each request
remains a prefix of the next.
Provider adapters replay reasoning envelopes unchanged; the context estimate counts them
at a measured bytes-per-token ratio, since their provider token cost is not visible text.
Its private records and contract-version declaration are independent of the SDK.
The engine neither imports nor depends on the Python binding or the face packages.
Its `_runtime/` connects a private Node host participant to that same engine.
The engine distribution owns `_node_host/`, including callback authorization,
process-loss settlement, lifecycle state, and event delivery. Runtime builds pair
that participant with the native executable under one hashed artifact manifest.

`packages/http/` depends on the SDK and owns the HTTP executable, server dependencies,
settings, and projection. `packages/acp/` depends on the SDK and the Agent Client Protocol
SDK, and owns the ACP executable and projection; it serves stdio and reads only host
configuration. `packages/typescript/package.json` defines the npm package,
which contains JavaScript, declarations, and the engine executable. Engine executable
builds exclude the Python SDK and both faces; each standalone face build includes
the SDK, the engine, and that face.

The root `uv.lock` pins workspace development dependencies. Workspace source overrides
resolve local members; installed consumers resolve dependencies from distribution
metadata. `.python-version` selects the development interpreter; each package's
`requires-python` declares its supported minimum. TypeScript has its own lockfile,
Node compatibility range, and pnpm pin. `pnpm-workspace.yaml` holds esbuild's build
permission; `tsconfig.build.json` emits the library and `tsconfig.json` checks the tests.

Package tests check their owned behavior; see the [test layout](checks.md#tests). Public Python, HTTP, and TypeScript tests
drive the engine with scripted provider responses; TypeScript uses a test runtime built
from `tests/support/runtime.py`. Tests share helpers from `tests/support/` without
importing other test modules. One root pytest configuration controls Python discovery. Tests, CI,
and build helpers are excluded from production packages. Generated builds, virtual
environments, and runtimes are ignored.

## Dependencies

```text
public Python handles -> SDK-owned interfaces -> private adapter -> engine
TypeScript handles -> engine-owned Node host participant -> engine runtime
HTTP application -> public Python handles
ACP agent -> public Python handles
HTTP startup check -> SDK composition boundary -> engine configuration

engine policy -> contract records and upstream adapter interfaces
assembly -> concrete adapters -> Amplifier components
```

SDK and engine records are distinct types. Conversion preserves exact values and owned
extensions; engine validation receives unknown input fields so it can reject them.
Contract records contain values, not runtime handles. Engine policy does not import
bindings, process transport, or HTTP frameworks. Upstream types are translated at
the adapter boundary. The composition root selects and constructs those adapters.
Importing the public library starts no processes and resolves no host configuration.

Skill discovery and frontmatter adaptation stay in `skill_tools.py` and
`skill_agents.py`; `skill_hooks.py` owns turn-scoped policy. Hook commands use the
same effect gate as tools, while bypassing hook dispatch to prevent recursion.
`_smart_tools/skill/` holds the bundled `amplifier-smart-tools` skill, written by
`scripts/sync_smart_tools_skill.py`; `smart_tools.py` refreshes it in the background and
chooses the copy a session uses.

The TypeScript API is authored from its contracts and name mapping. A change to a
public record updates both bindings and their shared scenarios together. Private
framing and connection details do not define public types or errors.
The binding supplies record codecs and native callback/error conversion to the
participant. Replacing the engine replaces both its Node participant and executable;
the public TypeScript handles and record declarations remain independent.

## Ownership

An agent owns its resolved configuration and sessions. A session owns turn admission
and its conversation. A turn owns work, effect authorization, usage, event order, and
its terminal transition. Bindings carry those decisions without adding defaults,
retries, caching, or selection policy.

Durable sessions live in the Amplifier session layout under
`<sessions_directory>/sessions/<id>/`, written with the foundation
session library, plus an operating-system lease at `locks/<id>` held for each live
handle. `transcript.jsonl` holds the provider messages minus the instruction prefix,
`metadata.json` holds session facts, and `turns.jsonl` holds one tagged public
`TurnRecord` per committed turn together with the transcript length at that commit.
Configured instructions and live objects are restored from the new agent instead.
The adapter owns conversation and provider replay conversion.

A turn commits before terminal delivery in a fixed order: transcript, then the
`turns.jsonl` line (the commit point), then metadata. A failure in the first two
steps downgrades the terminal and prevents further turns on that handle; a metadata
failure after the commit point is logged. Resume truncates the transcript to the
length recorded by the last committed turn, so a process lost between the first two
steps leaves no visible trace. Writes never span provider or executor work.

For a durable session, `set_model` writes between turns, under the session's admission
lock, after the new provider is built and checked: when the provider changes, the
transcript without provider-only reasoning (same message count), then the selection in
metadata. The runtime then swaps its mounted provider. Resume restores the metadata's
selection.

Every session mounts the redaction hook ahead of the Context Intelligence hook, so
the observation capture under `context-intelligence/` holds redacted payloads. The
kernel session id is the public session id, and a resumed session reopens the same
kernel id so the capture appends to one directory. Delegated children take the
Amplifier sub-session id form, which contains an underscore and keeps their capture
out of `list_sessions`; their `parent_id` is the delegating kernel id.

Every task and subprocess has an owner that awaits its teardown. Cancellation stops
new work and settles admitted work. Close joins the same cleanup path, including
after partial construction. A cancelled await across a native boundary is not proof
that its callback finished.

Caller handlers run in the caller process. Callback dispatch and cancellation remain
able to progress while an event consumer pauses. No layer can turn an uncertain
effect into a successful one or discard an opened tool/approval pair.

## Changing the implementation

- Keep record conversion explicit and lossless, including integers, decimal costs,
  errors, and owned extensions.
- Confine upstream adaptation to focused modules. Add an interface when it separates
  an actual responsibility, not merely to wrap another function.
- Validate policy and conversion logic with focused tests. Exercise caller-visible
  behavior through public callers and shared scenarios, and real use through
  [evaluations](../../evaluations/README.md).
- Git consumers resolve their own dependencies and cannot rely on the producer's
  checkout or environment.
- Do not turn the private connection into a certified third-party engine protocol.

See [development checks](checks.md) for the commands.
