"""Catalog shortcut bindings and conflict handling."""

from __future__ import annotations

from collections.abc import Mapping

from tests.fixtures.tui_stubs import StubClient as _BaseStubClient
from tests.fixtures.tui_stubs import StubTerminal as _StubTerminal
from tests.fixtures.tui_stubs import plain_rows as _plain
from voidcode.sdk.client import CommandCatalog, CommandInputSnapshot
from voidcode.sdk.commands import CommandDescriptor
from voidcode.tui import catalog
from voidcode.tui.formatting import shortcut_bindings as _shortcut_bindings
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp


class _StubClient(_BaseStubClient):
    def __init__(self, descriptors: tuple[CommandDescriptor, ...] = ()) -> None:
        super().__init__()
        self.descriptors = descriptors
        self.inputs: list[tuple[str, str, dict[str, object]]] = []

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=self.descriptors)

    def command_input(
        self,
        session_id: str,
        name: str,
        expected_revision: str,
        *,
        arguments: Mapping[str, object] | None = None,
    ) -> CommandInputSnapshot:
        _ = (session_id, name, expected_revision, arguments)
        raise AssertionError("must not block the UI thread")


def _app(descriptors: tuple[CommandDescriptor, ...]) -> tuple[CoreTuiApp, _StubTerminal, _StubClient]:
    terminal = _StubTerminal()
    client = _StubClient(descriptors)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    catalog.cache(app, descriptors, "rev-1")
    return app, terminal, client


def test_single_claimant_binds_and_reserved_keys_never_bind() -> None:
    bindings, conflicts = _shortcut_bindings(
        (
            CommandDescriptor(name="monitor", owner="p", description="Monitor", has_input=True, default_shortcut="alt+a"),
            CommandDescriptor(name="steal", owner="p", description="Steal", default_shortcut="ctrl+c"),
        )
    )
    assert set(bindings) == {"alt+a"}
    assert bindings["alt+a"].name == "monitor"
    assert conflicts == {}


def test_duplicate_chord_disables_all_claimants() -> None:
    bindings, conflicts = _shortcut_bindings(
        (
            CommandDescriptor(name="one", owner="p", description="One", default_shortcut="alt+a"),
            CommandDescriptor(name="two", owner="p", description="Two", default_shortcut="alt+a"),
        )
    )
    assert bindings == {}
    assert conflicts == {"alt+a": ("one", "two")}


def test_shortcut_routes_through_command_input_without_touching_draft() -> None:
    descriptor = CommandDescriptor(name="monitor", owner="p", description="Monitor", has_input=True, default_shortcut="alt+a")
    app, _, _ = _app((descriptor,))
    app.composer.set_text("keep me")
    caret = app.composer.cursor
    calls: list[tuple[str, dict[str, object]]] = []
    app._prepare_command_input_async = lambda descriptor, *, arguments=None: calls.append((descriptor.name, dict(arguments or {})))
    app._handle_composer_key(Key("alt+a"))
    assert calls == [("monitor", {})]
    assert app.composer.value == "keep me"
    assert app.composer.cursor == caret


def test_shortcut_ignored_under_gates_and_overlays() -> None:
    from voidcode.sdk.views import FormField, FormViewData
    from voidcode.tui.views import InteractiveForm

    descriptor = CommandDescriptor(name="monitor", owner="p", description="Monitor", has_input=True, default_shortcut="alt+a")
    app, _, _ = _app((descriptor,))
    calls: list[str] = []
    app._prepare_command_input_async = lambda descriptor, *, arguments=None: calls.append(descriptor.name)
    app.state.overlays.show(InteractiveForm(FormViewData(fields=(FormField(name="f", label="F"),), action="edit"), revision_id="rev-1"))
    # Overlay branch owns the key: the composer shortcut path never runs.
    app._handle_overlay_key(Key("alt+a"))
    assert calls == []
    assert isinstance(app.active_overlay, InteractiveForm)


def test_catalog_refresh_disables_conflicting_shortcuts_and_names_claimants() -> None:
    monitor = CommandDescriptor(name="monitor", owner="p", description="Monitor", has_input=True, default_shortcut="alt+a")
    app, terminal, _ = _app((monitor,))
    calls: list[str] = []
    app._prepare_command_input_async = lambda descriptor, *, arguments=None: calls.append(descriptor.name)
    app._handle_composer_key(Key("alt+a"))
    assert calls == ["monitor"]

    catalog.cache(
        app,
        (
            CommandDescriptor(name="one", owner="p", description="One", default_shortcut="alt+a"),
            CommandDescriptor(name="two", owner="p", description="Two", default_shortcut="alt+a"),
        ),
        "rev-2",
    )
    app._handle_composer_key(Key("alt+a"))
    assert calls == ["monitor"]
    assert "alt+a" in _plain(terminal.committed)
    assert "/one" in _plain(terminal.committed)
    assert "/two" in _plain(terminal.committed)
