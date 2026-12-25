"""Launch the inline TUI over a remote or embedded session client."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from voidcode.config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName
from voidcode.sdk._client_common import ClientError

from .terminal_app import _DEFAULT_BANNER, CoreTuiApp


def run_tui(
    server_url: str,
    *,
    token: str | None = None,
    session_id: str | None = None,
    continue_latest: bool = False,
    initial_prompt: str | None = None,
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
    from voidcode._session_transport import open_session_transport

    with open_session_transport(server_url=server_url, token=token) as client:
        app = CoreTuiApp(
            client,
            session_id=session_id,
            continue_latest=continue_latest,
            initial_prompt=initial_prompt,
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
    continue_latest: bool = False,
    initial_prompt: str | None = None,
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
    import os
    import signal
    from types import FrameType

    from voidcode._paths import state_directory
    from voidcode._session_transport import open_session_transport
    from voidcode.config_status import compare_workspace_config
    from voidcode.core.storage import DATABASE_FILENAME, inspect_database
    from voidcode.core.storage._database import read_workspace_revision

    workspace_path = Path(str(workspace))
    state_path = None if state_dir is None else Path(str(state_dir))
    with open_session_transport(workspace=workspace_path, state_dir=state_path) as client:
        app = CoreTuiApp(
            client,
            session_id=session_id,
            continue_latest=continue_latest,
            initial_prompt=initial_prompt,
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
        database = (state_path or state_directory(workspace_path)) / DATABASE_FILENAME
        if database.is_file():
            with inspect_database(database) as conn:
                revision, payload, _ = read_workspace_revision(conn, str(workspace_path.resolve()))
            if revision is not None and payload is not None:
                config_status = compare_workspace_config(workspace_path, revision, payload)
                if config_status.hint:
                    app.terminal.commit_rows([app.styles.fg("warning", f"{config_status.summary} {config_status.hint}")])
        active = app

        def _cancel(*_: object) -> None:
            if active.state.session_id:
                try:
                    client.cancel(active.state.session_id)
                except ClientError, OSError, RuntimeError, ValueError:
                    pass

        signals = tuple(sig for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)) if sig is not None)
        previous = {number: signal.getsignal(number) for number in signals}

        def _on_signal(signum: int, frame: FrameType | None) -> None:
            if signum == signal.SIGINT:
                _cancel()
                return
            if active.state.working.run_active:
                _cancel()
            prev = previous.get(signum, signal.SIG_DFL)
            if prev is signal.SIG_IGN:
                return
            if callable(prev):
                prev(signum, frame)
                return
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        installed = {number: _on_signal for number in signals}
        for number, handler in installed.items():
            signal.signal(number, handler)
        try:
            return app.run()
        finally:
            for number, handler in previous.items():
                if signal.getsignal(number) is installed[number]:
                    signal.signal(number, handler)
