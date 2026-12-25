"""Consumer tests for the generic CLI + HTTP transport."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import uvicorn

from tests.fixtures.cli import run_cli
from tests.fixtures.core_factory import loopback_server as _provider
from tests.fixtures.narrowing import as_mapping, as_sequence, at_path
from tests.fixtures.network import free_port
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from tests.rpc_client import request as _request
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS
from voidcode.config import dumps_toml
from voidcode.transport.http import create_core_app

_HELLO_ID = "hello-state"


def _hello_plugin_source(root: Path, *, with_context: bool = False) -> None:
    """Third-party hello-state fixture: commands + view, optionally context + observer (frozen 2/3-arity API)."""
    root.mkdir(parents=True, exist_ok=True)
    extra_imports = "from voidcode.sdk.hooks import ContextContribution, FactObserver, UsageFact\n" if with_context else ""
    extra_callbacks = (
        """

def hello_context(ctx, services):
    state, _ = services.get_state("session")
    greeting = (state or {}).get("greeting", "default")
    return ContextContribution(content=f"HELLO_STATE={greeting}")


def hello_observer(fact, ctx, services):
    if isinstance(fact, UsageFact):
        state, version = services.get_state("session")
        seen = int((state or {}).get("usage_facts_seen", 0))
        merged = dict(state or {})
        merged["usage_facts_seen"] = seen + 1
        services.replace_state(merged, expected_version=version, scope="session")
"""
        if with_context
        else ""
    )
    factory_tail = ', context=hello_context, observer=FactObserver(hello_observer, kinds=("usage",))' if with_context else ""
    code = '''"""Ordinary third-party plugin: durable greeting with a gated action."""

from __future__ import annotations

from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import command
from voidcode.sdk.commands import CommandResult
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import ToolEffect
from voidcode.sdk.views import StatusViewData, ViewContent, view


@command(
    name="hello_set",
    description="Set the durable greeting.",
    args=JsonArguments({"type": "object", "properties": {"greeting": {"type": "string"}}}),
    effects=frozenset({ToolEffect.WRITE}),
    busy_gate=False,
)
def hello_set_command(args, *, invocation, services):
    greeting = invocation.arguments.get("greeting", "hello")
    state, version = services.get_state("session")
    merged = dict(state or {})
    merged["greeting"] = greeting
    services.replace_state(merged, expected_version=version, scope="session")
    services.stage_event("greeting_set", {"greeting": greeting})
    services.enqueue_continuation({"action": "greet_followup", "greeting": greeting})
    return CommandResult(status="ok", output=f"Set greeting to: {greeting}")


@command(
    name="hello_get",
    description="Read the durable greeting.",
    args=JsonArguments({"type": "object", "additionalProperties": False}),
    effects=frozenset({ToolEffect.READ}),
    busy_gate=False,
)
def hello_get_command(args, *, invocation, services):
    state, version = services.get_state("session")
    greeting = (state or {}).get("greeting", "none")
    usage_facts_seen = (state or {}).get("usage_facts_seen", 0)
    data = {"greeting": greeting, "version": version, "usage_facts_seen": usage_facts_seen}
    return CommandResult(status="ok", output=f"Current greeting: {greeting}", data=data)


@command(
    name="hello.detail",
    description="Read greeting details.",
    args=JsonArguments({"type": "object", "additionalProperties": False}),
    effects=frozenset({ToolEffect.READ}),
    busy_gate=False,
)
def hello_detail_command(args, *, invocation, services):
    state, version = services.get_state("session")
    greeting = (state or {}).get("greeting", "none")
    return CommandResult(status="ok", data={"greeting": greeting, "version": version})


@command(
    name="gated_action",
    description="Gated action requiring an idle session.",
    args=JsonArguments({"type": "object"}),
    effects=frozenset({ToolEffect.WRITE}),
    busy_gate=True,
)
def gated_command(args, *, invocation, services):
    return CommandResult(status="ok", output="Executed gated action")


@view(name="hello_view")
def hello_view(session_id, services):
    state, _ = services.get_state("session")
    greeting = (state or {}).get("greeting", "default")
    return ViewContent("Hello View", StatusViewData("greeting", greeting))


def create_plugin(config):
    return Plugin(commands=(hello_set_command, hello_get_command, hello_detail_command, gated_command), views=(hello_view,)FACTORY_TAIL)
'''
    code = code.replace(
        "from voidcode.sdk.commands import CommandResult\n",
        "from voidcode.sdk.commands import CommandResult\n" + extra_imports,
    )
    code = code.replace(
        "def create_plugin(config):", extra_callbacks + "\ndef create_plugin(config):" if with_context else "def create_plugin(config):"
    )
    code = code.replace("FACTORY_TAIL", factory_tail)
    (root / "__init__.py").write_text(code, encoding="utf-8")


def _configure(workspace: Path, server: OpenAILoopbackServer, source: Path, **policy: object) -> None:
    plugins: dict[str, object] = {name: {"enabled": name in {"providers", "files"}} for name in BUNDLED_PLUGIN_IDS}
    plugins[_HELLO_ID] = {"path": str(source)}
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/exact-model"},
        "policy": policy or {"approval_mode": "yolo"},
        "providers": {"endpoint": {"api_key": "loopback-secret-not-for-storage", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
        "plugins": plugins,
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")


def _turn(*calls: dict[str, object], output: str | None = None, usage: dict[str, object] | None | bool = True) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "reasoning_content": "authentic loopback reasoning", "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
        usage=usage,
    )


_CLI_REVISION_CACHE: dict[tuple[Path, Path], str] = {}


def _cli(workspace: Path, state: Path, *arguments: str, code: int = 0) -> dict[str, object]:
    arguments = _with_displayed_revision(workspace, state, arguments)
    status, stdout, stderr = run_cli(workspace, state, *arguments)
    assert status == code, stdout + stderr
    return json.loads(stdout)  # type: ignore[return-value]


def _with_displayed_revision(workspace: Path, state: Path, arguments: tuple[str, ...]) -> tuple[str, ...]:
    """Supply the catalog revision a real client would have displayed.

    Invoke/confirm require the revision the client saw; these tests act as that
    client, so they read the catalog first and echo its revision verbatim.
    """
    if arguments[:2] not in (("rpc", "invoke"), ("rpc", "confirm")) or "--expected-revision" in arguments:
        return arguments
    key = (workspace, state)
    revision = _CLI_REVISION_CACHE.get(key)
    if revision is None:
        catalog_status, catalog_stdout, catalog_stderr = run_cli(workspace, state, "rpc", "catalog")
        assert catalog_status == 0, catalog_stdout + catalog_stderr
        revision = str(json.loads(catalog_stdout)["revision_id"])
        _CLI_REVISION_CACHE[key] = revision
    return (*arguments, "--expected-revision", revision)


@contextmanager
def _listening_http(workspace: Path, state: Path, token: str) -> Generator[str]:
    app = create_core_app(workspace=workspace, state_dir=state, bearer_token=token)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 20
    base = f"http://127.0.0.1:{port}"
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                break
        except OSError as exc:
            if time.monotonic() > deadline:
                raise TimeoutError("listening HTTP server never opened its port") from exc
            time.sleep(0.05)
    try:
        yield base
    finally:
        server.should_exit = True
        worker.join(timeout=10)


def _http_request(
    base: str, method: str, path: str, *, token: str | None = None, body: object = None, origin: str | None = None
) -> tuple[int, bytes]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    if origin is not None:
        request.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class _QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        _ = format, args


def test_cli_show_rescues_history_with_broken_config_and_broken_plugin(tmp_path: Path) -> None:
    """Rescue: show reads durable history even when config/plugins cannot load."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([_turn(output="done")]) as server:
        _configure(workspace, server, source)
        ran = _cli(workspace, state, "run", "hello", "--session", "rescue-1")
        assert ran["status"] == "completed"
    # Break both the config and the plugin source after history exists.
    (workspace / "voidcode.toml").write_text("[not valid toml", encoding="utf-8")
    (source / "hello_plugin.py").write_text("raise RuntimeError('broken plugin')\n", encoding="utf-8")
    assert (state / "voidcode.db").is_file()
    shown = _cli(workspace, state, "session", "show", "rescue-1", "--events")
    assert shown["session_id"] == "rescue-1"
    assert shown["status"] == "completed"
    assert any(as_mapping(event)["type"] == "core.user_message" for event in as_sequence(shown["events"]))


def test_cli_rejects_malformed_arguments_before_opening_core(tmp_path: Path) -> None:
    """Strict JSON args fail fast; business keys like owner/actor are not blacklisted."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([_turn(output="done")]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "args-1")
        bad = _cli(workspace, state, "rpc", "invoke", "args-1", "hello_set", "--arguments", "{oops", code=1)
        assert "JSON object" in str(bad["error"])
        # owner/actor/policy as *business* argument keys reach the admitted
        # command schema — the client carries no coincidental-name blacklist.
        # The strict hello_get schema rejects the unknown key, and the command
        # reports status=error (exit 1) rather than a client-side block.
        schema_rejected = _cli(workspace, state, "rpc", "invoke", "args-1", "hello_get", "--arguments", '{"owner": "x"}', code=1)
        assert schema_rejected["status"] == "error"
        assert "owner" in str(schema_rejected["error"])


def test_revision_bound_actions_refuse_missing_empty_and_stale_revisions(tmp_path: Path) -> None:
    """Every action echoes the displayed revision; a stale one is refused with no effect."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "rev-1")
        token = "revision-bound-token"
        with _listening_http(workspace, state, token) as base:
            status, body = _request(base, "command.catalog", {}, token=token)
            assert status == 200, body.decode()
            catalog = json.loads(body)
            displayed = catalog["revision_id"]
            assert displayed
            assert any(command["name"] == "hello_set" for command in catalog["commands"])

            # The catalog envelope revision is the session's active revision: one
            # displayed generation, not a per-response guess.
            status, body = _request(base, "session.get", {"session_id": "rev-1"}, token=token)
            assert status == 200, body.decode()
            assert json.loads(body)["active_revision_id"] == displayed

            # The views envelope carries that same captured generation.
            status, body = _request(base, "session.views", {"session_id": "rev-1"}, token=token)
            assert status == 200, body.decode()
            views = json.loads(body)
            assert views["revision_id"] == displayed
            assert "hello_view" in [view["name"] for view in views["views"]]

            # Missing and empty revisions never reach a lookup: 400 invalid_params.
            status, body = _request(
                base, "command.invoke", {"session_id": "rev-1", "name": "hello_set", "arguments": {"greeting": "must-not-land"}}, token=token
            )
            assert status == 400, body.decode()
            assert json.loads(body)["code"] == "invalid_params"
            status, body = _request(
                base,
                "command.invoke",
                {"session_id": "rev-1", "name": "hello_set", "arguments": {"greeting": "must-not-land"}, "expected_revision": ""},
                token=token,
            )
            assert status == 400, body.decode()
            assert json.loads(body)["code"] == "invalid_params"

            # A revision the client did not display is stale: 409, no dispatch.
            status, body = _request(
                base,
                "command.invoke",
                {"session_id": "rev-1", "name": "hello_set", "arguments": {"greeting": "must-not-land"}, "expected_revision": "rev-never-displayed"},
                token=token,
            )
            assert status == 409, body.decode()
            refusal = json.loads(body)
            assert refusal["code"] == "stale_revision"
            assert "stale" in refusal["error"]

            # confirmation rejects the stale revision before it even looks up the
            # stored request id, so an unknown id cannot be probed under a lie.
            status, body = _request(
                base,
                "action.confirm",
                {"session_id": "rev-1", "request_id": "req-not-stored", "decision": "allow", "expected_revision": "rev-never-displayed"},
                token=token,
            )
            assert status == 409, body.decode()
            assert json.loads(body)["code"] == "stale_revision"

            # Nothing refused had an outside effect, and the displayed revision works.
            status, body = _request(base, "command.invoke", {"session_id": "rev-1", "name": "hello_get", "expected_revision": displayed}, token=token)
            assert status == 200, body.decode()
            assert json.loads(body)["data"]["greeting"] == "none"

        # The CLI is the same boundary: a stale revision is refused, not defaulted.
        stale = _cli(workspace, state, "rpc", "invoke", "rev-1", "hello_set", "--expected-revision", "rev-never-displayed", code=1)
        assert "stale" in str(stale["error"])


def test_cli_and_http_share_generic_command_route_with_restart(tmp_path: Path) -> None:
    """Same generic route: CLI set -> HTTP get, durable across restart."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    # One provider port for the whole test: base_url is revision-pinned, so
    # rewriting voidcode.toml with a new endpoint would orphan the session.
    with _provider([]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "shared-1")
        set_result = _cli(workspace, state, "rpc", "invoke", "shared-1", "hello_set", "--arguments", '{"greeting": "persist-me"}')
        assert set_result["status"] == "ok"
        token = "shared-route-token"
        with _listening_http(workspace, state, token) as base:
            # The CLI already exited, so HTTP owns the core now. The HTTP client
            # acts as a real client: it reads the catalog and echoes its revision.
            status, body = _request(base, "command.catalog", {}, token=token)
            assert status == 200, body.decode()
            displayed = json.loads(body)["revision_id"]
            status, body = _request(
                base, "command.invoke", {"session_id": "shared-1", "name": "hello_get", "expected_revision": displayed}, token=token
            )
            assert status == 200, body.decode()
            assert json.loads(body)["data"]["greeting"] == "persist-me"
            status, body = _request(base, "session.views", {"session_id": "shared-1"}, token=token)
            assert status == 200, body.decode()
            views = json.loads(body)["views"]
            hello = next(view for view in views if view["name"] == "hello_view")
            assert hello["data"]["value"] == "persist-me"
        # Cross-restart within the same revision: fresh CLI process reads the
        # same durable state without touching voidcode.toml.
        again = _cli(workspace, state, "rpc", "invoke", "shared-1", "hello_get")
        assert at_path(again, "data", "greeting") == "persist-me"
        # The same admitted command answers to its canonical ID and public path.
        canonical = _cli(workspace, state, "rpc", "invoke", "shared-1", "hello.detail")
        assert at_path(canonical, "data", "greeting") == "persist-me"
        aliased = _cli(workspace, state, "rpc", "invoke", "shared-1", "hello detail")
        assert aliased["data"] == canonical["data"]


def test_busy_gate_matrix_over_real_cli(tmp_path: Path) -> None:
    """Non-gated invoke works during a waiting run; gated invoke is rejected."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    call: dict[str, object] = {
        "id": "call-1",
        "type": "function",
        "function": {"name": "write", "arguments": json.dumps({"path": "out.txt", "content": "x"})},
    }
    with _provider([_turn(call, output=None), _turn(output="resumed")]) as server:
        _configure(workspace, server, source, approval_mode="ask")
        started = _cli(workspace, state, "run", "write a file", "--session", "busy-1", code=2)
        assert started["status"] == "waiting", started
        # Non-gated command still executes and preserves the waiting checkpoint.
        ok = _cli(workspace, state, "rpc", "invoke", "busy-1", "hello_set", "--arguments", '{"greeting": "during-wait"}')
        assert ok["status"] == "ok"
        gated = _cli(workspace, state, "rpc", "invoke", "busy-1", "gated_action", code=1)
        assert "busy" in str(gated["error"]).lower() or "idle" in str(gated["error"]).lower()
        resumed = _cli(
            workspace,
            state,
            "resume",
            "busy-1",
            "--approval-request-id",
            str(at_path(started, "pending_approval", "request_id")),
            "--decision",
            "allow",
        )
        assert resumed["status"] == "completed", resumed


def test_plugin_context_contribution_reaches_the_provider_turn(tmp_path: Path) -> None:
    """Consumer contract: context contributed by a plugin is present in the provider turn.

    The plugin's own captured state is the authority; the provider wire shape is
    checked only for the carrier role, never for a copied echo of the mock body.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source, with_context=True)
    state = tmp_path / "state"
    with _provider([_turn(output="ack")]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "ctx-1")
        set_result = _cli(workspace, state, "rpc", "invoke", "ctx-1", "hello_set", "--arguments", '{"greeting": "ctx-marker-42"}')
        assert set_result["status"] == "ok"

        # The plugin's durable state is the consumer-visible truth for this flow.
        stored = _cli(workspace, state, "rpc", "invoke", "ctx-1", "hello_get")
        assert at_path(stored, "data", "greeting") == "ctx-marker-42", stored

        # A real provider turn happened and the contributed context travelled
        # with it as a system carrier (never as a role=user message).
        assert server.requests, "the run never reached the provider"
        messages = as_sequence(server.requests[0]["messages"], what="messages")
        carriers = []
        for message in messages:
            mapped = as_mapping(message, what="message")
            if "HELLO_STATE=ctx-marker-42" in str(mapped.get("content", "")):
                carriers.append(mapped)
        assert len(carriers) == 1, messages
        assert carriers[0]["role"] == "system", carriers[0]


def test_observer_counts_real_provider_usage_facts(tmp_path: Path) -> None:
    """Penetration: the observer fires once per real provider usage fact and persists its counter."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source, with_context=True)
    state = tmp_path / "state"
    with _provider([_turn(output="one"), _turn(output="two")]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "obs-1")
        first = _cli(workspace, state, "run", "first turn", "--session", "obs-1")
        assert first["status"] == "completed", first
        second = _cli(workspace, state, "run", "second turn", "--session", "obs-1")
        assert second["status"] == "completed", second
        assert len(server.requests) == 2
        stored = _cli(workspace, state, "rpc", "invoke", "obs-1", "hello_get")
        assert at_path(stored, "data", "usage_facts_seen") == 2, stored
        # Loud-failure proof: no observer error was swallowed along the way.
        shown = _cli(workspace, state, "session", "show", "obs-1", "--events")
        assert not [event for event in as_sequence(shown["events"]) if as_mapping(event)["type"] == "core.observer_error"], shown["events"]


def test_continuation_runs_automatically_as_real_followup_work(tmp_path: Path) -> None:
    """Consumer contract: an idle-session command auto-runs its continuation as a real turn."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([_turn(output="followup done")]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "cont-1")
        set_result = _cli(workspace, state, "rpc", "invoke", "cont-1", "hello_set", "--arguments", '{"greeting": "queued"}')
        assert set_result["status"] == "ok"

        # The enqueued continuation is driven by the core itself: a real
        # provider turn ran without any explicit drain request.
        assert len(server.requests) == 1, server.requests
        shown = _cli(workspace, state, "session", "show", "cont-1", "--events")
        types = [as_mapping(event)["type"] for event in as_sequence(shown["events"])]
        assert "core.continuation_started" in types, types
        assert "core.run_completed" in types, types

        # Claim-once: nothing is left to drain afterwards.
        drained_again = _cli(workspace, state, "rpc", "drain", "cont-1")
        assert drained_again["continuations"] == []


def test_basicchat_optional_usage_multi_turn_success(tmp_path: Path) -> None:
    """Basic chat with usage=None across turns succeeds; optional usage does not poison the session."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([_turn(output="first turn output", usage=None), _turn(output="second turn output", usage=None)]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "optional-usage-1")
        first = _cli(workspace, state, "run", "first turn", "--session", "optional-usage-1")
        assert first["status"] == "completed", first
        second = _cli(workspace, state, "run", "second turn", "--session", "optional-usage-1")
        assert second["status"] == "completed", second
        assert len(server.requests) == 2


def test_targeted_cancel_requests_one_session_only(tmp_path: Path) -> None:
    """Cancel for session B reports cancellation_requested without touching session A."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([]) as server:
        _configure(workspace, server, source)
        _cli(workspace, state, "session", "new", "--session", "cancel-a")
        _cli(workspace, state, "session", "new", "--session", "cancel-b")
        token = "cancel-scope-token"
        with _listening_http(workspace, state, token) as base:
            status, body = _request(base, "session.cancel", {"session_id": "cancel-b"}, token=token)
            assert status == 200, body.decode()
            payload = json.loads(body)
            assert payload["session_id"] == "cancel-b"
            assert payload["cancellation_requested"] is False  # idle session owns no active run
            status, body = _request(base, "session.get", {"session_id": "cancel-a"}, token=token)
            assert status == 200, body.decode()
            assert json.loads(body)["status"] == "idle"
            status, body = _request(base, "session.get", {"session_id": "cancel-b"}, token=token)
            assert status == 200, body.decode()
            assert json.loads(body)["status"] == "idle"


def test_malformed_conversational_record_is_a_terminal_error_not_a_null_transcript(tmp_path: Path) -> None:
    """A corrupt user message ends the stream visibly; the sentinel payload never leaks."""
    import sqlite3

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    with _provider([_turn(output="done")]) as server:
        _configure(workspace, server, source)
        ran = _cli(workspace, state, "run", "hello", "--session", "malformed-1")
        assert ran["status"] == "completed"
        shown = _cli(workspace, state, "session", "show", "malformed-1", "--events")
        tip_value = shown["last_event_sequence"]
        assert isinstance(tip_value, int), tip_value
        tip = tip_value
        catalog = _cli(workspace, state, "rpc", "catalog")
        sentinel = "SENTINEL-CREDENTIAL-malformed-probe"
        connection = sqlite3.connect(state / "voidcode.db")
        try:
            payload_text = json.dumps({"content": {"leaked": sentinel}, "eligible_owners": []})
            connection.execute(
                "INSERT INTO session_events(session_id, sequence, run_id, event_type, source, actor, revision_id, payload_json, payload_bytes)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "malformed-1",
                    tip + 1,
                    shown["run_id"] or "run-probe",
                    "core.user_message",
                    "core",
                    "user",
                    catalog["revision_id"],
                    payload_text,
                    len(payload_text.encode("utf-8")),
                ),
            )
            connection.execute("UPDATE sessions SET last_event_sequence = ? WHERE session_id = ?", (tip + 1, "malformed-1"))
            connection.commit()
        finally:
            connection.close()
        token = "malformed-head-token"
        with _listening_http(workspace, state, token) as base:
            status, body = _request(base, "session.subscribe", {"session_id": "malformed-1", "after_sequence": 0}, token=token)
            assert status == 200, body.decode()
            text = body.decode("utf-8")
            assert sentinel not in text and "leaked" not in text
            frames = json.loads(text)
            assert len(frames) == 1, frames
            (error,) = frames
            assert error["kind"] == "error"
            assert f"sequence={tip + 1}" in error["error"] and "core.user_message" in error["error"]


def test_http_api_cors_preflight_401_headers_and_not_found(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = tmp_path / "external"
    _hello_plugin_source(source)
    state = tmp_path / "state"
    token = "cors-token"
    with _provider([]) as server:
        _configure(workspace, server, source)
        with _listening_http(workspace, state, token) as base:
            preflight = urllib.request.Request(base + "/api/health", method="OPTIONS")
            preflight.add_header("Origin", "http://127.0.0.1:5173")
            with urllib.request.urlopen(preflight, timeout=30) as response:
                assert response.status == 204
                assert response.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

            unauthorized = urllib.request.Request(base + "/api/health", method="GET")
            unauthorized.add_header("Origin", "http://127.0.0.1:5173")
            try:
                urllib.request.urlopen(unauthorized, timeout=30)
                raise AssertionError("expected HTTP 401")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401
                assert exc.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

            status, body = _request(base, "command.catalog", {}, token="wrong")
            assert status == 401
            status, body = _request(base, "command.catalog", {}, token=token)
            assert status == 200, body.decode()
            assert token not in body.decode()
            assert any(command["name"] == "hello_set" for command in json.loads(body)["commands"])

            status, body = _http_request(base, "GET", "/api/does-not-exist", token=token)
            assert status == 404
            assert json.loads(body)["code"] == "not_found"
            status, body = _request(base, "session.create", {"unknown_field": 1}, token=token)
            assert status == 400


def test_view_failure_and_recovery_keep_the_registered_identity_over_both_transports(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / ".voidcode" / "plugins" / "flip"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text(
        """from voidcode.sdk import NoArguments, Plugin, ToolEffect, CommandResult, StatusViewData, ViewContent, command, view

@command(name="flip.toggle", description="Toggle the test view", args=NoArguments, effects={ToolEffect.SESSION})
def toggle(args, *, invocation, services):
    state, version = services.get_state("session")
    services.replace_state({"failed": not (state or {}).get("failed", False)}, expected_version=version, scope="session")
    return CommandResult(status="ok")

def render(session_id, services):
    state, _ = services.get_state("session")
    if (state or {}).get("failed", False):
        raise ValueError("temporary fixture failure")
    return ViewContent("Flip", StatusViewData("Flip", "ready"))

def create_plugin(config):
    return Plugin(commands=(toggle,), views=(view(name="status")(render), view(name="flip.qualified")(render)))
""",
        encoding="utf-8",
    )
    state = tmp_path / "state"

    def assert_views(payload: dict[str, object], *, failed: bool, revision: str) -> None:
        assert payload["revision_id"] == revision
        views = [as_mapping(v) for v in as_sequence(payload["views"])]
        contributed = {v["name"]: v for v in views if v["owner"] == "flip"}
        assert contributed.keys() == {"status", "flip.qualified"}
        from voidcode.sdk.views import PluginViewDescriptor

        assert {PluginViewDescriptor.from_payload(v).qualified_name for v in contributed.values()} == {"flip.status", "flip.qualified"}
        assert all(v["view_type"] == ("notice" if failed else "status") for v in contributed.values())
        if failed:
            assert all(as_mapping(v["data"])["level"] == "error" for v in contributed.values())

    _cli(workspace, state, "session", "new", "--session", "flip-local")
    revision = str(_cli(workspace, state, "rpc", "catalog")["revision_id"])
    assert_views(_cli(workspace, state, "rpc", "views", "flip-local"), failed=False, revision=revision)
    assert _cli(workspace, state, "rpc", "invoke", "flip-local", "flip.toggle")["status"] == "ok"
    assert_views(_cli(workspace, state, "rpc", "views", "flip-local"), failed=True, revision=revision)
    assert _cli(workspace, state, "rpc", "invoke", "flip-local", "flip.toggle")["status"] == "ok"
    assert_views(_cli(workspace, state, "rpc", "views", "flip-local"), failed=False, revision=revision)

    _cli(workspace, state, "session", "new", "--session", "flip-rpc")
    token = "flip-test-token"
    with _listening_http(workspace, state, token) as base:

        def snapshot() -> dict[str, object]:
            status, body = _request(base, "session.views", {"session_id": "flip-rpc"}, token=token)
            assert status == 200, body.decode()
            return as_mapping(json.loads(body))

        def toggle_rpc() -> None:
            status, body = _request(
                base,
                "command.invoke",
                {"session_id": "flip-rpc", "name": "flip.toggle", "expected_revision": revision},
                token=token,
            )
            assert status == 200, body.decode()
            assert json.loads(body)["status"] == "ok"

        assert_views(snapshot(), failed=False, revision=revision)
        toggle_rpc()
        assert_views(snapshot(), failed=True, revision=revision)
        toggle_rpc()
        assert_views(snapshot(), failed=False, revision=revision)
