# Providers

A session runs on one provider at a time. Its id is what you set as `provider`, in code
or in [configuration](configuration.md).
[`session.set_model`](concepts/sessions.md#switching-models) switches a session to
another.

Model ids are the provider's own. Name one your account can actually reach, because a
named model is honored or the turn fails `selector_rejected`. See
[models](concepts/models.md).

## Providers and credentials

```text
anthropic          ANTHROPIC_API_KEY
openai             OPENAI_API_KEY
azure-openai       AZURE_OPENAI_API_KEY or Azure identity credentials
ollama             optional OLLAMA_API_KEY
github-copilot     Copilot token or GitHub CLI login; needs the github-copilot extra
openai-chatgpt     ChatGPT OAuth login
chat-completions   optional CHAT_COMPLETIONS_API_KEY
gemini             GOOGLE_API_KEY or GEMINI_API_KEY
vllm               optional VLLM_API_KEY
```

Set credentials in the environment running your application or HTTP server, or per
agent in [`environment`](concepts/agents.md#environment), and select the provider and
model as described in [configuration](configuration.md#resolution).
The quickstarts use Anthropic with `claude-sonnet-5-5`; `claude-opus-5-5` is another
Anthropic selection. Other providers use their own model or deployment IDs.

## Credential status

[`list_providers`](concepts/models.md#discovering-providers-and-models) reports `found`
when a provider has what this list names, `not_required` where noted, and `missing`
otherwise.

```text
anthropic          ANTHROPIC_API_KEY
openai             OPENAI_API_KEY
azure-openai       AZURE_OPENAI_API_KEY and AZURE_OPENAI_ENDPOINT
ollama             not_required when the OLLAMA_HOST host is localhost (the default),
                   127.0.0.1, or ::1; otherwise OLLAMA_API_KEY
github-copilot     a token variable, or a token printed by `gh auth token`
openai-chatgpt     tokens in ~/.amplifier/openai-chatgpt-oauth.json
chat-completions   CHAT_COMPLETIONS_API_KEY, otherwise not_required
gemini             GOOGLE_API_KEY or GEMINI_API_KEY
vllm               VLLM_API_KEY, otherwise not_required
```

The `github-copilot` token variables are under
[subscription authentication](#subscription-authentication). `gh auth token` runs with
the same environment, so `GH_CONFIG_DIR` and `GH_HOST` apply. Its output is discarded,
and after 5 seconds the status is `missing`.

Azure identity credentials and a Copilot sign-in made outside the GitHub CLI are not
detected, so `azure-openai` and `github-copilot` can report `missing` and still work.
`list_models` therefore always asks `github-copilot`, and for `azure-openai` needs only
`AZURE_OPENAI_ENDPOINT`. For any other `missing` provider it fails `provider_failed`
without a request.

## Endpoints and accounts

- **Azure OpenAI:** set `AZURE_OPENAI_ENDPOINT` and use the deployment's model ID.
  An API key, managed identity, or `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, and
  `AZURE_CLIENT_SECRET` authenticate the account. An API key takes precedence; without
  it, all three identity variables select client-secret authentication, otherwise
  managed identity is used. Azure CLI and workload-identity login are not consulted.
  Supply the resource endpoint without an `/openai/v1` suffix.
- **Ollama:** `OLLAMA_HOST` selects the server; the local default is
  `http://localhost:11434`. Authentication depends on that server.
  Its model listing reports `max_output_tokens` equal to `context_window`, and 8192
  for both when the server states no context length.
- **Chat Completions:** set `CHAT_COMPLETIONS_BASE_URL` for an OpenAI-compatible
  endpoint, and supply a key if it requires one.
- **vLLM:** `VLLM_BASE_URL` selects the Responses API endpoint; the local default is
  `http://localhost:8000/v1`.
- **Anthropic / OpenAI:** `ANTHROPIC_BASE_URL` and `OPENAI_BASE_URL` select compatible
  Messages and Responses endpoints.
- **Gemini:** `GOOGLE_GEMINI_BASE_URL` selects the generateContent endpoint.
  `GOOGLE_API_KEY` takes precedence over `GEMINI_API_KEY` when both are set.
  The endpoint must also serve the model list (`GET /v1beta/models`), which the provider
  reads each model's limits from; without it, every turn fails `provider_failed`. After a
  turn whose list request fails, the next turn requests the list again.

Endpoint and authentication settings configure the connection.
`extra_request_params` contains provider request fields, not connection credentials.
Connection settings and the selected account are captured at agent construction.
Credential refresh may renew access to that same account.

## Subscription authentication

`github-copilot` uses the first nonempty token in `COPILOT_AGENT_TOKEN`,
`COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, or `GITHUB_TOKEN`, or a GitHub CLI login
(`gh auth login`).
It is one provider even when its model catalog spans multiple model families.
It needs the `github-copilot` extra ([install](install.md#python)); without it,
agent construction fails `engine_unavailable`.
The first `github-copilot` agent downloads the Copilot runtime from GitHub releases and
caches it, so it needs network access. The cache is `copilot-sdk` in the agent process's
user cache directory: `$XDG_CACHE_HOME` or `~/.cache` on Linux, `~/Library/Caches` on macOS.
When the download fails, agent construction fails `engine_unavailable`.

`openai-chatgpt` uses a ChatGPT subscription through OAuth device-code login, with
cached tokens under `~/.amplifier/openai-chatgpt-oauth.json`. This is separate from
the `openai` API provider and its `OPENAI_API_KEY` credential.

Complete subscription login before creating an agent. Agent construction never opens
a browser or starts device-code login. Missing credentials fail with a remedy.

## Statelessness

Conversation replay comes from the local transcript. OpenAI Responses requests
disable storage and carry no previous-response dependency. Reasoning from every turn,
including Anthropic thinking signatures, OpenAI encrypted reasoning, and Gemini thought
signatures, is replayed unchanged until compaction drops the messages that carry it, so
each request begins with the previous one and provider prompt caches stay valid across
turns. Retention opt-in belongs in host [configuration](configuration.md).

Hosted account retention controls still apply. A request's storage flag does not
establish the provider's account-level retention or deletion policy.

## Context budget

Compaction starts once a request reaches 80% of the context budget, replayed reasoning
included. The budget is the model's window less its output reserve, as the provider
reports them. `openai` models whose id starts with `gpt-6` instead get a budget of
500,000 input tokens and compact at 400,000. OpenAI bills a whole request above 272,000
input tokens at the model's long-context rate. `anthropic` models with a 1M window get
the same 500,000 budget, billed at standard rates. `claude-haiku-5-5` keeps the budget
from its 200,000 window, since Anthropic bills its requests above 100,000 input tokens at
a higher tier.

## Switching providers

When [`session.set_model`](concepts/sessions.md#switching-models) changes provider, the
conversation carries over without the reasoning data only the previous provider can
read: Anthropic thinking blocks and signatures, OpenAI reasoning items, and Gemini
thought and function-call signatures. Replies, tool calls, and tool results stay, each
call paired with its result. The context budget comes from the new model. Switching
models within one provider keeps reasoning data.

## Conversation input

OpenAI, Azure OpenAI, vLLM, ChatGPT, and Chat Completions preserve supplied text
parts and system/developer roles in their native message arrays. Configured
instructions remain separate from imported conversation.

Anthropic and Gemini cannot represent system/developer messages at arbitrary
conversation positions with those native roles. The engine sends those messages
as JSON context containing their original role and text parts, in order. Ollama
uses the same representation for supplied system/developer messages and multipart
text. This preserves the input data, but does not reproduce native role semantics.
Local transcripts retain the original messages.

Copilot receives serialized conversation through its SDK prompt. Native role priority
and multipart fidelity are not established for that path. Applications that depend on
imported system/developer instruction priority should use a provider with native role
support above.

## Reasoning effort

Which [reasoning effort](concepts/models.md#reasoning-effort) values a model takes comes
from the provider's own model knowledge:

```text
anthropic                             the model's capabilities; a model without thinking takes none
openai  azure-openai                 the OpenAI API provider's per-model request policy;
                                      a non-reasoning model takes none
openai-chatgpt                       the subscription provider's own pro restriction and the
                                      models it refuses none for; other registered efforts are
                                      forwarded for backend validation
gemini                                minimal, low, medium, high where the model has that thinking
                                      level; Gemini 2.x takes none
github-copilot                        the live model list
chat-completions  ollama  vllm        unknowable
```

On `github-copilot`, a model missing from the live list, or listed without its values,
is unknowable. Where support is unknowable, only a named value is sent, and a provider
refusal fails the turn in `terminal`. `chat-completions` sends it as the top-level
`reasoning_effort` request field.

With the default `"medium"`, Anthropic models that take it run with adaptive thinking,
and Gemini 3.x models run at thinking level `medium`.
On `openai-chatgpt`, known reasoning models retain the `medium` default and known
non-reasoning models take no effort. Forwarding a registered value is not a claim
that the subscription backend or account accepts it.

## Images

Image parts reach the model as native image input. Which messages may hold them:

```text
anthropic  openai  gemini                    input content and every supplied user message
ollama  vllm  chat-completions
openai-chatgpt

github-copilot                                the newest user message of the turn only
```

Images in tool results, including image files the built-in `read_file` reads, reach
the model on `anthropic`, `openai`, and `gemini`, with a model that accepts images.
OpenAI image input also requires a provider-known image model and the standard
`https://api.openai.com/v1` endpoint. Compatible custom endpoints and `azure-openai` do
not have a qualified image conversion. Gemini image input requires a model the Gemini
provider module lists for it and the standard Developer API endpoint,
`https://generativelanguage.googleapis.com`; Vertex AI and other endpoints have no image
conversion. That module lists fewer models for tool-result images than for user images:
`gemini-3.8-flash`, `gemini-4-neon`, `gemini-4-carbon`, and `gemini-4-hydrogen` take
both, `gemini-4-argon` takes user images only. Gemini takes PNG, JPEG, and WebP images;
a GIF fails `image_unsupported`. Images known at turn admission, including supplied history,
fail `image_unsupported` at the method without consuming the first turn. Images first
returned by a tool fail in `terminal` before the image-bearing request, rather than
reaching the model as a notice. OpenAI and Gemini images belong in user messages or
correlated tool results, not assistant or system messages. Other providers without
tool-result image support also fail such a turn `image_unsupported`.

Before a turn holding an image starts, the selected model is checked against what the
provider reports about it: Anthropic, OpenAI, and Gemini models from a capability table,
Ollama models from the server's model details (`/api/show`), others from the
provider's model listing, with the OpenAI and Gemini endpoint restrictions above
checked first. A model reported without image input
fails `image_unsupported` at the method. When the provider reports nothing about the
model, a provider refusal saying the model does not accept images fails
`image_unsupported` in `terminal`. On `github-copilot`, an image in supplied history, an
earlier turn, or a tool result also fails `image_unsupported`.
Use `session.set_model` to switch to a provider and model that carry the images.
Omitting new images does not remove images already in saved conversation history.

Images are sent as given: the agent never resizes or re-encodes them, and sets no size
limit below what a provider accepts. Each provider's own limits apply, such as
Anthropic's 8000 pixels per side and 10 MB of base64 per image, or Gemini's 20 MB inline
request. The TypeScript binding carries one turn's input or one tool result in a message
of at most 512 MiB; a larger one fails `invalid_input`, or `tool_result_invalid` for a
tool result. An image a provider
refuses for any reason other than image support, such as its size, fails
`provider_failed` with the provider's message in `details.provider_message`.
