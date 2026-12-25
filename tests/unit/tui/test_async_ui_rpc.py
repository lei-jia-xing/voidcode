"""Session and reload RPCs never block the UI thread; stale replies are dropped."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from tests.fixtures.tui_stubs import StubTerminal as _StubTerminal
from tests.fixtures.tui_stubs import plain_rows as _plain
from voidcode.sdk._client_common import SessionRow
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandResult,
)
from voidcode.sdk.maintenance import ArtifactGarbage, PruneBlocker, PruneBlockerKind, PrunePlan, StateGcPlan
from voidcode.tui import catalog
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveChoices


def _row(session_id: str = "s1") -> SessionRow:
    return SessionRow(
        session_id=session_id,
        workspace="/ws",
        status="idle",
        active_revision_id="rev-1",
        run_id=None,
        turn=0,
        last_event_sequence=0,
    )


class _BlockingClient:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls: list[tuple[str, str]] = []

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=())

    def get_session(self, session_id: str) -> SessionRow:
        return _row(session_id)

    def resolve_session(self, reference: str, *, include_archived: bool = True) -> SessionRow:
        return self.get_session(reference)

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
        self.calls.append(("sessions", "start"))
        self.started.set()
        self.release.wait(5)
        self.calls.append(("sessions", "done"))
        return [_row()]

    def create_session(self) -> SessionRow:
        self.calls.append(("create", "start"))
        self.started.set()
        self.release.wait(5)
        self.calls.append(("create", "done"))
        return _row("s2")


def _app(client: Any) -> tuple[CoreTuiApp, _StubTerminal]:
    terminal = _StubTerminal()
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    catalog.cache(app, (), "rev-1")
    return app, terminal


def _settle(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
        time.sleep(0.005)
    raise AssertionError("background frames did not settle")


def test_loading_status_clears_by_kind_even_when_the_text_differs() -> None:
    app, _ = _app(_BlockingClient())

    app.set_loading_status("Loading the sessions palette...")
    app.clear_loading_status()
    assert app.status_line == ""

    app.status_line = "Error: keep me"
    app.clear_loading_status()
    assert app.status_line == "Error: keep me"


def test_followup_status_clears_by_kind_even_when_the_text_differs() -> None:
    app, _ = _app(_BlockingClient())

    app.set_followup_queued_status("Queued status with arbitrary wording")
    app.clear_followup_queued_status()
    assert app.status_line == ""

    app.status_line = "Error: keep me"
    app.clear_followup_queued_status()
    assert app.status_line == "Error: keep me"


def test_show_sessions_returns_before_the_rpc_and_mounts_afterward() -> None:
    client = _BlockingClient()
    app, _ = _app(client)
    app._show_sessions()
    assert client.started.wait(5)
    assert client.calls == [("sessions", "start")]
    assert app.status_line == "Loading sessions..."
    client.release.set()
    _settle(app)
    assert isinstance(app.active_overlay, InteractiveChoices)
    assert [entry.id for entry in app.active_overlay.view.options] == ["s1"]


def test_session_slash_controls_archive_browse_and_restore() -> None:
    class Client(_BlockingClient):
        row = _row()

        def set_session_archived(self, session_id: str, *, archived: bool) -> SessionRow:
            assert session_id == self.row.session_id
            self.row = replace(self.row, archived_at=100 if archived else None)
            return self.row

        def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
            return [self.row] if include_archived or self.row.archived_at is None else []

        def session_prune_plan(self, session_id: str) -> PrunePlan:
            assert session_id == self.row.session_id
            return PrunePlan(
                session_id,
                100,
                1,
                3,
                320,
                (
                    PruneBlocker(PruneBlockerKind.REWIND_SOURCE, "forked", session_id),
                    PruneBlocker(PruneBlockerKind.UNSAFE_LOCAL_SCRATCH, None, None, "local", "linked root"),
                ),
            )

        def state_gc_plan(self, *, spool_age_days: int | None = None) -> StateGcPlan:
            return StateGcPlan((ArtifactGarbage("a" * 64, 2, 360),))

    app, terminal = _app(Client())
    assert app._dispatch_slash_command("/session archive")
    _settle(app)
    assert "Archived session branch s1" in _plain(terminal.committed)
    assert app._dispatch_slash_command("/session --include-archived")
    _settle(app)
    assert isinstance(app.active_overlay, InteractiveChoices)
    assert "[archived]" in app.active_overlay.view.options[0].label
    assert app._dispatch_slash_command("/session prune-plan")
    _settle(app)
    assert "Prune plan for s1" in _plain(terminal.committed)
    assert "rewind source · forked · s1" in _plain(terminal.committed)
    assert "unsafe local scratch · local · linked root" in _plain(terminal.committed)
    assert "Ready for the offline prune command." not in _plain(terminal.committed)
    assert app._dispatch_slash_command("/session unarchive s1")
    _settle(app)
    assert "Restored session branch s1" in _plain(terminal.committed)
    assert app._dispatch_slash_command("/session search")
    assert "Usage: /session search <query>" in _plain(terminal.committed)
    assert any(opt == "search" for opt, _desc in app._commands.local_argument_choices()["session"])


def test_superseded_session_lookup_cannot_rebind_or_lose_draft() -> None:
    class Client(_BlockingClient):
        def get_session(self, session_id: str) -> SessionRow:
            self.started.set()
            self.release.wait(5)
            return _row(session_id)

    client = Client()
    app, _ = _app(client)
    app.composer.load_history(("previous prompt",))
    app.composer.set_text("unsent")
    epoch = app._generation
    assert app._dispatch_slash_command("/session other")
    assert client.started.wait(5)
    assert app._dispatch_slash_command("/session s1")
    client.release.set()
    _settle(app)
    assert (app.state.session_id, app._generation) == ("s1", epoch)
    assert (app.composer.value, app.composer.history) == ("unsent", ("previous prompt",))


def test_create_session_returns_before_the_rpc_and_switches_afterward(monkeypatch) -> None:
    client = _BlockingClient()
    app, _ = _app(client)
    switched: list[str] = []
    monkeypatch.setattr(app, "_switch_session", lambda target: switched.append(target))
    app._create_session()
    assert client.started.wait(5)
    assert client.calls == [("create", "start")]
    assert switched == []
    client.release.set()
    _settle(app)
    assert switched == ["s2"]


def test_stale_session_frames_never_mount_after_switching() -> None:
    client = _BlockingClient()
    app, _ = _app(client)
    app._show_sessions()
    client.release.set()
    assert app._work.wait_idle(5.0)
    app._follower.new_epoch()
    app._drain_events()
    assert app.active_overlay is None


class _FakeLocalClient(CoreLocalClient):
    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls: list[tuple[str, str, str]] = []

    def invoke_command(
        self,
        session_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        expected_revision: str = "",
    ) -> CommandResult:
        self.calls.append((session_id, name, expected_revision))
        self.release.wait(5)
        return CommandResult(status="ok", data={"to_revision_id": "rev-2"})


def test_model_switch_rewrites_and_reloads_off_the_ui_thread(tmp_path: Path) -> None:
    client = _FakeLocalClient()
    terminal = _StubTerminal()
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    catalog.cache(app, (), "rev-1")
    app._tui_switch_model("model", "openai/gpt-5.2")
    assert app.status_line == "Switching model..."
    assert not any("Model switched" in row for row in terminal.committed)
    client.release.set()
    _settle(app)
    assert client.calls == [("s1", "reload", "rev-1")]
    assert (tmp_path / "voidcode.toml").exists()
    assert "[Model switched: openai/gpt-5.2 (rev rev-2)]" in _plain(terminal.committed)
    assert "Reloaded:" not in _plain(terminal.committed)


def test_model_switch_rolls_back_config_and_clears_status_on_reload_failure(tmp_path: Path) -> None:
    from voidcode.sdk._client_common import CoreClientError

    config_path = tmp_path / "voidcode.toml"
    original = 'schema_version = 1\n\n[model]\nmodel = "old/model"\n'
    config_path.write_text(original, encoding="utf-8")

    class _FailingReloadClient(_FakeLocalClient):
        def invoke_command(
            self,
            session_id: str,
            name: str,
            arguments: Mapping[str, object] | None = None,
            expected_revision: str = "",
        ) -> CommandResult:
            self.calls.append((session_id, name, expected_revision))
            raise CoreClientError("reload rejected", code="reload_failed")

    client = _FailingReloadClient()
    terminal = _StubTerminal()
    app = CoreTuiApp(client, session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    catalog.cache(app, (), "rev-1")
    app._tui_switch_model("model", "openai/gpt-5.2")
    _settle(app)
    assert config_path.read_text(encoding="utf-8") == original
    assert app.status_line == ""
    assert "Model switch failed" in _plain(terminal.committed)


def test_model_switch_removes_newly_created_config_on_reload_failure(tmp_path: Path) -> None:
    config_path = tmp_path / "voidcode.toml"

    class _BadStatusReloadClient(_FakeLocalClient):
        def invoke_command(
            self,
            session_id: str,
            name: str,
            arguments: Mapping[str, object] | None = None,
            expected_revision: str = "",
        ) -> CommandResult:
            return CommandResult(status="error", error="bad reload")

    app = CoreTuiApp(_BadStatusReloadClient(), session_id="s1", terminal=_StubTerminal(), workspace_dir=tmp_path)
    catalog.cache(app, (), "rev-1")
    app._tui_switch_model("model", "openai/gpt-5.2")
    _settle(app)
    assert not config_path.exists()
    assert app.status_line == ""


def test_upgrade_pending_invoke_decrements_commands_in_flight(tmp_path: Path) -> None:
    from voidcode.sdk._client_common import CoreClientError

    class _FencedClient(_FakeLocalClient):
        def invoke_command(
            self,
            session_id: str,
            name: str,
            arguments: Mapping[str, object] | None = None,
            expected_revision: str = "",
        ) -> CommandResult:
            raise CoreClientError("upgrade pending", code="upgrade_pending")

    terminal = _StubTerminal()
    app = CoreTuiApp(_FencedClient(), session_id="s1", terminal=terminal, workspace_dir=tmp_path)
    app._invoke_async("status", {}, "rev-1")
    _settle(app)
    assert app.state.working.commands_in_flight == 0
    assert "draining for an upgrade" in _plain(terminal.committed)


def test_rejected_ask_rpc_clears_pending_status_without_discarding_answer() -> None:
    from voidcode.sdk._ask_models import AskRequest
    from voidcode.sdk.views import FormField
    from voidcode.tui.events import DecisionDoneEvent
    from voidcode.tui.views import InteractiveAsk

    class RejectingClient(_BlockingClient):
        def answer_ask(self, session_id: str, request_id: str, values: Mapping[str, object], *, expected_revision: str) -> None:
            raise ValueError("the request was rejected")

    app, terminal = _app(RejectingClient())
    ask = InteractiveAsk(
        AskRequest(
            request_id="ask-1",
            session_id="s1",
            revision_id="rev-1",
            owner="ask",
            title="Questions",
            questions=(FormField("count", "Count", "integer"),),
            context=(),
            media=(),
            timeout_ms=None,
        ),
        revision_id="rev-1",
    )
    app.state.overlays.show(ask)
    app._handle_input_bytes(b"42\x13")
    _settle(app)
    assert app.active_overlay is ask and ask.values == {"count": "42"}
    assert not app.state.in_flight and app.status_line != "Submitting answers..."
    assert "the request was rejected" in _plain(terminal.committed)

    # An older failed decision must not clear a newer status on this session.
    app.state.in_flight.add("ask-1")
    app.status_line = "Newer status"
    app.event_queue.put(
        DecisionDoneEvent(
            request_id="ask-1",
            session_id="s1",
            generation=app._generation,
            submitted_status_line="Submitting answers...",
        )
    )
    _settle(app)
    assert app.status_line == "Newer status"
    assert not app.state.in_flight
