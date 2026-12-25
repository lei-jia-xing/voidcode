# providers

Provider adapters, dispatch policy, and read-only provider/model information panels.

This package is a thin adapter: `create_plugin` forwards to the shared `voidcode.capabilities.providers` factory, which registers one adapter per shipped-table provider name.

## Surface

- Command `/providers` (no arguments): configured providers joined with their shipped table row (label, wire, shipped-model count) plus the declared-but-unconfigured ids.
- Command `/providers models [provider]` (CLI/RPC ID `model`): without an ID, show this session's last committed dispatch and configured providers. With an ID, list its shipped models or, for a configured OpenAI-compatible endpoint with no shipped catalog, fetch `/models`. For example, `/providers models openrouter` uses this live path. An unknown provider, a required but absent configuration, and a failed listing are separate errors.
- Views `providers` and `model`: markdown panels rendering the same reports.
- Provider registrations: one adapter per shipped-table provider name; the core selects one registered name per turn by string only (it holds no credential concept) and this plugin resolves the native adapter, endpoint, credential, and usage pricing behind it.
- Provider errors cross one boundary redaction: every configured credential value is removed from the message and structured details before the error reaches the core, which persists `str(exc)`.

## Configuration

Takes the product-injected `providers` section: bootstrap discovers supported environment credentials and merges explicit configuration once, then records the private map. The shipped adapters consume only their declared built-in provider IDs; a third-party provider owns its own opaque configuration and explicitly declares whether it requires a workspace entry. Built-in endpoints need no `base_url`; explicit fields win. An explicit nested `auth` block is authoritative over discovered flat credentials. Stored logins from `voidcode auth login` live in the machine-global auth store (`<state-root>/auth.json`, shared across workspaces) and sit between explicit configuration and environment discovery in that precedence and are captured into the snapshot at admission like any other resolved credential (adopt changes with `/reload`). Account sign-in credentials (anthropic, openai, github-copilot, xai, kimi-code, openrouter) are refreshed under the auth-store lock at live admission when expired; bearer providers on the Anthropic wire (anthropic, kimi-code) resolve with `Authorization` instead of `x-api-key`, and a stored OpenAI login pins the Responses route unless the file says otherwise. There are no configuration fields that name an environment variable for later resolution: credentials are captured at admission and restored from the recorded snapshot. Public facts and results contain provider identities and model IDs, never credentials. Model selection and credential changes use configuration plus `/reload`; restarts keep the recorded values. See [configuration](../../../../docs/configuration.md).

## Behavior and limits

- Handler- and config-readonly: neither command nor view writes plugin state, provider configuration, or staged events. Dispatch history comes from the calling session's committed transcript dispatch records. (These plugin commands still record normal core `COMMAND_COMPLETED` receipts on success or intentional error.)
- Live model listing reuses the provider's SDK client, authentication, and TLS settings. It sends one GET with an SDK timeout of 10 seconds or lower, with no retries or model turn; malformed responses and HTTP failures stay errors. Views and startup never fetch remote catalogs.
- The turn driver can retry a transient stream failure on the same provider and model until it receives text, reasoning, argument bytes, or a complete tool call. A bare tool-call start still permits a retry.
- Streaming adapters assign each call a stable `ordinal`. They emit a single `ProviderToolCallCompleted` carrying the parsed `ToolCall` with its name, ID and arguments for each call. The driver assembles the batch in ordinal order regardless of chunk boundaries or completion order.
- Cancellation during a blocked read and cancellation between chunks both raise a non-retryable `ProviderExecutionError` with kind `cancelled` without a successful `ProviderDone` receipt. The driver commits a provider interruption together with the run's stop or failure so readers see the cause immediately.
- OpenAI Chat Completions keeps assistant tool-call turns and tool messages intact. Because the tool role cannot carry images, tool-result images are appended after each tool batch as one labelled user feedback message identifying the tool call id/name; an image already emitted in that payload is not repeated. User message images keep the normal `image_url` content path.
- OpenAI defaults to Chat Completions; `providers.openai.api = "responses"` explicitly selects the Responses API instead. Responses requests enable authentic reasoning summaries and persist opaque output items; with `store = true` (default) later turns continue with `previous_response_id`, while `store = false` replays full history statelessly and `stream_only = true` streams non-streaming `propose_turn` queries as well. Stored ChatGPT OAuth logins default to `api = "responses"`, `store = false`, and `stream_only = true`. Failures never silently retry over Chat Completions.
- `close` closes every registered provider.
