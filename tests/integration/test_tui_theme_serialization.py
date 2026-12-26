"""Real workspace config writes and theme receipt ordering across TUI sessions."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.fixtures.polling import wait_for
from tests.fixtures.tui_stubs import StubTerminal, plain_rows, settle_app
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml, load_config, update_tui_section
from voidcode.sdk.commands import CommandResult
from voidcode.tui import catalog, operations
from voidcode.tui.keys import Key
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.terminal_app import CoreTuiApp


@pytest.mark.parametrize(
    "case", ["overlap", "reload_first", "model_first", "navigate_before", "navigate_after", "failure", "prompt", "external_reload", "external_later"]
)
def test_theme_save_workspace_configuration_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = workspace / "voidcode.toml"
    theme_entered = {theme: threading.Event() for theme in ("tokyonight", "nord")}
    theme_released = {theme: threading.Event() for theme in theme_entered}
    theme_finished = {theme: threading.Event() for theme in theme_entered}
    reload_entered, reload_released = threading.Event(), threading.Event()
    theme_return = threading.Event()
    save = operations.save_tui_theme

    def held_save(config_dir: Path, *, theme: str):
        theme_entered[theme].set()
        try:
            assert theme_released[theme].wait(10)
            result = save(config_dir, theme=theme)
            if case == "external_later" and theme == "tokyonight":
                theme_finished[theme].set()
                assert theme_return.wait(10)
            return result
        finally:
            theme_finished[theme].set()

    monkeypatch.setattr(operations, "save_tui_theme", held_save)

    class HeldReloadClient(CoreLocalClient):
        def invoke_command(
            self, session_id: str, name: str, arguments: Mapping[str, object] | None = None, expected_revision: str = ""
        ) -> CommandResult:
            if name == "reload":
                reload_entered.set()
                assert reload_released.wait(10)
            return super().invoke_command(session_id, name, arguments, expected_revision)

    reply = openai_response(message={"role": "assistant", "content": "ordinary prompt completed"}, finish="stop")
    with loopback_server([reply]) as server:
        original = dumps_toml(
            {
                "plugins": bundled_plugin_config("providers"),
                "tui": {"theme": "native"},
                "model": {"model": "endpoint/original"},
                "providers": {"endpoint": {"api_key": "loopback-only", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
            }
        )
        config.write_text(original)
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            client = HeldReloadClient(core, workspace=workspace)
            session = client.create_session("theme").session_id
            terminal = StubTerminal()
            app = CoreTuiApp(client, session_id=session, terminal=terminal, workspace_dir=workspace, tui_config=load_config(workspace).tui)
            # Exercise real session rebind and event queue without a long-lived
            # background follower; other integration tests exercise live streams.
            if case not in ("external_reload", "external_later"):
                monkeypatch.setattr(app, "_start_event_stream", lambda: None)
            catalog.load(app)
            app._start_event_stream()
            try:
                if case in ("reload_first", "model_first"):
                    app._dispatch_slash_command("/reload" if case == "reload_first" else "/model endpoint/alpha")
                    assert reload_entered.wait(5)
                    app._dispatch_slash_command("/theme nord")
                    assert not theme_entered["nord"].is_set()
                    assert app.styles.theme_name == "native"
                    assert "switch in progress" in plain_rows(terminal.committed).lower()
                    reload_released.set()
                    settle_app(app)
                    assert app.state.workspace_config_in_flight is None
                else:
                    app._dispatch_slash_command("/theme tokyonight")
                    assert theme_entered["tokyonight"].wait(5)
                    assert app.styles.theme_name == "tokyonight"
                    assert load_config(workspace).tui.theme == "native"
                    if case == "overlap":
                        app._dispatch_slash_command("/theme nord")
                        app._dispatch_slash_command("/model endpoint/alpha")
                        app._dispatch_slash_command("/reload")
                        if app._work.pending > 1:
                            # Baseline wrong behavior allows the newer theme save
                            # to finish before the older one, reversing disk order.
                            assert theme_entered["nord"].wait(5)
                            theme_released["nord"].set()
                            assert theme_finished["nord"].wait(5)
                            theme_released["tokyonight"].set()
                            reload_released.set()
                            settle_app(app)
                            raise AssertionError(f"Concurrent config writes: {app.styles.theme_name=} vs {load_config(workspace).tui.theme=}")
                        assert not theme_entered["nord"].is_set() and not reload_entered.is_set()
                        assert app.styles.theme_name == "tokyonight"
                        assert load_config(workspace).model.model == "endpoint/original"
                        assert plain_rows(terminal.committed).lower().count("switch in progress") == 3
                    elif case in ("navigate_before", "navigate_after", "failure"):
                        if case == "failure":
                            config.write_text("invalid [TOML")
                        if case == "navigate_after":
                            theme_released["tokyonight"].set()
                            assert theme_finished["tokyonight"].wait(5)
                            assert app._work.wait_idle(5)
                        other = client.create_session("other").session_id
                        app._switch_session(other)
                        assert app.state.session_id == other
                        assert app.state.workspace_config_in_flight == "theme"
                        if case == "failure":
                            app.status_line = "New session notice"
                    elif case in ("external_reload", "external_later"):
                        # Another attached client may activate a revision during
                        # an ordinary conversation while local theme save is pending.
                        if case == "external_later":
                            theme_released["tokyonight"].set()
                            assert theme_finished["tokyonight"].wait(5)
                            assert load_config(workspace).tui.theme == "tokyonight"
                            update_tui_section(workspace, "theme", "nord")
                        reload_released.set()
                        assert client.invoke_command(session, "reload", {}, expected_revision=app.catalog_revision).status == "ok"

                        def reload_applied() -> bool:
                            app._drain_events()
                            return app.styles.theme_name == ("nord" if case == "external_later" else "native")

                        wait_for(reload_applied, what="external activation stream applied previous persisted theme")
                        assert app.state.workspace_config_in_flight == "theme"
                    elif case == "prompt":
                        app.composer.set_text("ordinary prompt")
                        app._dispatch_keys([Key("enter")])
                        wait_for(lambda: bool(server.requests), what="ordinary prompt sent during theme persistence")
                        assert app.state.workspace_config_in_flight == "theme"
                        assert app.composer.value == ""
                    theme_released["tokyonight"].set()
                    if case in ("external_reload", "external_later"):
                        theme_return.set()

                        def theme_settled() -> bool:
                            app._drain_events()
                            return app.state.workspace_config_in_flight is None

                        wait_for(theme_settled, what="theme receipt after external activation")
                    else:
                        settle_app(app)
                    assert app.state.workspace_config_in_flight is None
                    if case == "failure":
                        assert "theme save:" in plain_rows(terminal.committed).lower()
                        assert app.status_line == "New session notice"
                        assert app.styles.theme_name == "tokyonight"
                        assert config.read_text() == "invalid [TOML"
                        config.write_text(original)
                    else:
                        expected = "nord" if case == "external_later" else "tokyonight"
                        assert app.styles.theme_name == load_config(workspace).tui.theme == expected
                        assert "[Theme saved: tokyonight]" in plain_rows(terminal.committed)
                app._dispatch_slash_command("/theme nord")
                assert theme_entered["nord"].wait(5)
                theme_released["nord"].set()
                if case in ("external_reload", "external_later"):
                    wait_for(theme_settled, what="second theme receipt")
                else:
                    settle_app(app)
                assert app.state.workspace_config_in_flight is None
                assert app.styles.theme_name == load_config(workspace).tui.theme == "nord"
                assert "[Theme saved: nord]" in plain_rows(terminal.committed)
            finally:
                for event in theme_released.values():
                    event.set()
                reload_released.set()
                theme_return.set()
                app._stop_event.set()
                if app._follower.cancel_handle is not None:
                    app._follower.cancel_handle.close()
                app._work.shutdown()
