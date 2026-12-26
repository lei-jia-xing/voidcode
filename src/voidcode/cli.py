"""The VoidCode CLI: one product process, its plugins, and its clients.

``run/resume`` drive work, ``session`` manages durable sessions and reports,
``state`` inspects and maintains the offline state directory, ``doctor`` runs
offline diagnostics, ``completions`` emits shell completions, ``rpc`` exposes the
low-level Core RPC surface, bare ``voidcode [PROMPT]`` starts the terminal client, and
``serve`` runs the WebSocket/HTTP RPC API.
"""

from __future__ import annotations

import json
import signal
import sys
import tempfile
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from ._cli_commands import (  # noqa: F401
    _auth_check,
    _auth_login,
    _auth_logout,
    _auth_status,
    _change_session_archive,
    _dispatch,
    _doctor,
    _list_sessions,
    _load_cli_images,
    _load_cli_output_schema,
    _prune_branch,
    _prune_plan,
    _resolve_run_prompt,
    _resolve_session_ref,
    _search_sessions,
    _session_export,
    _show,
    _state_compact,
    _state_gc,
    _state_usage,
)
from ._cli_parser import (  # noqa: F401
    _parse_arguments,
    _root_parser,
    _tui_prefs,
    build_cli_parser,
    select_cli_parser,
)
from ._cli_render import (
    OutputPreference,
    emit_json,
    render_error_human,
    render_state_adopt_human,
    resolve_output_mode,
    should_colorize,
)
from ._paths import state_directory
from .log_config import configure_logging, reset_logging

if TYPE_CHECKING:
    from .bootstrap import ApprovalMode
    from .config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName
    from .core.engine import Core
    from .core.storage.store import InitialSession


def open_core(
    workspace: Path,
    *,
    state_dir: Path | None = None,
    approval_mode: ApprovalMode | None = None,
    bare: bool = False,
    initial_session: InitialSession | None = None,
) -> Core:
    """Keep core startup behind the CLI dispatch boundary."""
    from .bootstrap import open_core as bootstrap_core

    if approval_mode is None and not bare and initial_session is None:
        return bootstrap_core(workspace, state_dir=state_dir)
    return bootstrap_core(workspace, state_dir=state_dir, approval_mode=approval_mode, bare=bare, initial_session=initial_session)


_ORIGINAL_OPEN_CORE = open_core


def _embedded_tui(
    workspace: Path,
    directory: Path,
    *,
    session_id: str | None,
    continue_latest: bool = False,
    initial_prompt: str | None = None,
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


def _format_cli_error(exc: Exception, *, command: str | None) -> str:
    """Format CLI errors cleanly without raw Python exception class prefixes."""
    if command == "resume":
        from pydantic import ValidationError

        from .sdk.arguments import validation_error_message

        if isinstance(exc, ValidationError):
            text = validation_error_message("resume", exc)
            for field_name, flag_name in (
                ("approval_request_id", "--approval-request-id"),
                ("grant_session_policy", "--grant-policy"),
                ("extend_root_actions", "--extend-root-actions"),
                ("decision", "--decision"),
                ("reason", "--reason"),
            ):
                text = text.replace(field_name, flag_name)
            return text
    if isinstance(exc, KeyError):
        if len(exc.args) == 1 and isinstance(exc.args[0], str):
            return exc.args[0]
        return str(exc)
    detail = str(exc) or type(exc).__name__
    import sqlite3

    from .core.storage._database import ForeignDatabaseError

    if isinstance(exc, ForeignDatabaseError) and "database does not exist" not in detail:
        return f"{detail} (check or back up voidcode.db before retrying)"
    if isinstance(exc, sqlite3.OperationalError):
        return f"{detail} (check database permissions, disk space, or active locks)"
    return detail


def main(argv: Sequence[str] | None = None) -> int:
    root_args, remaining = _root_parser().parse_known_args(argv if argv is not None else sys.argv[1:])
    parser = select_cli_parser(remaining)
    args = parser.parse_args(remaining)

    want_json = bool(root_args.json or getattr(args, "json", False))
    want_text = bool(root_args.text or getattr(args, "text", False))
    stream_jsonl = args.command in ("run", "resume") and bool(getattr(args, "stream_jsonl", False))
    if want_json and want_text:
        parser.error("--json and --text cannot be used together")
    if stream_jsonl and want_text:
        parser.error("--stream-jsonl and --text cannot be used together")
    preference: OutputPreference = "json" if want_json or stream_jsonl else "text" if want_text else "auto"
    output_mode = resolve_output_mode(preference)
    args._output_mode = output_mode
    args._output_preference = preference
    args._quiet = bool(root_args.quiet or getattr(args, "quiet", False))

    tui_continue_latest = bool(getattr(args, "tui_continue_latest", False))
    bare_client = args.server is not None or args.token is not None or args.tui_session_id is not None or tui_continue_latest
    if args.command is not None and bare_client:
        parser.error("--server/--token/--session/--continue before a command are interactive options, not subcommand flags")
    if args.command is None:
        if args.tui_session_id is not None and tui_continue_latest:
            parser.error("--session and --continue cannot be used together")
        if args.token is not None and args.server is None:
            parser.error("--token requires --server")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            parser.error("interactive launch requires a terminal; use 'voidcode run PROMPT' for non-interactive work")
        if args.initial_prompt is not None and not args.initial_prompt.strip():
            parser.error("PROMPT must not be empty")
    is_ephemeral = args.command == "run" and bool(getattr(args, "ephemeral", False))
    run_approval_mode: ApprovalMode | None = getattr(args, "approval_mode", None) if args.command == "run" else None
    run_bare = args.command == "run" and bool(getattr(args, "bare", False))
    if args.command == "run" and getattr(args, "continue_latest", False) and args.session_id is not None:
        parser.error("--session and --continue cannot be used together")
    if is_ephemeral and args.session_id is not None:
        parser.error("--ephemeral cannot be used with --session")
    if is_ephemeral and getattr(args, "continue_latest", False):
        parser.error("--ephemeral cannot be used with --continue")
    if is_ephemeral and (root_args.state_dir is not None or getattr(args, "state_dir", None) is not None):
        parser.error("--ephemeral cannot be used with --state-dir")

    if args.command == "completions":
        from ._cli_completions import render_completions

        sys.stdout.write(render_completions(args.shell))
        return 0

    try:
        workspace_option = root_args.workspace if root_args.workspace is not None else getattr(args, "workspace", None)
        state_dir_option = root_args.state_dir if root_args.state_dir is not None else getattr(args, "state_dir", None)
        if args.command == "state" and args.state_command == "list":
            from ._cli_commands import _list_state

            return _list_state(state_dir_option, mode=output_mode)
        read_history = args.command == "session" and args.session_command in ("list", "search", "show", "export")
        workspace = (workspace_option or Path.cwd()).resolve(strict=not read_history)
        bare_directory = state_dir_option if state_dir_option is not None else state_directory(workspace, allow_missing=read_history)
        prefs = _tui_prefs(args, workspace=workspace) if args.command is None else None
        initial_session: InitialSession | None = None
        if args.command == "rpc" and args.rpc_command == "invoke":
            args.parsed_arguments = _parse_arguments(args.arguments)
        elif args.command == "rpc" and args.rpc_command == "answer-ask":
            args.parsed_values = _parse_arguments(args.values, field_name="values")
        elif args.command == "resume":
            from .sdk._client_run_models import ResumeRequest

            resolved_resume_id = _resolve_session_ref(workspace, bare_directory, args.session_id, include_archived=False)
            args.session_id = resolved_resume_id
            args.resume_request = ResumeRequest(
                session_id=resolved_resume_id,
                approval_request_id=args.approval_request_id,
                decision=args.decision,
                max_steps=args.max_steps,
                extend_root_actions=args.extend_root_actions,
                root_action_grant_id=uuid4().hex if args.extend_root_actions is not None else None,
                reason=args.reason,
                grant_session_policy=args.grant_policy,
                interaction=None,
            )
        elif args.command == "session" and args.session_command in ("usage", "trace", "rewind"):
            args.session_id = _resolve_session_ref(workspace, bare_directory, args.session_id, include_archived=True)
        elif args.command == "state" and args.state_command == "adopt" and args.session_id is not None:
            args.session_id = _resolve_session_ref(workspace, bare_directory, args.session_id, include_archived=True)
        elif args.command == "rpc" and hasattr(args, "session_id"):
            args.session_id = _resolve_session_ref(workspace, bare_directory, args.session_id, include_archived=True)
        if args.command == "run":
            from .sdk._client_common import validated_session_id
            from .sdk._client_run_models import _validated_prompt, _validated_root_action_budget, _validated_steps

            # Invalid requests must not open/admit Core: a run-scoped CLI
            # override can otherwise become the durable active configuration.
            _validated_steps(args.max_steps)
            _validated_root_action_budget(args.root_action_budget)
            if args.session_id is not None:
                validated_session_id(args.session_id)
            args.prompt = _resolve_run_prompt(args.prompt)
            _validated_prompt(args.prompt)
            if args.images:
                args.images_loaded = _load_cli_images(args.images)
            if args.output_schema is not None:
                args.output_schema_loaded = _load_cli_output_schema(args.output_schema)
            reference = "latest" if getattr(args, "continue_latest", False) else args.session_id
            if reference is not None:
                from .core.storage.store import InitialSession

                args.session_id = _resolve_session_ref(workspace, bare_directory, reference, include_archived=False, require_existing=True)
                initial_session = InitialSession(args.session_id, "existing")
        if args.command == "session" and args.session_command == "new":
            from ._cli_commands import _inspection_directory
            from .core.storage.store import DATABASE_FILENAME, InitialSession, inspect_existing_workspace

            if args.session_id is None:
                args.session_id = uuid4().hex
            initial_session = InitialSession(args.session_id, "new")
            database = _inspection_directory(workspace, bare_directory) / DATABASE_FILENAME
            inspect_existing_workspace(database, str(workspace), initial_session=initial_session)

        is_offline = args.command in ("auth", "state", "doctor") or (
            args.command == "session" and args.session_command in ("show", "list", "search", "export", "archive", "unarchive", "prune-plan", "prune")
        )
        configure_logging(
            state_dir=None if (is_offline or is_ephemeral) else bare_directory,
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
                    continue_latest=tui_continue_latest,
                    initial_prompt=args.initial_prompt,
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
                continue_latest=tui_continue_latest,
                initial_prompt=args.initial_prompt,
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
                return _show(workspace, bare_directory, args.session_id, events=args.events, mode=output_mode)
            if args.session_command == "list":
                return _list_sessions(
                    workspace,
                    bare_directory,
                    limit=args.limit,
                    include_archived=args.include_archived,
                    mode=output_mode,
                )
            if args.session_command == "search":
                return _search_sessions(
                    workspace,
                    bare_directory,
                    args.query,
                    limit=args.limit,
                    include_archived=args.include_archived,
                    mode=output_mode,
                )
            if args.session_command == "export":
                return _session_export(
                    workspace,
                    bare_directory,
                    args.session_id,
                    fmt=args.format,
                    out_path=args.out,
                    mode=output_mode,
                    preference=preference,
                )
            if args.session_command in ("archive", "unarchive"):
                return _change_session_archive(
                    workspace,
                    bare_directory,
                    args.session_id,
                    archived=args.session_command == "archive",
                    mode=output_mode,
                )
            if args.session_command == "prune-plan":
                return _prune_plan(workspace, bare_directory, args.session_id, mode=output_mode)
            if args.session_command == "prune":
                return _prune_branch(workspace, bare_directory, args.session_id, mode=output_mode)
        if args.command == "state":
            if args.state_command == "usage":
                return _state_usage(workspace, bare_directory, artifact_references=args.artifact_references, mode=output_mode)
            if args.state_command == "compact":
                return _state_compact(workspace, bare_directory, mode=output_mode)
            if args.state_command == "gc":
                return _state_gc(
                    workspace,
                    bare_directory,
                    spool_age_days=args.spool_age_days,
                    apply=args.confirm,
                    mode=output_mode,
                )
            from .bootstrap import adopt_generation

            report = adopt_generation(workspace=workspace, state_dir=bare_directory, session_id=args.session_id)
            if output_mode == "json":
                print(json.dumps(report, ensure_ascii=False, allow_nan=False))
            else:
                print(render_state_adopt_human(report, color=should_colorize(sys.stdout, mode=output_mode)))
            return 0
        if args.command == "auth":
            if args.auth_command == "login":
                return _auth_login(
                    workspace,
                    args.provider,
                    use_api_key=args.api_key,
                    browser=not args.no_browser,
                    mode=output_mode,
                )
            if args.auth_command == "logout":
                return _auth_logout(args.provider, mode=output_mode)
            if args.auth_command in ("status", "list"):
                return _auth_status(workspace, mode=output_mode)
            return _auth_check(workspace, args.provider, mode=output_mode)
        if args.command == "doctor":
            return _doctor(workspace, bare_directory, mode=output_mode, plugins=args.plugins)
        if args.command == "serve":
            from .transport.server import serve_core

            serve_core(
                workspace=workspace,
                state_dir=bare_directory,
                host=args.host,
                port=args.port,
                bearer_token=args.bearer_token,
                quiet=args._quiet,
                json_output=(preference == "json"),
            )
            return 0
        with ExitStack() as stack:
            effective_state_dir = bare_directory
            if is_ephemeral:
                ephemeral_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="voidcode-ephemeral-"))).resolve()
                if ephemeral_dir.is_relative_to(workspace):
                    raise ValueError("ephemeral state directory (TMPDIR) must be outside the workspace writable by file tools")
                effective_state_dir = ephemeral_dir
            args._recovery_prefix = ("voidcode", "--workspace", str(workspace), "--state-dir", str(effective_state_dir.resolve()))
            core = stack.enter_context(
                open_core(
                    workspace,
                    state_dir=effective_state_dir,
                    approval_mode=run_approval_mode,
                    bare=run_bare,
                    initial_session=initial_session,
                )
                if (run_approval_mode is not None or run_bare or initial_session is not None)
                else open_core(workspace, state_dir=effective_state_dir)
            )
            if args.command == "run" and not is_ephemeral and open_core is _ORIGINAL_OPEN_CORE and core.snapshot.admission is not None:
                from .config_status import compare_workspace_config

                config_status = compare_workspace_config(
                    workspace, core.revision_id, core.snapshot.admission.revision_payload, approval_mode=run_approval_mode, bare=run_bare
                )
                if config_status.hint:
                    print(f"Warning: {config_status.summary} {config_status.hint}", file=sys.stderr)
            signals = tuple(sig for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)) if sig is not None)
            previous = {number: signal.signal(number, lambda *_: core.cancel("user signal")) for number in signals}
            try:
                dispatch_result = _dispatch(core, args)
            finally:
                for number, handler in previous.items():
                    signal.signal(number, handler)
        # The JSONL terminal result is emitted only after the Core and any
        # temporary state have been closed. If cleanup raises, the exception
        # path emits one failed terminal result instead of a second outcome.
        if isinstance(dispatch_result, tuple):
            code, payload = dispatch_result
            emit_json({"type": "run_result", "result": payload}, flush=True)
            return code
        return dispatch_result
    except Exception as exc:
        error = _format_cli_error(exc, command=args.command)
        if stream_jsonl:
            emit_json({"type": "run_result", "result": {"status": "failed", "error": error}}, flush=True)
        elif args.command is None:
            print(f"Error: {error}", file=sys.stderr)
        elif output_mode == "text":
            print(render_error_human(error, color=should_colorize(sys.stderr, mode=output_mode)), file=sys.stderr)
        else:
            print(json.dumps({"status": "failed", "error": error}, ensure_ascii=False, allow_nan=False))
        return 1
    finally:
        reset_logging()


if __name__ == "__main__":
    raise SystemExit(main())
