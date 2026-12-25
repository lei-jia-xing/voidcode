# Configuration Guide

VoidCode is configured by exactly one file per workspace: `voidcode.toml` at the workspace root, read by the product layer at startup. There is no configuration CLI, no user-level configuration file, and no per-run override.

A fresh state directory (no database or adopted revision) starts with the default bundled plugins enabled and no selected model; supported environment credentials can supply providers without a file. It never creates `voidcode.toml`. Restarts restore the recorded configuration and private snapshot without reading new environment keys or the live file. The live file is required for explicit `/reload`, or when a database exists without an adopted revision. Command suggestions and TUI controls work without a model; model turns require a selected `model.model` and an available provider.

Configuration is adopted as a *revision*. To apply an edited `voidcode.toml` or changed environment credentials, run `/reload` on an idle session (`voidcode rpc invoke <session_id> reload --expected-revision <revision_id>` from the CLI). It re-admits the live file and commits a new revision; busy sessions and `policy.read_only` refuse the reload. A new `--state-dir` adopts the current file and environment as a fresh first revision. Note: TUI model/theme switching edits `voidcode.toml` surgically (only the target assignment changes; comments and formatting elsewhere survive) and refuses visibly when the target section is written as an inline table or dotted keys instead of a `[table]` — convert such sections to table form first.
Before upgrading from a build that bundles `effectiveness`, set `plugins.effectiveness.enabled` to `false` in `voidcode.toml`, then run `/reload` and confirm the revision commits while still on the old build. Editing the file alone is insufficient: restart restores the recorded revision, not the live file.

Plugins may additionally read their own resources (for example agent profiles under `$XDG_CONFIG_HOME/voidcode/agents`), but that never overrides `voidcode.toml`.

## Configuration File

`voidcode.toml`, when it is read, is validated strictly: the payload must be a TOML table, must not exceed 256 KiB, and any unknown field is an error rather than a silently ignored key. Only `voidcode.toml` is ever read; any other filename is ignored, not detected or converted.

```toml
schema_version = 1

[model]
model = "openai/gpt-4o-mini"
reasoning_effort = "medium"

[policy]
approval_mode = "ask"
read_only = false
max_root_children = 4

[providers.openai]
api_key = "sk-..."
base_url = "https://api.openai.com/v1"
timeout_seconds = 30

[plugins.files]
enabled = true

[plugins.providers]
enabled = true

[plugins.my-linter]
enabled = true
path = "../voidcode-plugins/my-linter"
config = { strict = true }
```

The `my-linter` entry illustrates an external plugin: the directory must exist and export `create_plugin` from its `__init__.py`.

### Top-Level Fields

| Field | Type | Description |
|---|---|---|
| `schema_version` | integer | Required to be `1` when present (the default). Any other value is refused. |
| `model` | object | Model selection: `model` and `reasoning_effort`. |
| `policy` | object | Execution policy: `approval_mode`, `read_only`, and `max_root_children`. |
| `sandbox` | object | Optional transparent exec backend: `mode`, `network`, `writable_roots`. Absent means unconfined host exec. |
| `providers` | object | Endpoint configuration for provider names declared by admitted plugins. |
| `plugins` | object | Per-plugin entries: `enabled`, `path`, `config`. |
| `tui` | object | Optional local TUI theme, style, statusline, keymap, and banner prefs. Display-only: never admitted, never snapshotted, zero revision churn. |

No other top-level field is accepted.

### `tui`

Optional. Read by the terminal client only (embedded: the workspace file; remote `--server`: the client's local cwd file, never the server's block). CLI flags win per-field over the file, which wins over defaults. A missing file falls back to defaults; a malformed or unreadable file refuses launch visibly.

| Field | Type | Description |
|---|---|---|
| `theme` | string | Color theme (`native` default, `void`, `tokyonight`, `catppuccin-mocha`, `catppuccin-latte`, `gruvbox`, `nord`, `mono`, workspace `[tui.themes.<name>]`, or `$XDG_CONFIG_HOME/voidcode/themes/*.toml`). `--theme` overrides. |
| `style` | string | Chrome preset: `classic` (default borderless rail), `boxed`, `minimal`, `zen`, `rail`, or `dense`. Controls composer frame, gutter, overlay frame style, glyphs, and default statusline. `--style` overrides. |
| `border` | string | Optional explicit composer border override: `rail` (default), `lines`, `box`, `borderless`, `rule`, `band`, `pi`, or `field`. |
| `footer` | string | `full`, `compact`, or `off` (preset sets the default; `--footer` overrides). |
| `surfaces` | string | `transparent` (default, keeps terminal transparency clean with zero background color blocks), `outputs` (keeps chrome/overlays transparent while adding subtle shading only to Diff cards and code blocks), or `tinted` (optional subtle surface shading across statusline, overlays, user prompts, diffs, and code blocks). |
| `show_session` | boolean | Default `false`. `true` adds the short session id to the full footer. |
| `banner` | table or `false` | Empty-session welcome artwork and palette; `false` disables it. Default: a Unicode V in blue-violet/cyan. |
| `statusline` | table | Declarative statusline: `segments` (`mode`, `workspace`, `session`, `model`, `effort`, `context`, `usage`, `cost`, `speed`, `theme`, `style`, `revision`, or `<owner>.<view>`) and `separator`. |
| `palette` | table | Named `#RRGGBB` or ANSI-16 color variables referenced as `$name` in `[tui.highlights]`. |
| `highlights` | table | Neovim-style highlight overrides layered over the active theme (`fg`, `bg`, `bold`, `italic`, `underline`, `dim`, `strike`, `reverse`, or mutually exclusive `link = "<group>"`). |
| `themes` | table | Named custom themes (`[tui.themes.<name>]` with `background`, optional `base`, `palette`, and `highlights`). |
| `keys` | table | Keymap overrides (`"<chord>" = "subagents.monitor"`, a client action like `"artifacts.open"` / `"theme.picker"`, or `false` to unbind). |

The banner uses a centered header layout inspired by [dashboard-nvim](https://github.com/nvimdev/dashboard-nvim), without a dashboard framework or theme dependency. It appears only on an empty session, never over replayed conversation.

```toml
[tui]
theme = "tokyonight"
style = "boxed"

[tui.statusline]
segments = ["mode", "workspace", "model", "effort", "context", "theme"]
separator = " │ "

[tui.highlights]
accent = { fg = "#bb9af7", bold = true }
diff_added = { fg = "#9ece6a", bold = true }

[tui.keys]
"alt+t" = "theme.picker"

[tui.banner]
text = "██╗ ██╗\n╚███╔╝\n ╚═╝"
colors = ["#8b5cf6", "#06b6d4"]
```

`text` is optional; omitted or `null` uses the built-in V. Leading spaces and internal blank lines preserve the drawing's geometry. `colors` is a non-empty palette of `#RRGGBB` or the SDK's 16 ANSI color names, sampled from first to last across rows; one color is monochrome. Terminal controls are escaped, wide text is cell-clipped, and `NO_COLOR` removes color without replacing Unicode. These settings affect only the banner, not chat or composer styling.

`NO_COLOR` follows [no-color.org](https://no-color.org): setting it to any value, including an empty string, disables SGR color for the whole TUI; glyphs, spacing, and layout stay unchanged.

### `model`

| Field | Type | Description |
|---|---|---|
| `model` | string | `provider/model`, where the provider is explicitly configured or discovered from its environment credential, and an admitted plugin declares it. Unconfigured or undeclared providers are refused at admission. No model is selected automatically; set this field and run `/reload` to enable model turns. |
| `reasoning_effort` | string or integer | One of `off`, `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, or a non-negative token budget integer. |

### `policy`

| Field | Type | Description |
|---|---|---|
| `approval_mode` | string | `ask` (default), `write`, or `yolo`. |
| `read_only` | boolean | Default `false`. When true, `WRITE` and `EXECUTE` effects are refused outright; `READ`, `SESSION`, and `SPAWN` are not refused by this setting alone (see below). |
| `max_root_children` | integer | Default `4`, within `1..64`. The single governed *lifetime* quota for how many child sessions one chain root may create, including completed children; exhausted spawns fail visibly instead of queueing. Wide or repeated workflows need a larger value or a fresh session. |

Policy semantics:

- **`ask`** — externally mutating **tool** work (`WRITE`, `EXECUTE`, `SPAWN`) waits for an explicit approval; reads and internal session state changes proceed.
- **`write`** — file mutations proceed; tool command execution and process spawning still wait.
- **`yolo`** — mutating tool work proceeds without a gate.
- **`read_only`** — checked before approval mode, so it is stronger than `yolo`: a tool that declares `WRITE` or `EXECUTE` is refused outright rather than prompted. It is not a blanket "no mutation" mode: `READ` and `SESSION` effects are never refused, and a `SPAWN`-only tool stays available because a restricted session may delegate only to a child that inherits the same restriction, which the core records on that child.

Commands are a separate, client-invoked surface: they follow the same `read_only` effect refusal, but they have no approval-mode gate, no pre-tool-hook gate, and no tool-allowlist check. A human invoking a command is the consent boundary; automation with client credentials inherits that trust. The `user_shell` `!` escape is therefore available under `ask`/`write`/`yolo` and is only refused by `read_only`.

There is no per-invocation override (no `--model`, `--approval-mode`, or in-session policy command): the active policy comes from `voidcode.toml` for the workspace.

### `sandbox`

Tool approvals and read-only restrictions use the SDK's declared effects with
or without this section. By default, child processes run on the host. Without
a supervisor, file changes made by a shell command are unknown.

The Python package ships separately from the native helper. System isolation
requires a matching **protocol 2** helper. Replace or rebuild earlier helpers
before enabling this section. If a release asset is available for your
platform, install it from the matching release. On Linux x86-64, make
`voidcode-sandbox-helper-linux-x86_64` executable and set
`VOIDCODE_SANDBOX_HELPER` to its absolute path. Linux also needs
[`bubblewrap`](https://github.com/containers/bubblewrap) on `PATH`.

To build from a checkout with Rust and Cargo, run the following in the
checkout root. Keep the exported path in the environment that starts VoidCode.

```sh
cargo build --locked --release --manifest-path native/sandbox-adapter/Cargo.toml
export VOIDCODE_SANDBOX_HELPER="$PWD/native/sandbox-adapter/target/release/voidcode-sandbox-helper"
```

Add the following to the target workspace's `voidcode.toml` and run
`voidcode doctor` there to check backend availability.

```toml
[sandbox]
mode = "workspace-write"
network = false
```

The product probes the helper before activating a configured generation.
Missing executables, an incompatible protocol or an unavailable backend
prevent startup or reject the reload. A failed reload leaves the active
generation in place.

| Field | Type | Description |
|---|---|---|
| `mode` | string | `workspace-write` (default), `read-only`, or `danger-full-access`. |
| `network` | boolean | Default `false` (`true` under `danger-full-access`). `false` = private network namespace with no route; `true` = unfiltered direct egress, labeled as such. `danger-full-access` with explicit `false` is refused as contradictory. |
| `writable_roots` | list of strings | Default `[]`. Extra absolute writable roots beyond workspace+tmp. Non-empty under `read-only` is refused; any confinement option under `danger-full-access` is refused. |

The policy applies to managed one-shot commands, shell jobs and services.
Query processes use a read-only workspace and no extra writable roots.
Reload stops the previous generation's services. Detached jobs keep their
original policy and report changes using the helper that launched them.
`danger-full-access` runs without OS confinement and reports best-effort
observations. See [public facts](contracts/facts.md) for the difference
between declared effects and observed changes.

Plugins run as trusted Python. File tools, hook commands and review Git
diagnostics run on the host. Hook commands inherit the host environment
and bypass tool approval. See the [hooks protocol](../src/voidcode/plugins/hooks/README.md).
Treat edits to `voidcode.toml` and subsequent reloads as privileged operations,
especially with `approval_mode = "yolo"`.

The bundled `web` tools run in the Core process, not as registry children: their egress
is not covered by `sandbox.network`, `NETWORK` is not approval-gated, and they remain
available under `read_only`/plan mode. `web_fetch` rejects non-global-unicast and
multicast destinations (loopback, RFC1918, link-local, shared/CGNAT, reserved, multicast,
cloud metadata, and IPv4-mapped IPv6) before connecting and on every redirect.
`VOIDCODE_ALLOW_LOCAL_NETWORK_FETCH=1` is a dangerous test/dev-only override that
disables those checks. Fetch and search clients ignore proxy environment variables
(`trust_env=False`). Residuals: DNS rebinding between validation and connect is still
possible; the decompression caps are byte counts, not hard memory bounds. Disable the
`web` plugin (or install a pre-tool gate) when that egress is not wanted.

### `providers`

Each key is a provider name matching `[a-z][a-z0-9_-]*`, and it must be declared by an admitted plugin — configuring a provider nobody declares is an error, not a no-op.

With the bundled `providers` plugin enabled, recognized non-blank credentials such as `OPENROUTER_API_KEY` and `DEEPSEEK_API_KEY` make those providers available without a `providers` entry. Names, credential aliases, and default endpoints come from the shipped provider table. This discovery is disabled when the bundled provider plugin is disabled or replaced; other plugins keep explicit provider configuration. Unknown environment variable names are not scanned.

| Field | Type | Description |
|---|---|---|
| `api_key` | string or `false` | Optional. Explicit values win, including `false` (no stored or environment credential). Otherwise a stored login (`voidcode auth login`, see below) wins, then built-ins use their table-declared credential variables; explicitly configured names also accept `<PROVIDER>_API_KEY`, uppercased with `-` replaced by `_`. |
| `base_url` | string | Optional for built-ins, which use their own vendor endpoint. Custom provider names still require it. Explicit URLs override defaults; the `endpoint` provider also accepts `ENDPOINT_BASE_URL`. |
| *any other field* | any TOML value | Passed to the declaring plugin verbatim and validated there against that plugin's own configuration schema. The product layer assigns no vendor meaning to them: for `providers.openai`, the plugin accepts `api = "chat_completions"` (default) or the explicit `api = "responses"` route, plus `store` (default `true`; Responses only), `stream_only` (default `false`; Responses only), `organization`, `project`, and `timeout_seconds`. Responses mode uses the Responses endpoint only; errors never fall back to Chat Completions. Endpoint-shaped providers (`endpoint`, `openrouter`, `litellm`, `bifrost`, `abliteration`, custom names) accept the same `api`, `store`, and `stream_only` fields; `abliteration` is Responses-only and pins it in dispatch regardless. `api_key` and `base_url` may not be repeated here, and a nested `extra` table is forbidden — configure provider fields flat. |

When `providers.openai.api` is `"responses"`, the adapter requests reasoning
summaries and persists the provider-issued response ID with the original output
items, including opaque reasoning items. With `store = true` (default), follow-up
turns continue with that authentic `previous_response_id`. With `store = false`,
the adapter sends `"store": false`, omits `previous_response_id`, and replays
the full history including stored opaque output items. With `stream_only = true`,
even non-streaming turns (`propose_turn`, including `model_query`) stream over SSE
and collect the terminal response. Stored ChatGPT OAuth logins default to
`api = "responses"`, `store = false`, and `stream_only = true` unless the file
sets them explicitly.


Credentials never reach events or revisions, which carry digests only: resolved credentials are written only into the private 0600 snapshot inside the state directory. The core never writes environment-resolved keys back to the workspace; an `api_key` written explicitly in `voidcode.toml` stays where the user put it.

`/providers models deepseek` reads the shipped catalog. `/providers models openrouter` reads current model IDs from the configured OpenAI-compatible `/models` endpoint because OpenRouter has no shipped catalog. Discovery uses the recorded credential and endpoint, and makes no inference request. An unknown provider ID or a failed listing is an error, not an empty catalog. A known provider with a shipped catalog is listed without configuration; a provider with no shipped catalog must be configured. Use `/model` to select the model in an embedded TUI.

For the Google provider, `auth: {"method": "oauth", "access_token": "..."}` uses Vertex AI OAuth credentials and requires `project`; `region` is optional and follows the SDK default. It sends a Bearer token, does not use `x-goog-api-key`, and does not fall back to an environment API key. Supply the current access token; this configuration does not perform an interactive login or refresh-token exchange. API-key and service-account authentication remain separate methods. A nested `auth` block is authoritative: table-declared environment credentials are not injected as a flat `api_key` alongside it. Google credentials must be configured explicitly (API key, OAuth token, or service-account file); ambient `GOOGLE_API_KEY` and application-default credentials are not read after admission.

Stored logins (`voidcode auth`): `voidcode auth login <provider>` saves a credential to the machine-global store `<state-root>/auth.json` (mode 0600 — `$XDG_STATE_HOME/voidcode/auth.json` by default, one credential per provider, shared across workspaces like pi's `agent/auth.json`; `--state-dir` does not relocate it, set `XDG_STATE_HOME` to isolate) and never prints it. Providers with account sign-in (`anthropic`, `openai`, `github-copilot`, `xai`, `kimi-code`, `openrouter`) sign in by default — browser/PKCE or device code depending on the provider, with `--no-browser` selecting the device-code or paste-the-code method and `--api-key` storing an API key (prompted without echo) instead; every other provider stores an API key. `voidcode auth logout <provider>` removes the stored credential (idempotent; environment variables and `voidcode.toml` are unchanged) and `voidcode auth check <provider>` reports `ready`/`not_ready`/`invalid` as JSON with exit codes 0/1/2, refreshing an expired OAuth credential first. Precedence per provider is: explicit `api_key` in `voidcode.toml` (including `false`), then an explicit nested `auth` block, then the stored login, then table-declared environment variables, then `<PROVIDER>_API_KEY`. The auth reports describe the effective credential source for the current configuration at the next live admission, not a shadowed login or an already-recorded session snapshot. Explicit `api_key = false` without nested auth reports `not_ready` (no credential selected; a keyless local endpoint may still be usable), and a shadowed stored OAuth login is not refreshed by `auth check`. Login is refused when the file already configures that provider explicitly, since the stored credential would never win. Like environment credentials, a stored login is captured into the revision's private snapshot at admission: run `/reload` to adopt a login or logout, and restarts keep restoring the recorded snapshot until then. An expired OAuth credential is refreshed under the store lock at live admission (first start and `/reload`) and by `auth check`; a long-running session that crosses expiry needs a `/reload` to pick up the refreshed token. Check each provider's terms for third-party tool use of subscription plans (for example, Anthropic bills third-party OAuth usage per token).

### `plugins`

Each key is a plugin id matching `[a-z][a-z0-9_-]*`.

| Field | Type | Description |
|---|---|---|
| `enabled` | boolean | Default `true`. A disabled plugin is not admitted; its tools, commands, and views disappear from the catalog. |
| `path` | string | Optional. A source directory resolved relative to the workspace, for plugins that do not ship with the product. A non-bundled id without a `path` is refused. |
| `config` | object | Plugin-owned configuration, validated by the plugin itself. Provider credentials belong in the root `providers` section; the product layer injects those into every factory under the reserved `providers` key, which plugin-owned config must never use. |

Default bundled plugins are enabled with empty configuration. The optional
bundled plugins below stay disabled until you add an entry. Each ships with
VoidCode and needs no `path` override.

Run `voidcode --text doctor --plugins` to check installed dependencies or
`voidcode --json doctor --plugins` for structured results. The command uses
the workspace configuration and skips disabled plugins and custom paths.
It checks Playwright and its matching Chromium headless shell for `browser`,
lists local tree-sitter grammars for `repo_map`, and looks for `gh` on
`PATH` when `forge` explicitly selects `backend = "cli"`. It runs offline,
without starting Core, launching browsers, contacting a forge or downloading
grammars. Missing dependencies include a repair hint and produce exit code 1.

| Plugin | Configuration and scope |
|---|---|
| `archive` | Read ZIP and tar archives via `archive://` |
| [`browser`](../src/voidcode/plugins/browser/README.md) | Install the `browser` extra and Chromium. Enable `allow_loopback` only for trusted local testing. |
| [`forge`](../src/voidcode/plugins/forge/README.md) | Select GitHub or GitLab, the repository and an optional token environment variable name. Network reads are available in `/plan`. |
| [`repo_map`](../src/voidcode/plugins/repo_map/README.md) | Install the `syntax` extra and the desired local grammars for `sym://`. |
| `sqlite` | Inspect a database via `sqlite://` |
| `ssh` | Configure explicit aliases under `[plugins.ssh.config.hosts.<alias>]` for `ssh://` and `ssh_exec`. |

For example, enable only the symbol reader in addition to the defaults.

```toml
[plugins.repo_map]
enabled = true

[plugins.repo_map.config]
max_files = 200
respect_gitignore = true
```

Workspace-local plugins are also discovered without any entry: a directory `.voidcode/plugins/<id>/` containing `__init__.py` is admitted enabled (an explicit entry for the same id, including `enabled = false`, always overrides discovery). An optional `plugin.json` (`name`/`version`/`description`) in any plugin directory is display-only metadata shown by `catalog`.

Subagent discovery and monitoring belong to `subagents`, along with
`task`/`task_batch`. Agent files use `.claude/agents/` and the supported Claude Code
Markdown format. See the [subagents](../src/voidcode/plugins/subagents/README.md)
README for the supported fields and explicit runtime limitations.

### Workspace skills and rules

The bundled `skills` plugin owns `plugins.skills.config`: `enabled` (default
`false`), skill search `paths`, and per-skill `config` enable/disable rules.
It also loads the workspace `AGENTS.md` hierarchy and `.voidcode/rules` rulebook
independently of the skills setting. See the
[skills README](../src/voidcode/plugins/skills/README.md) for the strict config
schema, duplicate policy, byte/character caps, rulebook `key: value` frontmatter,
and `skill://` disabled/no-such-resource behavior.

### MCP servers

The bundled `mcp` plugin validates `plugins.mcp.config` strictly. Unknown fields,
incorrect types and non-positive/non-finite request timeouts are rejected before
connecting. For example:

```toml
[plugins.mcp.config]
request_timeout_seconds = 30

[plugins.mcp.config.servers.local]
command = ["python", "server.py"]

[plugins.mcp.config.servers.remote]
transport = "remote-http"
url = "http://127.0.0.1:8000/mcp"
bearer_token_env = "REMOTE_MCP_TOKEN"
headers = { X-Tenant = "acme-${REMOTE_MCP_TENANT}" }
```

`stdio` is the default transport and requires a non-empty argv `command`; it may
also declare a string-to-string `env` map. The child inherits the core process
environment, with configured entries overriding it. `remote-http` requires an
absolute HTTP(S) `url`, forbids `command`/`env`, and optionally accepts
`bearer_token_env` (sets `Authorization: Bearer`) and `headers` with `${ENV_VAR}`
placeholders resolved from process environment at connect time (cannot combine
`bearer_token_env` with an `Authorization` header; missing env vars fail
visibly before connecting, and resolved secrets are never written into digests,
state, events, or views). A server entry has no other fields. `/mcp` reads
the currently known tool/prompt inventory without connecting. `mcp_discover`
performs governed discovery and persists a session-scoped passive surface;
discovered tools then appear natively as `mcp__<server>__<tool>` with their
original schemas. There is no generic call proxy. Discovery reads every page up
to fixed caps, and tool/prompt list-change notifications invalidate the exact
session surface. Tool schemas use JSON Schema Draft 2020-12; local references
work, while external schema references are never fetched during argument
validation. `mcp_list_resources`/`mcp_read_resource` and
`mcp_list_resource_templates` expose resources; resource/template lists are
fetched fresh, resource content is not cached, and resource URIs are opaque
server identities rather than local paths.

Inner `plugins.mcp.config.enabled: false` keeps the plugin admitted but reports
MCP support as disabled; use `plugins.mcp.enabled: false` to remove the tools and
commands. Prompts are available through `/mcp prompts` and `/mcp prompt`; client
`elicitation/create` (`form` and `url`) bridges through `foreground_composition`
to Core `ask` in interactive sessions when `ask` is enabled (declining in
unattended/nested contexts), while `subscriptions/listen`, sampling, and roots are
not supported. Stdio servers run as Core generation-owned
service processes, so the configured sandbox and network policy apply. Normal
close/reload stops their exact process groups; a core SIGKILL can still leave a
server alive, with no parent-death mechanism. Stdout/stderr remain in private
process spools. Tool and resource operations observe the invocation abort signal;
post-send failures/timeouts/cancellation are reported as `UnconfirmedStop`, while
pre-send failures are confirmed.

### LSP servers

`plugins.lsp.config` accepts `enabled` (boolean, default `true`) and `servers`.
Each server may declare `preset`, argv `command`, string arrays `extensions`,
`languages`, `root_markers`, and objects `settings` and `init_options`. Unknown
fields and invalid values are rejected rather than filtered out. A server needs
a command or a known preset; an empty server set retains workspace-based default
discovery. `enabled: false` keeps the plugin admitted but disables its runtime: the
`lsp` tool still appears and fails visibly when called, and `workspace.document_version`
answers nothing. Use the outer `plugins.lsp.enabled: false` to remove the plugin's
tool, command, and query entirely.

## API Environment Variables

Export API credentials in the environment of the process that starts VoidCode; no `.env` file is required.

### Model providers

For a configured provider, omit `providers.<name>.api_key` to use a stored login (`voidcode auth login <name>`, see Providers above), then the provider's table-declared credential variables, then the generic `<PROVIDER>_API_KEY` fallback: uppercase the provider name and replace `-` with `_`. For example, `openai` uses `OPENAI_API_KEY`, `deepseek` uses `DEEPSEEK_API_KEY`, and `github-copilot` uses `GITHUB_COPILOT_TOKEN` (its generic fallback is `GITHUB_COPILOT_API_KEY`). An explicit `api_key` in `voidcode.toml` takes precedence over discovery and the stored login, and an explicit nested `auth` table suppresses stored, discovered, and generic keys. A non-empty `api_key` string and a nested `auth` table are mutually exclusive.

```bash
export OPENAI_API_KEY="sk-..."
voidcode run "Summarize this repository"
```

A supported environment credential can make its provider available without a `providers` entry (see provider discovery above). It does not select a model, and it does not pin a non-default `base_url` or explicit auth: put those in `voidcode.toml`. Provider credentials are captured when a revision is admitted and restored from its private snapshot on restart. To adopt a changed key, export it before starting the core process and invoke `reload`; changing another shell's environment does not affect an already-running core.

The normal turn path streams and is single-attempt. Once a provider dispatch has started, a failure is reported rather than retried or rerouted to another provider/model; the runtime retry policy applies to non-streaming provider implementations. No fallback provider or model is configured automatically.

### Web search APIs

The bundled `web_search` tool selects the first available backend in this order (`web_fetch` snapshots reuse the same process environment; no new config keys):

| Backend | Environment variables |
|---|---|
| Exa | `EXA_API_KEY` |
| Tavily | `TAVILY_API_KEY` |
| Brave | `BRAVE_API_KEY` |
| DeepSeek | `DEEPSEEK_API_KEY` |
| TinyFish | `TINYFISH_API_KEY` |
| Kagi | `KAGI_API_KEY` |
| Firecrawl | `FIRECRAWL_API_KEY`; `FIRECRAWL_BASE_URL` (or `FIRECRAWL_API_URL`) selects a self-hosted endpoint and also enables keyless use. |
| SearXNG | `SEARXNG_ENDPOINT`; optional `SEARXNG_BASIC_USERNAME` + `SEARXNG_BASIC_PASSWORD`, or `SEARXNG_TOKEN` for bearer authentication. Basic authentication takes precedence when both fields are set. |
| Jina | Optional `JINA_API_KEY`; the final fallback supports keyless use at low volume. |

These are read directly from the core process environment by the web plugin, independently of the model provider credentials in the revision snapshot.

## Plugins are trusted code

There is no trust flag, no manifest, and no sandbox: configuring a plugin id
means loading that source as code equal to the application, in the core
process. A restart imports the *current* source with the *recorded*
configuration; `reload` re-admits the *live* configuration as a new
generation in-session.

Changed configuration is never admitted implicitly: a restart restores the
persisted revision's recorded configuration and private snapshot. To move to
different code, stop the process and start the new installation against the
same workspace and state directory; to move to different configuration, edit
`voidcode.toml` and run `reload`.

## State Directory

Core state lives outside the workspace, at:

```text
$XDG_STATE_HOME/voidcode/<sha256-of-the-workspace-path>/
```

(on Unix, an unset, empty, or relative `XDG_STATE_HOME` falls back to `~/.local/state`). It contains:

- `voidcode.db` — sessions, append-only events, checkpoints, revisions, FTS5 search index, and confirmation records (schema v14);
- `.state-lock` — shared Core and exclusive maintenance leases;
- `private/<revision>.json` — the 0600 configuration snapshot for one revision, the only place provider credentials are stored;
- `artifacts/` — content-addressed tool-output artifacts owned by the core;
- `process-spool/` — managed process output and related files;
- `logs/voidcode.log` — rotating standard-library process log (`0600`), configured via `VOIDCODE_LOG_LEVEL`, `VOIDCODE_LOG_FORMAT` (`text` or `json`), and `VOIDCODE_LOG_FILE`.

`--state-dir PATH` overrides the derived directory. The state directory must not be inside the workspace: the core refuses a state directory that the workspace's file tools could write to.

Run `voidcode state list` to map stored workspace paths to their state directories, including missing projects. This reads the existing default hash directories in place; it neither creates an index nor opens private credentials. For a custom directory use `voidcode --state-dir PATH state list`.

After a rename, list, search, show, or export retained sessions with **the original recorded path**, e.g. `voidcode -C /old/project session export latest --format md`. The old directory need not exist. The new workspace does not inherit the old workspace's approvals, configuration, or tools; this recovery is read-only and never merges histories.

Sessions are per-workspace: `voidcode session list` and `voidcode session show` only report sessions whose stored workspace matches, and a session belonging to another workspace is refused.
`voidcode session list` reads the last committed state directly from SQLite, so it works alongside a running Core or without a usable configuration. A fresh workspace returns an empty list. Pending startup recovery takes effect the next time a command opens the Core.

`voidcode session archive SESSION` hides a settled branch and its delegated children from the default session list. Use `voidcode session list --include-archived` to find it and `voidcode session show SESSION` to inspect its history. `voidcode session unarchive SESSION` restores access for work. Archived branches retain their queued work, which becomes eligible again after restoration. A branch with active work must settle first. Rewind forks remain independent branches. The CLI mutations require an offline workspace. Use `/session archive [id]` and `/session unarchive [id]` inside a running TUI.

`voidcode session prune-plan SESSION` reads one SQLite snapshot for an archived branch. The JSON reports session and event counts, stored event payload bytes, and blockers such as pending work, resumable checkpoints, and rewind history. The plan checks persisted IDs across surviving workspaces, resource links in retained state and artifacts, and ownership of targeted session-local scratch. Linked or otherwise unsafe scratch paths block pruning; repair them before retrying. In the TUI, use `/session prune-plan [id]` to see the same blockers.

`voidcode session prune SESSION --confirm` permanently removes the archived branch's history and session-owned rows. It takes the exclusive state directory lease and recomputes blockers in the write transaction. It leaves a minimal receipt that reserves the branch's old IDs and makes retrying the same command safe. It cleans only the exact branch members' validated scratch directories, pinning their identities before changing history. If history is pruned but scratch cleanup cannot safely finish, the receipt warns about the remaining scratch; inspect it and preview `voidcode state gc` before cleanup. Repeating a prune does not silently clear replacement scratch. Use `voidcode state compact` to reclaim SQLite pages after pruning.

`voidcode state usage` reports file counts and logical bytes for the whole state directory. It includes SQLite sidecars, artifacts, process spool, and other files. It skips symbolic links and reports SQLite free-page bytes separately. An absent state directory produces an empty report without creating the directory.

Add `--artifact-references` to check whether filenames of stored CAS blobs appear in persisted SQLite content, including historical plugin state and sessions belonging to any workspace in the database. Artifact sidecars contribute to directory totals. The mention counts cover CAS blobs only. The report samples files separately from the SQLite snapshot. A settled database is inspected without creating WAL/SHM files. A normal live read can recreate SQLite sidecars if the last writer closes during inspection; database file sizes are sampled after the read, and concurrent activity can change the totals. Stop all Cores sharing the directory for a settled, repeatable report. A blob with no observed database mention can still be referenced by another artifact or a write in progress.

`voidcode state compact` runs SQLite VACUUM with an exclusive lease on the entire state directory. Close Core processes for all workspaces sharing that directory before running it. The JSON reports SQLite page bytes before and after compaction and whether SQLite finished checkpointing the WAL. An open read-only snapshot can defer the checkpoint. The command preserves session history and queue order.

`voidcode state gc` previews orphan session-local scratch directories, unreachable CAS blobs and media sidecars. It traces textual digest references from persisted SQLite records, regular state files, and reachable artifacts across every workspace that shares the directory. A stored artifact with opaque dependencies must retain their digests in a durable textual reference. Add `--spool-age-days DAYS` to include unreferenced managed process log groups whose newest file is at least that age. Preview includes artifacts whose last references would be removed by this cleanup; confirmed cleanup scans the files that actually survive rather than assuming deleted names stay absent. Receipts include scratch directory, artifact and spool group counts and regular-file sizes (not an estimate of filesystem block reclamation). `--confirm` recomputes the plan under the exclusive state directory lease and skips log groups with open writer handles. The core-owned local scratch root and each session directory must be real directories, not links or junctions; relocate the state directory itself if needed. Local scratch cleanup refuses linked roots, does not traverse linked children, and pins directories before recursively clearing their contents; if the platform cannot remove directories without following replacement links, it refuses orphan scratch removal rather than risking an outside directory.

## Legacy State

This build opens schema v14. Earlier databases, including v13, are refused without changes.

## Plugin-only architecture

The core has no built-in tools or fallback providers: files, execution, and model providers are ordinary plugins. Disabling `files`, `exec`, or `providers` genuinely disables those model-facing capabilities without fallback. `user_shell` is an independent human shell surface: disabling `exec` removes the model-facing shell/background tools but not the `!` escape; disable both to remove shell execution.

Omitting `[plugins]` keeps the default set (`BUNDLED_PLUGIN_IDS`). To disable
all bundled plugins, set `enabled = false` for each default id in `bootstrap.py`.
A zero-plugin core manages sessions and SQLite persistence only. The optional
`ssh` plugin takes `host` plus optional `user`, `port`, `identity_file`,
`known_hosts_file`, `connect_timeout`, `default_cwd` and `read_only` per alias.

## Model catalog updates

Model specifications and base rates are generated from the official
[models.dev API](https://models.dev/api.json), rather than edited model by model.
Run `uv run python scripts/generate_model_catalog.py` to refresh the packaged
snapshot; `--source api.json` accepts a saved official response for reproducible
offline generation. Missing source facts remain unknown. The application reads
the packaged snapshot and does not need network access for catalog lookup.

`.github/workflows/update-model-catalog.yml` runs daily and can also be triggered
manually. It validates the generated data and provider behavior, then creates or
updates one catalog refresh PR. GitHub Actions must be allowed to create PRs in
the repository settings. No automatic merge is configured. Protocol identifiers also come from upstream model/provider metadata.
Thinking effort/none/interleaved fields are also generated upstream; only SDK
parameter spellings and budget conversions remain as local protocol defaults. Long-context price tiers are generated
from the same models.dev response as each model's base rates.
