"""Async ``@path`` completion: latest reply only, draft/caret preserved, failures visible."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

import pytest

from tests.fixtures.tui_stubs import StubClient as _BaseStubClient
from tests.fixtures.tui_stubs import StubTerminal as _Terminal
from tests.fixtures.tui_stubs import plain_rows as _plain
from voidcode.capabilities.files.path_queries import PathCompletionEntry, PathCompletionResult
from voidcode.sdk._client_common import CoreClientError
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor, PrefixEntry
from voidcode.sdk.services import QueryContractError, QueryUnavailable
from voidcode.tui import catalog
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.completion import CompletionController
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp


class _PathClient(_BaseStubClient):
    def __init__(self, answers: Mapping[str, Mapping[str, object]] | None = None, *, error: Exception | None = None) -> None:
        super().__init__()
        self.answers = answers or {}
        self.error = error
        self.queries: list[str] = []
        self.sessions: list[str] = []
        self.releases: dict[str, threading.Event] = {}
        self.started: dict[str, threading.Event] = {}
        self.block = True

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=())

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, Any] | None:
        self.sessions.append(session_id)
        query = str(request.get("query", ""))
        self.queries.append(query)
        event = threading.Event()
        self.releases[query] = event
        self.started.setdefault(query, threading.Event()).set()
        if self.block:
            assert event.wait(5), f"query {query!r} was never released"
        if self.error is not None:
            raise self.error
        answer = self.answers.get(query)
        if answer is None:
            answer = PathCompletionResult(
                query=query,
                entries=(PathCompletionEntry(path="src/", kind="directory"), PathCompletionEntry(path="README.md", kind="file")),
                truncated=False,
            ).as_payload()
        return answer


def _app(client: _PathClient) -> tuple[CoreTuiApp, _Terminal]:
    terminal = _Terminal()
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    catalog.cache(app, (), "rev-1")
    return app, terminal


def _type(app: CoreTuiApp, text: str) -> None:
    for char in text:
        app._handle_composer_key(Key(char, text=char))


def _drain_until(app: CoreTuiApp, predicate: Any, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("path completion did not reach the expected state")


def _wait_started(app: CoreTuiApp, client: _PathClient, query: str, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if query in client.started:
            return
        time.sleep(0.005)
    raise AssertionError(f"query {query!r} never started; got {client.queries!r}")


def _settle_all(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
        time.sleep(0.005)
    raise AssertionError("path completion frames did not settle")


def test_completion_is_async_latest_reply_wins_and_draft_is_untouched() -> None:
    client = _PathClient()
    app, terminal = _app(client)
    _type(app, "@")
    assert app.composer.value == "@"
    _wait_started(app, client, "")
    assert app.composer.completion == ()
    client.releases[""].set()
    _drain_until(app, lambda: bool(app.composer.completion))
    assert app.composer.value == "@"
    assert app.composer.cursor == 1
    assert app.composer.completion == ("src/", "README.md", "local://", "artifact://", "skill://")
    assert {"local://", "artifact://", "skill://"}.issubset(app.composer.completion_groups)

    _type(app, "s")
    _wait_started(app, client, "s")
    _type(app, "r")
    assert app.composer.value == "@sr"
    client.releases["s"].set()
    _wait_started(app, client, "sr")
    app._drain_events()
    assert app.composer.completion == ()
    assert app.composer.value == "@sr"
    client.releases["sr"].set()
    _drain_until(app, lambda: bool(app.composer.completion))
    assert app.composer.completion == ("src/", "README.md")
    assert app.composer.value == "@sr"
    assert not _plain(terminal.committed)


@pytest.mark.parametrize("token", ["@sr", "@src/**/never"])
def test_unavailable_query_is_visible_and_leaves_the_draft_alone(token: str) -> None:
    client = _PathClient(error=QueryUnavailable("no admitted plugin answers 'workspace.path_completion'"))
    client.block = False
    app, terminal = _app(client)
    _type(app, token)
    _settle_all(app)
    assert app.composer.completion == ()
    assert app.composer.value == token
    assert _plain(terminal.committed).count("@path completion unavailable") == 1
    # A second failure with identical text does not spam the transcript.
    _type(app, "c")
    _settle_all(app)
    assert _plain(terminal.committed).count("@path completion unavailable") == 1


@pytest.mark.parametrize("token", ["@", "@src/**/never"])
def test_contract_failure_is_typed_and_visible(token: str) -> None:
    client = _PathClient(error=QueryContractError("answer named another query"))
    client.block = False
    app, terminal = _app(client)
    _type(app, token)
    _settle_all(app)
    assert "contract failure" in _plain(terminal.committed).lower()
    assert app.composer.completion == ()
    assert app.composer.value == token


@pytest.mark.parametrize(
    ("token", "query", "depth"),
    [
        ("src/**", "src/", 6),
        ("src/**/ma", "src/ma", 6),
        ("**/srm", "srm", 6),
        ("**", "", 6),
        ("src/ma", "src/ma", 1),
    ],
)
def test_path_completion_request_uses_the_explicit_recursive_trigger(token: str, query: str, depth: int) -> None:
    request = CompletionController.path_request(token)
    assert (request.query, request.depth, request.limit, request.mode) == (query, depth, 50, "prefix")


def test_dismissed_completion_drops_the_inflight_reply() -> None:
    client = _PathClient()
    app, _terminal = _app(client)
    _type(app, "@")
    _wait_started(app, client, "")
    app._handle_composer_key(Key("escape"))
    assert app.composer.value == "@"
    assert app.composer.completion == ()
    client.releases[""].set()
    _settle_all(app)
    assert app.composer.completion == ()
    assert app.composer.value == "@"


def test_resource_query_supersedes_pending_paths_and_skips_cancelled_fuzzy_search() -> None:
    resources: list[str] = []

    class Client(_PathClient):
        def complete_resources(self, session_id: str, query: str, *, limit: int = 50) -> Mapping[str, object]:
            resources.append(query)
            return {"query": query, "entries": [{"uri": "skill://review"}], "truncated": False}

        def preview_resource(self, session_id: str, uri: str) -> Mapping[str, object]:
            return {"uri": uri, "summary": "Review the diff"}

    client = Client({"s": PathCompletionResult(query="s", entries=(), truncated=False).as_payload()})
    app, terminal = _app(client)
    app.composer.set_text("@s")
    app._sync_input_completion()
    _wait_started(app, client, "s")
    _type(app, "kill://rev")
    assert not resources
    client.releases["s"].set()
    _settle_all(app)
    assert client.queries == ["s"]
    assert resources == ["skill://rev"]
    assert app.composer.completion == ("skill://review",)
    assert app.composer.completion_preview == "Review the diff"
    assert not terminal.committed


@pytest.mark.parametrize(
    ("code", "error_type"),
    [
        ("query_unavailable", QueryUnavailable),
        ("query_contract", QueryContractError),
    ],
)
def test_rpc_completion_error_codes_survive_as_typed_errors(monkeypatch: pytest.MonkeyPatch, code: str, error_type: type[Exception]) -> None:
    client = CoreRpcClient("http://127.0.0.1:1")

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise CoreClientError("refused", status_code=404, code=code)

    monkeypatch.setattr(client, "_call", refuse)
    with pytest.raises(error_type):
        client.complete_paths("session", {"query": ""})


def test_session_switch_starts_new_path_completion_while_old_reply_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _PathClient()
    app, _terminal = _app(client)
    _type(app, "@")
    _wait_started(app, client, "")

    monkeypatch.setattr(app, "_start_event_stream", lambda: None)
    app._switch_session("s2")
    app.composer.set_text("@")
    _type(app, "s")
    _wait_started(app, client, "s")
    assert client.sessions == ["s1", "s2"]

    client.releases["s"].set()
    _drain_until(app, lambda: bool(app.composer.completion))
    assert app.composer.completion == ("src/", "README.md")
    assert app.composer.value == "@s"

    client.releases[""].set()
    _settle_all(app)


def test_reconciling_the_same_catalog_keeps_the_shell_choice_ready() -> None:
    path = "note with spaces.txt"
    response = PathCompletionResult(query="note", entries=(PathCompletionEntry(path=path, kind="file"),), truncated=False)
    client = _PathClient({"note": response.as_payload()})
    client.block = False
    app, _terminal = _app(client)
    commands = (CommandDescriptor(name="shell", owner="user_shell", description="Run shell", entry=PrefixEntry("!", "command", "Shell", "posix")),)
    catalog.cache(app, commands, "shell-revision")
    _type(app, "!cat note")
    app._handle_composer_key(Key("tab"))
    _settle_all(app)
    assert app.composer.completion == (path,)

    catalog.cache(app, commands, "shell-revision")
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "!cat 'note with spaces.txt' "
    assert app.composer.completion == ()
