"""Launch the inline TUI over a remote or embedded session client."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from voidcode.config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName
from voidcode.sdk._client_common import CoreClientError

from .terminal_app import _DEFAULT_BANNER, CoreTuiApp


def run_tui(
    server_url: str,
    *,
    token: str | None = None,
    session_id: str | None = None,
    new_session: bool = False,
    border: TuiBorderName | None = None,
    footer: Literal["full", "compact", "off"] | None = None,
    show_session: bool = False,
    banner: BannerConfig | None = _DEFAULT_BANNER,
    theme: str | None = None,
    style: TuiStyleName | None = None,
    tui_config: TuiConfig | None = None,
    tui_config_dir: Path | None = None,
) -> int:
    """Launch the generic TUI connected to a running core."""
    from voidcode.bootstrap import open_session_client

    with open_session_client(server_url=server_url, token=token) as client:
        app = CoreTuiApp(
            client,
            session_id=session_id,
            new_session=new_session,
            border=border,
            footer=footer,
            show_session=show_session,
            banner=banner,
            theme=theme,
            style=style,
            tui_config=tui_config,
            tui_config_dir=tui_config_dir,
        )
        return app.run()


def run_embedded_tui(
    workspace: object,
    state_dir: object,
    *,
    session_id: str | None = None,
    new_session: bool = False,
    border: TuiBorderName | None = None,
    footer: Literal["full", "compact", "off"] | None = None,
    show_session: bool = False,
    banner: BannerConfig | None = _DEFAULT_BANNER,
    theme: str | None = None,
    style: TuiStyleName | None = None,
    tui_config: TuiConfig | None = None,
    tui_config_dir: Path | None = None,
) -> int:
    """Launch the TUI against an in-process core: no socket, no HTTP framing."""
    import signal

    from voidcode.bootstrap import open_session_client

    workspace_path = Path(str(workspace))
    state_path = None if state_dir is None else Path(str(state_dir))
    with open_session_client(workspace=workspace_path, state_dir=state_path) as client:
        app = CoreTuiApp(
            client,
            session_id=session_id,
            new_session=new_session,
            border=border,
            footer=footer,
            show_session=show_session,
            workspace_dir=workspace_path,
            banner=banner,
            theme=theme,
            style=style,
            tui_config=tui_config,
            tui_config_dir=workspace_path if tui_config_dir is None else tui_config_dir,
        )
        active = app

        def _cancel(*_: object) -> None:
            if active.state.session_id:
                try:
                    client.cancel(active.state.session_id)
                except CoreClientError, OSError, RuntimeError, ValueError:
                    pass

        signals = tuple(sig for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)) if sig is not None)
        previous = {number: signal.signal(number, lambda *_: _cancel()) for number in signals}
        try:
            return app.run()
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
