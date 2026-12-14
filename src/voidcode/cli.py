"""The VoidCode CLI: one product process, its plugins, and its clients.

``run/resume`` drive work, ``session`` manages durable sessions and reports,
``state`` inspects and maintains the offline state directory, ``rpc`` exposes
the low-level Core RPC surface, bare ``voidcode`` attaches the terminal client,
and ``serve`` runs the WebSocket/HTTP RPC API.
"""

from __future__ import annotations

import json
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from ._cli_commands import (  # noqa: F401
    _auth_check,
    _auth_login,
    _auth_logout,
    _change_session_archive,
    _dispatch,
    _list_sessions,
    _prune_branch,
    _prune_plan,
    _resolve_run_prompt,
    _search_sessions,
    _show,
    _state_compact,
    _state_gc,
    _state_usage,
)
from ._cli_parser import (  # noqa: F401
    _check_wait_timeout,
    _parse_arguments,
    _root_parser,
    _tui_prefs,
    build_cli_parser,
)
from ._paths import state_directory
from .log_config import configure_logging, reset_logging

if TYPE_CHECKING:
    from .config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName
    from .core.engine import Core


def open_core(workspace: Path, *, state_dir: Path | None = None) -> Core:
    """Keep core startup behind the CLI dispatch boundary."""
    from .bootstrap import open_core as bootstrap_core

    return bootstrap_core(workspace, state_dir=state_dir)


def _embedded_tui(
    workspace: Path,
    directory: Path,
    *,
    session_id: str | None,
    banner: BannerConfig | None,
    border: TuiBorderName = "lines",
    footer: Literal["full", "compact", "off"] = "full",
    show_session: bool = False,
    theme: str | None = None,
    style: TuiStyleName | None = None,
    tui_config: TuiConfig | None = None,
    tui_config_dir: Path | None = None,
) -> int:
    """Keep monkeypatchable wrapper in :mod:`voidcode.cli` for embedded TUI dispatch."""
    from .tui import run_embedded_tui

    return run_embedded_tui(
        workspace,
        directory,
        session_id=session_id,
        border=border,
        footer=footer,
        show_session=show_session,
        banner=banner,
        theme=theme,
        style=style,
        tui_config=tui_config,
        tui_config_dir=tui_config_dir,
    )


def main(argv: Sequence[str] | None = None) -> int:
    root_args, remaining = _root_parser().parse_known_args(argv if argv is not None else sys.argv[1:])
    parser = build_cli_parser()
    args = parser.parse_args(remaining)
    bare_client = args.server is not None or args.token is not None or args.tui_session_id is not None
    if args.command is not None and bare_client:
        parser.error("--server/--token/--session are bare-client options, not subcommand flags")
    try:
        workspace_option = root_args.workspace if root_args.workspace is not None else getattr(args, "workspace", None)
        state_dir_option = root_args.state_dir if root_args.state_dir is not None else getattr(args, "state_dir", None)
        workspace = (workspace_option or Path.cwd()).resolve(strict=True)
        bare_directory = state_dir_option if state_dir_option is not None else state_directory(workspace)
        prefs = _tui_prefs(args, workspace=workspace) if args.command is None else None
        if args.command == "rpc" and args.rpc_command == "invoke":
            args.parsed_arguments = _parse_arguments(args.arguments)
        elif args.command == "rpc" and args.rpc_command == "answer-ask":
            args.parsed_values = _parse_arguments(args.values, field_name="values")
        elif args.command == "resume":
            from .sdk._client_run_models import ResumeRequest

            args.resume_request = ResumeRequest(
                session_id=args.session_id,
                approval_request_id=args.approval_request_id,
                decision=args.decision,
                max_steps=args.max_steps,
                extend_root_actions=args.extend_root_actions,
                root_action_grant_id=uuid4().hex if args.extend_root_actions is not None else None,
                reason=args.reason,
                grant_session_policy=args.grant_policy,
                interaction=None,
            )
        if args.command == "rpc" and args.rpc_command in ("invoke", "confirm") and getattr(args, "wait_background", False):
            _check_wait_timeout(args.wait_timeout)
        if args.command == "run":
            args.prompt = _resolve_run_prompt(args.prompt)
        is_offline = args.command in ("auth", "state") or (
            args.command == "session" and args.session_command in ("show", "list", "search", "archive", "unarchive", "prune-plan", "prune")
        )
        configure_logging(
            state_dir=None if is_offline else bare_directory,
            workspace=workspace,
            console_stderr=args.command is not None,
        )
        if args.command is None:
            from .tui import run_tui

            assert prefs is not None
            if args.server is not None:
                token = args.token
                if token is None:
                    # A serve on this state dir hands its token off via the 0600
                    # handoff file; stdout never carries it.
                    from .transport.server import read_server_handoff

                    handoff = read_server_handoff(bare_directory)
                    if handoff is not None and handoff.get("endpoint") == args.server:
                        candidate = handoff.get("token")
                        token = candidate if isinstance(candidate, str) else None
                return run_tui(
                    args.server,
                    token=token,
                    session_id=args.tui_session_id,
                    border=prefs.border,
                    footer=prefs.footer,
                    show_session=prefs.show_session,
                    banner=prefs.banner,
                    theme=prefs.theme,
                    style=prefs.style,
                    tui_config=prefs.tui_config,
                    tui_config_dir=prefs.config_dir,
                )
            return _embedded_tui(
                workspace,
                bare_directory,
                session_id=args.tui_session_id,
                border=prefs.border,
                footer=prefs.footer,
                show_session=prefs.show_session,
                banner=prefs.banner,
                theme=prefs.theme,
                style=prefs.style,
                tui_config=prefs.tui_config,
                tui_config_dir=prefs.config_dir,
            )
        if args.command == "session":
            if args.session_command == "show":
                return _show(workspace, bare_directory, args.session_id, events=args.events)
            if args.session_command == "list":
                return _list_sessions(workspace, bare_directory, limit=args.limit, include_archived=args.include_archived)
            if args.session_command == "search":
                return _search_sessions(workspace, bare_directory, args.query, limit=args.limit, include_archived=args.include_archived)
            if args.session_command in ("archive", "unarchive"):
                return _change_session_archive(workspace, bare_directory, args.session_id, archived=args.session_command == "archive")
            if args.session_command == "prune-plan":
                return _prune_plan(workspace, bare_directory, args.session_id)
            if args.session_command == "prune":
                return _prune_branch(workspace, bare_directory, args.session_id)
        if args.command == "state":
            if args.state_command == "usage":
                return _state_usage(workspace, bare_directory, artifact_references=args.artifact_references)
            if args.state_command == "compact":
                return _state_compact(workspace, bare_directory)
            if args.state_command == "gc":
                return _state_gc(workspace, bare_directory, spool_age_days=args.spool_age_days, apply=args.confirm)
            from .bootstrap import adopt_generation

            report = adopt_generation(workspace=workspace, state_dir=bare_directory, session_id=args.session_id)
            print(json.dumps(report, ensure_ascii=False, allow_nan=False))
            return 0
        if args.command == "auth":
            if args.auth_command == "login":
                return _auth_login(workspace, args.provider, use_api_key=args.api_key, browser=not args.no_browser)
            if args.auth_command == "logout":
                return _auth_logout(args.provider)
            return _auth_check(workspace, args.provider)
        if args.command == "serve":
            from .transport.server import serve_core

            serve_core(
                workspace=workspace,
                state_dir=bare_directory,
                host=args.host,
                port=args.port,
                bearer_token=args.bearer_token,
            )
            return 0
        with open_core(workspace, state_dir=bare_directory) as core:
            signals = tuple(sig for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)) if sig is not None)
            previous = {number: signal.signal(number, lambda *_: core.cancel("user signal")) for number in signals}
            try:
                return _dispatch(core, args)
            finally:
                for number, handler in previous.items():
                    signal.signal(number, handler)
    except Exception as exc:
        if args.command is None:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        else:
            error = f"{type(exc).__name__}: {exc}"
            if args.command == "resume":
                from pydantic import ValidationError

                from .sdk.arguments import validation_error_message

                if isinstance(exc, ValidationError):
                    error = validation_error_message("resume", exc)
            print(json.dumps({"status": "failed", "error": error}, ensure_ascii=False, allow_nan=False))
        return 1
    finally:
        reset_logging()


if __name__ == "__main__":
    raise SystemExit(main())
