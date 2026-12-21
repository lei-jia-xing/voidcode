# Testing Policy

VoidCode uses Python tests (`pytest`) orchestrated by `mise` to defend core contracts, plugin boundaries, execution lifecycles, and user-facing behavior.

Ruff lint covers source and test Python: `mise run lint` checks `src`, `scripts`,
`examples` and `evals`, while `mise run test:lint` checks `tests`. The commit
hook, CI and `mise run typecheck` use the same ty scope in `pyproject.toml`.
It covers `src`, `evals`, `scripts`, shared fixtures in `tests/fixtures` and all
SDK contract tests in `tests/unit/sdk`.

## Performance measurements

`mise run bench:perf` runs the [offline benchmark](../scripts/bench_perf.py)
after environment setup. Each group discards one warmup and records seven
samples by default. Use an idle machine, the same interpreter, lockfile and
power settings on both revisions. Avoid concurrent builds and tests.

```sh
uv run --no-sync python scripts/bench_perf.py --repeat 20 --output .evals/before.json
# After changing the implementation, keep the same benchmark and fixture.
uv run --no-sync python scripts/bench_perf.py --repeat 20 --baseline .evals/before.json --output .evals/after.json
uv run --no-sync python scripts/bench_perf.py --group core --repeat 3 --profile .evals/profiles
uv run --no-sync python -m pstats .evals/profiles/core.prof
```

For a direct comparison, point `--baseline-root` at a second trusted checkout
with compatible dependencies. Both checkouts run the current benchmark scripts
in the same Python environment. Only the imported `src/voidcode` tree changes.
Each pair alternates the starting checkout. The report stores both sets of raw
samples and records the reference measurements under `baseline`.

```sh
uv run --no-sync python scripts/bench_perf.py --group cli --group core --repeat 20 \
    --baseline-root ../voidcode-before --output .evals/comparison.json
uv run --no-sync python scripts/bench_perf.py --group history --group history-usage --repeat 20 \
    --baseline-root ../voidcode-before --output .evals/history.json
```

| Group | Timed work |
|---|---|
| `cli` | Complete child process lifetime for an empty interpreter, `--help` and `rpc catalog`. Each command starts a fresh interpreter. OS and bytecode caches may be warm. |
| `core` | Sequential imports, initial admission with a local fixture provider, catalog, session creation, two governed `read` turns in one session, shutdown, then a same-process reopen. The provider checks that each tool's distinct file content reached the next request. |
| `history` (opt-in) | Five consecutive blocks of ten verified `read` turns in one session, excluding startup. Compare the time for turns 41–50 with turns 1–10 to see how the cost changes with history length. The local provider reports no token usage. |
| `history-usage` (opt-in) | The same 50 turns with synthetic token usage. Each of the two provider calls at turn `n` reports `1000 + 50 * n` input tokens and 60 output tokens. This exercises context sizing with a measured request window. |
| `files` | Real `files` dispatch over a fixed 256-file tree with 98,304 lines. Includes a capped glob and full scans for literal and regex-with-context queries. Fixture generation is outside the timer. |
| `runtime` | One transaction with 500 events, selection and decoding of the last 200, and incremental rendering of 40 Markdown updates at simulated 150 ms intervals. |

Imports can move work between startup phases. To measure time to a usable Core,
sum `core.import_cli`, `core.import_bootstrap` and `core.open_fresh` for each
sample in `samples_ms` before computing the median or p95. Check the first
read turn too, since lazy imports can shift costs into the first request.

Both history workloads verify all 100 provider calls and their aggregate
usage outside the timed blocks. The counts are deterministic test inputs
and carry no pricing or tokenizer assumptions. For the full 50-turn duration,
sum the five blocks within a group at each sample index, then take the median
or p95 of those sums. Keep the first and last blocks separate when checking
how much slower a long session becomes.

Repeat `--group` to select multiple groups. Every sample has a private workspace,
home and state directory. The benchmark uses no model credentials. It rejects
failed or incomplete workloads. The JSON report includes raw milliseconds,
environment details, medians and nearest-rank p95 for 20 or more samples.
Positive changes indicate a slowdown. `--json` prints the report, and
`--fail-above 15` with either baseline option exits 1 for median slowdowns over 15%.
Use thresholds only for stable workloads. The profile option runs an extra
pass outside the sample set. Capture a new baseline after fixture or timing
changes, including the move from the older single-sample script.

## Optional system isolation

Ordinary Python tests cover direct execution and the launch contract without
a native build. For the Linux isolation checks, install `bubblewrap` and build
the matching helper from the checkout. Run the same tests against the real
helper using an absolute path.

```sh
mise run build:sandbox
VOIDCODE_SANDBOX_HELPER="$PWD/native/sandbox-adapter/target/release/voidcode-sandbox-helper" \
  uv run python -m pytest -q tests/integration/test_sandbox_backend.py
```

The suite covers exit codes, raw stdin, output limits, cancellation, timeouts,
descendant cleanup, query restrictions, observations and reload. The helper
tests need a host that permits the backend to create its isolation boundary.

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

```bash
# Layered mise tasks
mise run test:unit         # Fast unit suite (tests/unit -n 8)
mise run test:integration  # Integration suite (tests/integration -n 8)
mise run test              # Full suite (-n 8 --dist loadgroup, ~92s on 8 cores)

# Or run pytest directly:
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
