"""Real local core with deterministic overlapping TUI model-switch requests."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.fixtures.tui_stubs import StubTerminal, plain_rows
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml, load_config
from voidcode.sdk.commands import CommandResult
from voidcode.tui import catalog
from voidcode.tui.keys import Key
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp


@pytest.mark.parametrize("case", ["overlap", "reload_after", "reload_before", "switch_before", "switch_after", "reload_navigation"])
def test_model_switch_cannot_rewrite_config_during_pending_reload(tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]
    finished = [threading.Event(), threading.Event()]
    lock = threading.Lock()
    calls: list[str] = []

    class HeldReloadClient(CoreLocalClient):
        def invoke_command(
            self, session_id: str, name: str, arguments: Mapping[str, object] | None = None, expected_revision: str = ""
        ) -> CommandResult:
            if name != "reload":
                return super().invoke_command(session_id, name, arguments, expected_revision)
            with lock:
                index = len(calls)
                calls.append(expected_revision)
            if index >= len(entered):
                raise AssertionError("unexpected reload")
            entered[index].set()
            try:
                assert release[index].wait(10)
                return super().invoke_command(session_id, name, arguments, expected_revision)
            finally:
                finished[index].set()

    reply = openai_response(message={"role": "assistant", "content": "after switch response"}, finish="stop")
    with loopback_server([reply]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("providers"),
                    "model": {"model": "endpoint/original"},
                    "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            client = HeldReloadClient(core, workspace=workspace)
            session = client.create_session("switch").session_id
            terminal = StubTerminal()
            app = CoreTuiApp(client, session_id=session, terminal=terminal, workspace_dir=workspace)
            # Exercise the actual queue/epoch rebind without starting an unrelated long-lived stream.
            monkeypatch.setattr(app, "_start_event_stream", lambda: None)
            initial = client.command_catalog()
            catalog.cache(app, initial.commands, initial.revision_id)
            try:
                first_command = "/reload" if case in ("reload_before", "reload_navigation") else "/model endpoint/alpha"
                expected_first = "endpoint/original" if case in ("reload_before", "reload_navigation") else "endpoint/alpha"
                app._dispatch_slash_command(first_command)
                assert entered[0].wait(5)
                assert load_config(workspace).model.model == expected_first
                if case in ("switch_before", "switch_after"):
                    client.create_session("other")
                    if case == "switch_after":
                        release[0].set()
                        assert finished[0].wait(5)
                        assert app._work.wait_idle(5)
                    app._switch_session("other")
                    if case == "switch_before":
                        release[0].set()
                        assert finished[0].wait(5)

                    def finish_switch() -> bool:
                        app._drain_events()
                        return app._work.pending == 0 and app.event_queue.empty()

                    wait_for(finish_switch, what="configuration switch after session rebind")
                    assert app.state.session_id == "other"
                    assert not app.state.workspace_config_in_flight, "workspace model-switch flag stranded after session switch"
                    health = client.health().model
                    assert health is not None and health.raw == "endpoint/alpha"
                    assert load_config(workspace).model.model == "endpoint/alpha"
                    catalog.get(app, retry=True)
                    assert app.catalog_revision == client.command_catalog().revision_id
                    app.composer.set_text("after navigating")
                    app._dispatch_keys([Key("enter")])
                    wait_for(
                        lambda: any(isinstance(request.get("messages"), list) for request in server.requests),
                        what="ordinary prompt after navigation",
                    )
                    wait_for(finish_switch, what="ordinary prompt settled")
                    assert app.composer.value == ""
                    return
                if case == "reload_navigation":
                    client.create_session("other")
                    app._switch_session("other")
                    catalog.load(app)
                second_command = "/reload" if case == "reload_after" else "/model endpoint/beta"
                app._dispatch_slash_command(second_command)
                if app._work.pending > 1:
                    # Prior behavior: both commands mutate the real disk before either reload.
                    assert entered[1].wait(5)
                    earlier, later = (1, 0) if case == "reload_after" else (0, 1)
                    release[earlier].set()
                    assert finished[earlier].wait(5)
                    release[later].set()
                    assert app._work.wait_idle(5)
                    health = client.health().model
                    raise AssertionError(
                        f"overlapping switches: disk={load_config(workspace).model.model}, admitted={health.raw if health else None}"
                    )
                assert not entered[1].is_set()
                assert load_config(workspace).model.model == expected_first
                assert "switch in progress" in plain_rows(terminal.committed).lower()
                release[0].set()
                assert finished[0].wait(5)

                def settle() -> bool:
                    app._drain_events()
                    return app._work.pending == 0 and app.event_queue.empty()

                wait_for(settle, what="first model switch")
                health = client.health().model
                assert health is not None and health.raw == expected_first
                assert load_config(workspace).model.model == expected_first
                if case in ("reload_before", "reload_navigation"):
                    # The real activation stream refreshes the catalog; its long-lived follower is isolated here.
                    catalog.load(app)
                app._dispatch_slash_command(second_command)
                assert entered[1].wait(5)
                release[1].set()
                assert finished[1].wait(5)
                wait_for(settle, what="second model switch after first settled")
                expected_second = expected_first if case == "reload_after" else "endpoint/beta"
                health = client.health().model
                assert health is not None and health.raw == expected_second
                assert load_config(workspace).model.model == expected_second
            finally:
                for event in release:
                    event.set()
                app._work.wait_idle(5)
                if app._follower.cancel_handle is not None:
                    app._follower.cancel_handle.close()
                app._work.shutdown()


def test_workspace_reload_refreshes_theme_and_keys_after_live_session_navigation(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_path = workspace / "voidcode.toml"
    entered, released = threading.Event(), threading.Event()

    class HeldReloadClient(CoreLocalClient):
        def invoke_command(
            self, session_id: str, name: str, arguments: Mapping[str, object] | None = None, expected_revision: str = ""
        ) -> CommandResult:
            if name == "reload":
                entered.set()
                assert released.wait(10)
            return super().invoke_command(session_id, name, arguments, expected_revision)

    def write_tui_config(theme: str, chord: str) -> None:
        config_path.write_text(
            dumps_toml({"plugins": bundled_plugin_config("providers"), "tui": {"theme": theme, "keys": {chord: "live_view.open"}}}),
            encoding="utf-8",
        )

    write_tui_config("tokyonight", "alt+j")
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        client = HeldReloadClient(core, workspace=workspace)
        session = client.create_session("initial").session_id
        terminal = StubTerminal()
        app = CoreTuiApp(client, session_id=session, terminal=terminal, workspace_dir=workspace, tui_config=load_config(workspace).tui)
        catalog.load(app)
        app._start_event_stream()

        def ready() -> bool:
            app._drain_events()
            return app.state.working.stream_ready

        def settled() -> bool:
            app._drain_events()
            return not app.state.workspace_config_in_flight

        try:
            wait_for(ready, what="initial stream")
            assert app.styles.theme_name == "tokyonight"
            assert app.effective_shortcut_for("live_view.open") == "alt+j"
            # Repeat across live navigation so an earlier receipt cannot
            # suppress a later refresh.
            for index, (theme, chord) in enumerate((("catppuccin-latte", "alt+m"), ("nord", "alt+k"))):
                entered.clear()
                released.clear()
                write_tui_config(theme, chord)
                app._dispatch_slash_command("/reload")
                assert entered.wait(5)
                session = client.create_session(f"other-{index}").session_id
                app._switch_session(session)
                wait_for(ready, what="new session stream")
                released.set()
                wait_for(settled, what="workspace reload receipt")
                assert app.state.session_id == session
                assert app.styles.theme_name == theme
                assert app.effective_shortcut_for("live_view.open") == chord
                catalog.get(app, retry=True)
                assert app.catalog_revision == client.command_catalog().revision_id
            assert plain_rows(terminal.committed).count("[Reloaded:") == 2
        finally:
            released.set()
            app._stop_event.set()
            if app._follower.cancel_handle is not None:
                app._follower.cancel_handle.close()
            app._work.shutdown()
