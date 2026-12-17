# Testing Policy

VoidCode uses Python tests (`pytest`) orchestrated by `mise` to defend core contracts, plugin boundaries, execution lifecycles, and user-facing behavior.

Ruff lint covers source and test Python: `mise run lint` checks `src`, `scripts`,
`examples` and `evals`, while `mise run test:lint` checks `tests`. `mise run typecheck`
runs ty on `src` and `evals`. A baseline `ty check src tests` emitted 2,396
test diagnostics; gradual typing remains future work and is not suppressed.
Commit hooks lint and format only the selected Python files. `pre-commit run
--all-files`, CI, and `mise run check` retain their project-wide check scopes;
the ty hook still checks `src` as a whole.

## Optional plugin checks

The default suite uses scripted forge responses, parser fixtures and supervised
test processes. `tests/integration/test_optional_context_plugins.py` exercises
resource access in plan mode, token redaction and approval denial with a local
provider. No forge login is required.

For real parser and headless browser checks, install the optional dependencies
once. The Chromium test serves a local form and runs only with an explicit
`PLAYWRIGHT_BROWSERS_PATH`. The parser check uses cached Python and TypeScript
grammars. Both tests can run offline after installation.

```sh
uv sync --extra dev --extra syntax --extra browser
uv run python -c 'import tree_sitter_language_pack as pack; pack.download(["python", "typescript"])'
export PLAYWRIGHT_BROWSERS_PATH="$HOME/.cache/ms-playwright"
uv run python -m playwright install chromium --only-shell
uv run pytest tests/unit/plugins/test_browser.py tests/unit/plugins/test_repo_map.py
```

## Test Suite Structure

Python coverage is organized around the core and its plugin seam:

- **Unit tests (`tests/unit/`)**:
  - `tests/unit/core/`: core behavior — activation, storage schema and append semantics, runtime lifecycle, process leases, pre/post-tool gates, lifecycle hooks, read observations and model projections, overlays, request windows, delegation bounds, nested tools, history rendering, transcript contracts, generation edges, bundled-source boot, and CLI/TUI seams (`test_cli_arguments.py`, `test_tui_stream_cancel.py`).
  - `tests/unit/plugins/`: bundled plugin behavior asserted through each plugin's declared tools and commands — files, exec, web, providers (catalog, dispatch, reasoning/auth/streaming contracts, panels, lifecycle, usage), todo, skills, review, delegation, agent profiles, btw, compaction, hooks, user_shell, and goal. `ast_grep` has contract tests plus real-binary coverage skipped only when the `ast-grep` executable is absent. `mcp` has dedicated configuration/schema/tool-source/resource/template/prompt/notification tests and real SDK stdio/HTTP integration coverage for native tool projection, resource listing/reading, prompt rendering, list-change refresh, shutdown, startup failure and core admission. `test_dynamic_tools.py` covers the generic session-scoped tool-source contract, catalog pinning, collisions, and approval binding changes. `lsp` is covered by `tests/unit/plugins/test_lsp_managed.py` and `tests/integration/test_lsp_managed.py`.
  - `tests/unit/sdk/`: the shared contracts — command/tool/view models, strict codec behavior, history page bounds, and the import-direction guard that keeps the SDK free of implementation dependencies.
  - `tests/unit/test_core_tui.py`: the TUI's view widgets plus the app loop over stub clients — on-demand views, command results, decision gates, and reconnect. `tests/unit/core/test_tui_stream_cancel.py` proves quit/switch cancels a real idle HTTP follow stream with generation isolation. Automated PTY coverage uses the stdlib harness; manual real-terminal acceptance is described below.
- **Integration tests (`tests/integration/`)**: multi-component workflows over a real core and real storage:
  - `tests/integration/test_core_activation.py`, `test_core_governance.py`, `test_core_transport.py`, `test_core_vertical.py`, `test_core_first_boot.py`, plus facts (`test_sdk_facts.py`), transcript (`test_transcript.py`), optional queries (`test_optional_workspace_queries.py`), and the tally example (`test_tally_example.py`).
  - `tests/integration/test_*_plugin.py`: one end-to-end suite per product plugin (btw, compaction, delegation, goal, hooks, plan, review, skills, todo, user_shell, mcp, lsp).

## Core Testing Principles

1. **Assert Observable Behavior**:
   Prefer durable events and state, tool results, command results, rendered views, bounds, and error behavior over snapshots of implementation details. Do not port assertions on legacy wire payload shapes, legacy database rows, or paint sequences.

2. **Keep Fixtures Behavioral**:
   A collaborator fixture should drive a meaningful consumer path; its call count or forwarded arguments alone do not establish coverage.

3. **Drive Providers Through a Loopback**:
   `tests/provider_loopback.py` runs a real OpenAI-compatible HTTP server on `127.0.0.1` with canned replies and records every request body, header set, and response. Core and plugin suites point the real `providers` plugin (provider name `endpoint`) at that endpoint: no provider credentials are needed, and the exercised path is the genuine wire adapter rather than a stub. Tests using the loopback are the default for provider behavior. The loopback must stay wire-faithful on the streaming path: when a request asks with `stream_options.include_usage`, the scripted `usage` block is forwarded as a terminal usage-only SSE chunk (`choices: []`), verbatim — a scripted `usage=None` sends no chunk so unknown usage stays unknown, and a reported `0` stays a `0`, never a default. Service fakes must match the current SDK constructors they mirror; a stale kwarg fails every test using the fixture at setup.

4. **Exercise Plugins Through Their Public Surface**:
   Plugin tests admit the plugin and invoke its declared tools/commands, so the same registration, argument schema, effect classification, and service surface a user gets is what the test covers.

5. **Run Deterministically**:
   No test may reach the outside world by accident. Standard runs require no network and no external binaries.

## Offline Guards (`tests/conftest.py`)

`tests/conftest.py` installs autouse fixtures that keep the suite deterministic:

- **`_deny_live_sockets`**: fails immediately on any real non-loopback socket connect (including `ssl.SSLSocket`). Loopback stays open, because integration tests run real HTTP servers there; AF_UNIX sockets stay open too. Plugin code runs in the core process, so this guard covers the test and core processes alike; a plugin's own network use is the declared `network` effect, exercised against loopback endpoints.
- **`_isolated_xdg_runtime_dirs`**: gives each test its own `XDG_STATE_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME`, and `LOCALAPPDATA`, so core state never leaks between tests or into the developer's directories.
- **`allow_live_network`**: the explicit opt-out. Only a test whose subject *is* the live network may request it.

Two former guards — live model discovery and the doctor's external `<tool> --version` probes — were deleted together with those subjects; provider coverage now runs offline through the loopback and declared configuration instead.

## Fixtures

- `tests/fixtures/reload_plugin.py` and `tests/fixtures/s5_plugin.py` are small external plugins used to prove admission, activation, state validation, deactivation, and service surfaces without shipping product code.
- `tests/fixtures/core_factory.py` centralizes real-core/loopback setup and teardown; prefer it over new local fixture copies.
- `tests/fixtures/cli.py` runs the real CLI entrypoint in-process for ordinary command tests. Tests that prove crash, restart, or process-isolation boundaries launch subprocesses directly.
- `tests/fixtures/tui_pty.py` provides the stdlib PTY harness, `tests/fixtures/tui_stubs.py` centralizes `StubTerminal`/`StubClient` and event/frame helpers for TUI unit suites, and `tests/fixtures/artifact_scene.py` is the Python-only artifact scene used by TUI acceptance.
- `OpenAILoopbackServer` uses a short `serve_forever` poll interval so repeated test-server teardown does not pay the stdlib's 0.5-second default wait.

## Running Tests

```bash
# Full gate: source lint, test lint, typecheck, and Python tests
mise run check

# Same hooks the commit gate runs
uv run pre-commit run --all-files

# Python suite
mise run test
mise run test:coverage
```

`mise run test` and `mise run test:coverage` use eight xdist workers. Use the direct serial command below when debugging.

Or run `pytest` directly:

```bash
# The whole suite in parallel with slow cases reported
uv run python -X utf8 -m pytest -n 8 --durations=20

# Serial run when debugging xdist-only failures
uv run python -X utf8 -m pytest -n 0

# One tier
uv run python -X utf8 -m pytest tests/unit/core/
uv run python -X utf8 -m pytest tests/integration/test_core_transport.py

# One file
uv run python -X utf8 -m pytest tests/unit/plugins/test_files.py
```

## Manual & Acceptance Verification

- **CLI acceptance**: with a workspace that has a valid `voidcode.toml` and a reachable provider, run `uv run python -m voidcode run "read README.md"`; then inspect with `... sessions` and `... show <session_id> --events`.
- **TUI acceptance**: `uv run python -m voidcode` (bare) in a real terminal exercises the inline composer, overlays, and commit-once scrollback; the same binary with `--server http://127.0.0.1:<port> --token <token>` exercises the remote client path. The automated form is a stdlib PTY smoke (real TUI binary, genuine providers loopback, external smoke plugin): it drives explicit views, form submit with exact-read prefill, choices dispatch, command confirmation allow, native approval allow with file effects, a second turn, quit/relaunch with no duplicate replay — locally (embedded client) and remotely (serve + WebSocket RPC). Both modes must show all markers plus `smoke_out.txt == "pty-hello"`, `smoke_confirmed.txt == "confirmed"`, and matching durable approval/confirmation decided pairs in SQLite.
- **Transport acceptance**: `uv run python -m voidcode serve --port 8000`, then `curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/health`.

RPC migration acceptance lives in `tests/integration/test_core_rpc.py`: real
WebSocket authentication and schema, retired HTTP route refusal, strict errors
and batches, concurrent cancellation, disconnect without mutation replay, and
bounded subscriptions with acknowledged cursors. `test_session_client_conformance.py`
drives the same SDK behavior locally and remotely.
