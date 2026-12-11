"""Catalog acquisition failures stay visible and recoverable across every UI entry point."""

from __future__ import annotations

from tests.fixtures.tui_stubs import StubClient as _BaseStubClient
from tests.fixtures.tui_stubs import StubTerminal as _StubTerminal
from voidcode.sdk._client_common import (
    HealthStatus,
    SessionRow,
)
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor
from voidcode.sdk.views import ChoiceOption, ChoicesViewData, FormField, FormViewData
from voidcode.tui import catalog
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveChoices, InteractiveForm


class _FlakyClient(_BaseStubClient):
    def __init__(self) -> None:
        super().__init__()
        self.fail = True
        self.descriptors: tuple[CommandDescriptor, ...] = ()

    def health(self) -> HealthStatus:
        # Undriven: refresh_health drops failures, preserving the old missing-method behavior.
        raise NotImplementedError("health refresh is not driven by this stub")

    def command_catalog(self) -> CommandCatalog:
        if self.fail:
            raise RuntimeError("server unavailable")
        return CommandCatalog(revision_id="rev-2", commands=self.descriptors)

    def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
        return [
            SessionRow(
                session_id="s1",
                workspace="/ws",
                status="idle",
                active_revision_id="rev-1",
                run_id=None,
                turn=0,
                last_event_sequence=0,
            )
        ]


def _app(client: _FlakyClient | None = None) -> tuple[CoreTuiApp, _StubTerminal, _FlakyClient]:
    terminal = _StubTerminal()
    stub = client or _FlakyClient()
    app = CoreTuiApp(stub, session_id="s1", terminal=terminal)
    return app, terminal, stub


def _assert_unavailable(app: CoreTuiApp) -> None:
    assert app.status_line == "Catalog unavailable: server unavailable (retry)"


def test_failed_slash_submission_keeps_the_exact_draft() -> None:
    app, terminal, _ = _app()
    app.composer.set_text("/status now")
    app._handle_composer_key(Key("enter"))
    assert app.composer.value == "/status now"
    _assert_unavailable(app)


def test_failed_completion_reports_without_touching_the_draft() -> None:
    app, terminal, _ = _app()
    app.composer.set_text("/st")
    app._sync_input_completion()
    assert app.composer.value == "/st"
    _assert_unavailable(app)


def test_failed_catalog_shortcut_reports_instead_of_doing_nothing() -> None:
    app, terminal, _ = _app()
    app._handle_composer_key(Key("alt+g"))
    _assert_unavailable(app)


def test_failed_prefix_submission_and_schema_are_visible() -> None:
    app, terminal, _ = _app()
    app.composer.set_text("!ls")
    app._handle_composer_key(Key("enter"))
    assert app.composer.value == "!ls"
    _assert_unavailable(app)
    app.status_line = ""
    assert app._action_schema("demo.set") is None
    assert app.status_line.startswith("Catalog unavailable:")


def test_failed_form_load_keeps_the_form_and_reports_inline() -> None:
    app, terminal, _ = _app()
    form = InteractiveForm(FormViewData(fields=(FormField(name="value", label="Value"),), action="demo.set", load_action="demo.load"))
    app._maybe_load_form_data(form)
    assert form.load_error is not None and "Catalog unavailable" in form.load_error
    _assert_unavailable(app)


def test_failed_overlay_prepare_input_keeps_the_overlay() -> None:
    app, terminal, _ = _app()
    overlay = InteractiveChoices(
        ChoicesViewData(options=(ChoiceOption(id="one", label="One"),), action="demo.set", prepare_input=True),
        revision_id="rev-1",
    )
    app.state.overlays.show(overlay)
    app._handle_overlay_key(Key("enter"))
    assert app.active_overlay is overlay
    _assert_unavailable(app)


def _settle(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    assert app._work.wait_idle(timeout=timeout)
    for _ in range(20):
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
    raise AssertionError("background TUI frames did not settle")


def test_sessions_report_catalog_failure_without_raising() -> None:
    app, terminal, _ = _app()
    app._show_sessions()
    _settle(app)
    assert app.status_line.startswith("Catalog unavailable:")
    app.status_line = ""


def test_successful_reload_clears_the_failure_and_restores_completion() -> None:
    app, _, client = _app()
    assert catalog.get(app, retry=True) == ()
    _assert_unavailable(app)
    client.fail = False
    client.descriptors = (CommandDescriptor(name="status", owner="core", description="Show status"),)
    assert [entry.name for entry in catalog.get(app, retry=True)] == ["status"]
    assert app.catalog_revision == "rev-2"
    assert app.state.catalog_error is None
    app.status_line = ""
    app.composer.set_text("/st")
    app._sync_input_completion()
    assert app.composer.completion == ("/state-gc", "/status")
    assert not app.status_line
