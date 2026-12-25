"""The launch draft is automatically submitted at most once, and never after input or an active gate."""

from __future__ import annotations

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal
from voidcode.sdk._client_common import HealthModel, HealthStatus
from voidcode.tui import catalog, events
from voidcode.tui.keys import Key
from voidcode.tui.terminal_app import CoreTuiApp


def _ready(app: CoreTuiApp, *, status: str = "idle", failures: tuple[events.ReconcileFailure, ...] = ()) -> events.ReconciledEvent:
    loaded = app.client.command_catalog()
    catalog.cache(app, loaded.commands, loaded.revision_id)
    app.state.upgrade = HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/ws",
        revision_id=loaded.revision_id,
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=HealthModel(raw="endpoint/exact", provider="endpoint", model="exact", reasoning_effort=None, reasoning_levels=(), context_window=None),
    )
    return events.ReconciledEvent(catalog=loaded, session_status=status, failures=failures, token=events.AbortToken())


@pytest.mark.parametrize("mode", ["ready", "early-key", "busy", "failure", "command"])
def test_initial_intent_never_replays_or_overrides_a_new_interaction(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    prompt = "/quit" if mode == "command" else "startup draft"
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal(), initial_prompt=prompt)
    ready = _ready(
        app,
        status="waiting" if mode == "busy" else "idle",
        failures=(events.ReconcileFailure(stage="health", detail="offline"),) if mode == "failure" else (),
    )
    sent: list[str] = []
    monkeypatch.setattr(app._commands, "dispatch_user_prompt", lambda text, **_: sent.append(text))
    if mode == "early-key":
        app._dispatch_keys([Key("x", text="x")])
        assert app.composer.value == prompt + "x"
    app._runtime.maybe_submit_initial_prompt(ready)
    app._runtime.maybe_submit_initial_prompt(_ready(app))
    assert sent == ([prompt] if mode == "ready" else [])
    assert app.composer.value == ("" if mode == "ready" else prompt + ("x" if mode == "early-key" else ""))
