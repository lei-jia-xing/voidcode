"""The VoidCode CLI: one product process, its plugins, and its clients.

``run/resume`` drive work and ``show`` reads durable session state without a core;
``create-session/sessions/catalog/invoke/confirm/views/drain/usage`` are client surfaces,
bare ``voidcode`` attaches the terminal client, and ``serve`` serves the WebSocket/HTTP RPC API.
"""

from __future__ import annotations

import argparse
import json
import math
import signal
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import ValidationError

from . import __version__
from .bootstrap import adopt_generation, open_core, state_directory
from .config import CONFIG_FILE_NAME, BannerConfig, TuiBorderName, TuiConfig, TuiStyleName, load_config
from .core.storage.store import DATABASE_FILENAME, UnknownSession, open_read_only
from .log_config import configure_logging, reset_logging
from .sdk.arguments import validation_error_message
from .sdk.client import ResumeRequest
from .sdk.command_help import public_command_parts
from .sdk.json_values import json_wire_object, own_json_object
from .transport.projection import event_payload, session_payload

if TYPE_CHECKING:
    from .core.engine import Core, CoreResult
    from .sdk.commands import CommandResult


def _parse_arguments(raw: str, *, field_name: str = "arguments") -> dict[str, object]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} must be a JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return json_wire_object(own_json_object(payload))


_DEFAULT_WAIT_TIMEOUT = 300.0


def _resolve_command_name(core: Core, name: str) -> str:
    """Resolve a public slash path to its ID unless the input is already an ID."""
    descriptors = core.command_catalog().commands
    if any(descriptor.name == name for descriptor in descriptors):
        return name
    requested = tuple(name.split())
    if not requested:
        return name
    matches = sorted({descriptor.name for descriptor in descriptors if public_command_parts(descriptor) == requested})
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"Ambiguous command path: {name} ({', '.join(matches)})")
    return name


def _check_wait_timeout(value: object) -> float:
    """Validate --wait-timeout at ingress, before any core opens or command runs."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("--wait-timeout must be a finite number of seconds >= 0")
    return float(value)


def _root_parser() -> argparse.ArgumentParser:
    """Root options are accepted before or after the subcommand."""
    parser = argparse.ArgumentParser(prog="voidcode", add_help=False)
    parser.add_argument("--workspace", type=Path, default=None, metavar="PATH")
    parser.add_argument("--state-dir", type=Path, default=None, metavar="PATH")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    root_args, remaining = _root_parser().parse_known_args(argv if argv is not None else sys.argv[1:])
    parser = argparse.ArgumentParser(
        prog="voidcode",
        usage="voidcode [OPTIONS] [COMMAND]",
        description="VoidCode: one CLI for every operation.\nRun without a command to open the terminal UI.",
        epilog="Examples:\n"
        "  voidcode\n"
        "  voidcode --server http://127.0.0.1:8000 \\\n"
        "      --token TOKEN --session-id ID\n"
        '  voidcode run "read README.md"\n'
        "  voidcode show SESSION --events\n"
        "  voidcode serve --port 8000",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        suggest_on_error=True,
    )
    client = parser.add_argument_group("terminal client (no command)")
    client.add_argument("--server", metavar="URL", default=None, help="Attach to a running server instead of starting one")
    client.add_argument("--token", metavar="TOKEN", default=None, help="Bearer token for --server")
    client.add_argument(
        "--session-id", dest="tui_session_id", metavar="ID", default=None, help="Attach to an existing session (default: latest, or a new one)"
    )
    client.add_argument(
        "--theme",
        metavar="NAME",
        default=None,
        help="Color theme (native, void, tokyonight, catppuccin-mocha, catppuccin-latte, gruvbox, nord, mono, or custom)",
    )
    client.add_argument(
        "--style",
        choices=("classic", "boxed", "minimal", "zen", "rail", "dense"),
        default=None,
        help="Chrome style preset (classic, boxed, minimal, zen, rail, dense)",
    )
    client.add_argument(
        "--no-border",
        action="store_true",
        help="Render the composer without horizontal rules (default: horizontal rules)",
    )
    client.add_argument(
        "--footer",
        choices=("full", "compact", "off"),
        default=None,
        help="Footer context row: full (workspace, model, effort), compact (model, effort), or off (gates/notices only)",
    )
    client.add_argument(
        "--show-session",
        action="store_true",
        help="Show the short session id in the footer context row",
    )
    roots = parser.add_argument_group("workspace options")
    roots.add_argument(
        "--workspace",
        type=Path,
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Workspace directory holding voidcode.toml (default: current directory)",
    )
    roots.add_argument(
        "--state-dir", type=Path, default=argparse.SUPPRESS, metavar="PATH", help="State directory (default: derived from the workspace)"
    )
    roots.add_argument("--version", action="version", version=__version__, help="Print the version and exit")
    commands = parser.add_subparsers(prog="voidcode", dest="command", metavar="COMMAND", title="commands")
    agents = commands.add_parser(
        "run",
        help="Run one prompt and print one JSON result",
        description="Run one agent turn and print the result as JSON.",
        epilog='Example:\n  voidcode run "read README.md" --session-id ID',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    agents.add_argument("prompt", metavar="PROMPT", help="Prompt to run (use '-' to read UTF-8 prompt from stdin)")
    agents.add_argument("--session-id", metavar="ID", default=None, help="Session to continue, or create when absent")
    agents.add_argument("--max-steps", type=int, default=None, metavar="N", help="Optional provider-turn cap for this run")
    agents.add_argument(
        "--root-action-budget",
        type=int,
        default=None,
        metavar="N",
        help="Optional shared root-action cap for this run and its descendants",
    )
    agents.add_argument("--interaction", choices=("interactive", "unattended"), default=None, help="Interaction mode override for this run")
    agents.add_argument(
        "--stream-jsonl",
        action="store_true",
        help="Stream each committed session event as one JSON line, followed by a terminal run_result object",
    )
    resume = commands.add_parser(
        "resume",
        help="Resume a session, optionally deciding a parked approval",
        description="Resume a session, optionally deciding one parked native tool approval.",
    )
    resume.add_argument("session_id", metavar="SESSION", help="Session to resume")
    resume.add_argument("--approval-request-id", metavar="ID", default=None, help="Parked approval to decide")
    resume.add_argument("--decision", choices=("allow", "deny"), default=None, help="Decision for the parked approval")
    resume.add_argument("--reason", default=None, help="Optional explanation for a denial decision")
    resume.add_argument("--grant-policy", action="store_true", default=False, help="Grant session-scoped auto-approval policy for this tool")
    resume.add_argument("--interaction", choices=("interactive", "unattended"), default=None, help="Interaction mode override for this run")
    resume.add_argument("--max-steps", type=int, default=None, metavar="N", help="Optional provider-turn cap for resumed work")
    resume.add_argument(
        "--extend-root-actions",
        type=int,
        default=None,
        metavar="N",
        help="Explicitly extend an existing finite root-action authorization",
    )
    create = commands.add_parser(
        "create-session", help="Create a session and print it as JSON", description="Create an empty session and print it as JSON."
    )
    create.add_argument("--session-id", metavar="ID", default=None, help="Session id, generated when absent")
    rewind_cmd = commands.add_parser(
        "rewind",
        help="Fork a derived idle session backward to an earlier rewind point",
        description="List rewind points or fork a new idle session containing events before a chosen user message.",
    )
    rewind_cmd.add_argument("session_id", metavar="SESSION", help="Source session to rewind")
    rewind_cmd.add_argument("--before-sequence", type=int, default=None, metavar="SEQ", help="Fork right before this USER_MESSAGE sequence")
    rewind_cmd.add_argument("--through-sequence", type=int, default=None, metavar="SEQ", help="Fork through this exact event sequence")
    rewind_cmd.add_argument("--new-session-id", metavar="ID", default=None, help="Target session id, generated when absent")
    rewind_cmd.add_argument("--points", action="store_true", help="List available user-turn rewind points as JSON instead of forking")
    rewind_cmd.add_argument("--plan", action="store_true", help="Preview causal subagent/process/state rewind effects as JSON instead of forking")
    rewind_cmd.add_argument(
        "--no-cancel-active",
        action="store_true",
        help="Refuse rewinding instead of auto-cancelling active descendant subagents or processes",
    )
    rewind_cmd.add_argument("--restore-files", action="store_true", help="Also restore tracked workspace files via the snapshots plugin")
    rewind_cmd.add_argument(
        "--include-conflicts",
        action="store_true",
        help="With --restore-files, overwrite files modified outside tracked tools",
    )
    sessions = commands.add_parser("sessions", help="List sessions, newest first", description="List this workspace's sessions, newest first.")
    sessions.add_argument("--limit", type=int, default=100, metavar="N", help="Maximum sessions to list (default: 100)")
    show = commands.add_parser(
        "show",
        help="Read durable session history without starting a server",
        description="Read durable session history straight from SQLite: no config, runtime, or revision checks.",
    )
    show.add_argument("session_id", metavar="SESSION", help="Session to read")
    show.add_argument("--events", action="store_true", help="Include the persisted event history")
    adopt = commands.add_parser(
        "adopt",
        help="Adopt the current installation build as the workspace generation",
        description="Adopt this installation build and recover any orphaned run without opening a live core.",
    )
    adopt.add_argument("--session-id", metavar="SESSION", default=None, help="Optional session to check/recover alongside adoption")
    usage = commands.add_parser(
        "usage", help="Print the session usage report as JSON", description="Print the truthful session token usage report as JSON."
    )
    usage.add_argument("session_id", metavar="SESSION", help="Session to report on")
    usage.add_argument("--since-sequence", type=int, default=0, metavar="SEQ", help="First event sequence to include (default: 0)")
    usage.add_argument("--until-sequence", type=int, default=None, metavar="SEQ", help="Last event sequence to include")
    trace_cmd = commands.add_parser(
        "trace",
        help="Print the session span/TTFT and truncation trace report as JSON",
        description="Project session_events into a hierarchical Span tree with TTFT and truncation re-read metrics.",
    )
    trace_cmd.add_argument("session_id", metavar="SESSION", help="Session to trace")
    trace_cmd.add_argument("--since-sequence", type=int, default=0, metavar="SEQ", help="First event sequence to include (default: 0)")
    trace_cmd.add_argument("--until-sequence", type=int, default=None, metavar="SEQ", help="Last event sequence to include")
    trace_cmd.add_argument("--no-children", action="store_true", help="Exclude delegated child session spans")
    commands.add_parser(
        "catalog", help="Print the admitted command catalog as JSON", description="Print the admitted command catalog and its revision as JSON."
    )
    invoke = commands.add_parser(
        "invoke",
        help="Invoke an admitted command and print one JSON result",
        description="Invoke one admitted command and print the result\nas JSON.",
        epilog=(
            "Examples:\n"
            "  voidcode invoke SESSION help \\\n"
            "      --expected-revision ID\n"
            '  voidcode invoke SESSION "goal set" \\\n'
            '      --arguments \'{"objective": "Ship it"}\' \\\n'
            "      --expected-revision ID"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    invoke.add_argument("session_id", metavar="SESSION", help="Session that owns the invocation")
    invoke.add_argument("name", metavar="NAME", help="Command ID from the catalog, or its space-separated public path")
    invoke.add_argument("--arguments", default="{}", metavar="JSON", help="Command arguments as a JSON object")
    invoke.add_argument("--expected-revision", required=True, metavar="ID", help="Capability revision the displayed catalog was captured under")
    invoke.add_argument(
        "--wait-background",
        action="store_true",
        help="After the command commits, wait for this session's background actions to settle and print their statuses",
    )
    invoke.add_argument(
        "--wait-timeout", type=float, default=_DEFAULT_WAIT_TIMEOUT, metavar="SECONDS", help="Wait bound for --wait-background (default: 300)"
    )
    confirm = commands.add_parser(
        "confirm",
        help="Decide a pending confirmation and print one JSON result",
        description="Decide one stored plugin confirmation and print the result as JSON.",
    )
    confirm.add_argument("session_id", metavar="SESSION", help="Session that owns the request")
    confirm.add_argument("request_id", metavar="REQUEST", help="Pending request id")
    confirm.add_argument("--decision", choices=("allow", "deny"), required=True, help="Decision for the pending request")
    confirm.add_argument("--expected-revision", required=True, metavar="ID", help="Capability revision the displayed catalog was captured under")
    confirm.add_argument(
        "--wait-background",
        action="store_true",
        help="After the decision commits, wait for this session's background actions to settle and print their statuses",
    )
    confirm.add_argument(
        "--wait-timeout", type=float, default=_DEFAULT_WAIT_TIMEOUT, metavar="SECONDS", help="Wait bound for --wait-background (default: 300)"
    )
    views = commands.add_parser(
        "views", help="Print this session's plugin views as JSON", description="Print this session's rendered plugin views as JSON."
    )
    views.add_argument("session_id", metavar="SESSION", help="Session to inspect")
    drain = commands.add_parser(
        "drain",
        help="Execute pending continuations and print results as JSON",
        description="Execute pending durable continuations and print their results as JSON.",
    )
    drain.add_argument("session_id", metavar="SESSION", help="Session to drain")
    drain.add_argument("--limit", type=int, default=10, metavar="N", help="Maximum continuations (default: 10)")
    answer_ask = commands.add_parser(
        "answer-ask",
        help="Answer a parked ask in a session",
        description="Answer a parked interactive ask request and continue the run.",
    )
    answer_ask.add_argument("session_id", metavar="SESSION", help="Session with the parked ask")
    answer_ask.add_argument("request_id", metavar="REQUEST", help="Parked ask request id")
    answer_ask.add_argument("--values", metavar="JSON", default="{}", help="Answers JSON dictionary (default: {})")
    answer_ask.add_argument("--expected-revision", metavar="REVISION", required=True, help="Expected capability revision")
    cancel_ask = commands.add_parser(
        "cancel-ask",
        help="Cancel a parked ask in a session",
        description="Cancel a parked interactive ask request and continue the run.",
    )
    cancel_ask.add_argument("session_id", metavar="SESSION", help="Session with the parked ask")
    cancel_ask.add_argument("request_id", metavar="REQUEST", help="Parked ask request id")
    cancel_ask.add_argument("--expected-revision", metavar="REVISION", required=True, help="Expected capability revision")
    policies_parser = commands.add_parser(
        "approval-policies",
        help="List or revoke session tool approval policies",
        description="List active session tool approval policies or revoke one by rule id.",
    )
    policies_parser.add_argument("session_id", metavar="SESSION", help="Session id")
    policies_parser.add_argument("--revoke", metavar="RULE_ID", default=None, help="Revoke a policy rule id")
    serve = commands.add_parser(
        "serve",
        help="Run WebSocket/HTTP RPC API server",
        description="Run the VoidCode WebSocket/HTTP RPC API server on loopback.",
        epilog="Example:\n  voidcode serve --port 8000",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    serve.add_argument("--host", default="127.0.0.1", metavar="HOST", help="Loopback bind address (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, metavar="PORT", help="Port, 0 for an ephemeral one (default: 8000)")
    serve.add_argument("--bearer-token", default=None, metavar="TOKEN", help="API bearer token, generated when absent")
    args = parser.parse_args(remaining)
    bare_client = (
        args.server is not None
        or args.token is not None
        or args.tui_session_id is not None
        or args.theme is not None
        or args.style is not None
        or args.no_border
        or args.footer is not None
        or args.show_session
    )
    if args.command is not None and bare_client:
        parser.error(
            "--server/--token/--session-id/--theme/--style/--no-border/--footer/--show-session are bare-client options, not subcommand flags"
        )
    try:
        workspace_option = root_args.workspace if root_args.workspace is not None else getattr(args, "workspace", None)
        state_dir_option = root_args.state_dir if root_args.state_dir is not None else getattr(args, "state_dir", None)
        workspace = (workspace_option or Path.cwd()).resolve(strict=True)
        bare_directory = state_dir_option if state_dir_option is not None else state_directory(workspace)
        prefs = _tui_prefs(args, workspace=workspace) if args.command is None else None
        if args.command == "invoke":
            args.parsed_arguments = _parse_arguments(args.arguments)
        elif args.command == "answer-ask":
            args.parsed_values = _parse_arguments(args.values, field_name="values")
        elif args.command == "resume":
            args.resume_request = ResumeRequest(
                session_id=args.session_id,
                approval_request_id=args.approval_request_id,
                decision=args.decision,
                max_steps=args.max_steps,
                extend_root_actions=args.extend_root_actions,
                root_action_grant_id=uuid4().hex if args.extend_root_actions is not None else None,
                reason=args.reason,
                grant_session_policy=args.grant_policy,
                interaction=args.interaction,
            )
        if args.command in ("invoke", "confirm") and getattr(args, "wait_background", False):
            _check_wait_timeout(args.wait_timeout)
        if args.command == "run":
            args.prompt = _resolve_run_prompt(args.prompt)
        configure_logging(
            state_dir=None if args.command in ("show", "adopt") else bare_directory,
            workspace=workspace,
            console_stderr=args.command is not None,
        )
        if args.command is None:
            from .tui import run_tui

            assert prefs is not None
            if args.server is not None:
                return run_tui(
                    args.server,
                    token=args.token,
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
        if args.command == "show":
            return _show(workspace, bare_directory, args.session_id, events=args.events)
        if args.command == "adopt":
            report = adopt_generation(workspace=workspace, state_dir=bare_directory, session_id=args.session_id)
            print(json.dumps(report, ensure_ascii=False, allow_nan=False))
            return 0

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
            error = (
                validation_error_message("resume", exc)
                if args.command == "resume" and isinstance(exc, ValidationError)
                else f"{type(exc).__name__}: {exc}"
            )
            print(json.dumps({"status": "failed", "error": error}, ensure_ascii=False, allow_nan=False))
        return 1
    finally:
        reset_logging()


def _show(workspace: Path, directory: Path, session_id: str, *, events: bool) -> int:
    database = directory / DATABASE_FILENAME
    if not database.is_file():
        raise FileNotFoundError("database does not exist")
    connection = open_read_only(database)
    try:
        row = connection.execute(
            """
            SELECT session_id, workspace, status, active_revision_id, run_id, turn, last_event_sequence
            FROM sessions
            WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown session: {session_id}")
        if str(row["workspace"]) != str(workspace):
            raise ValueError("session belongs to another workspace")
        checkpoint_row = connection.execute(
            "SELECT kind, payload_json FROM checkpoints WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if checkpoint_row is None:
            checkpoint = None
        else:
            checkpoint_payload = json.loads(str(checkpoint_row["payload_json"]))
            if not isinstance(checkpoint_payload, dict):
                raise ValueError("checkpoint payload is not an object")
            checkpoint = {"kind": str(checkpoint_row["kind"]), "payload": json_wire_object(checkpoint_payload)}
        payload: dict[str, object] = {
            "session_id": str(row["session_id"]),
            "status": str(row["status"]),
            "run_id": None if row["run_id"] is None else str(row["run_id"]),
            "revision_id": str(row["active_revision_id"]),
            "turn": int(row["turn"]),
            "last_event_sequence": int(row["last_event_sequence"]),
            "checkpoint": checkpoint,
        }
        if events:
            payload["events"] = [
                {
                    "sequence": int(event_row["sequence"]),
                    "type": str(event_row["event_type"]),
                    "run_id": str(event_row["run_id"]),
                    "revision_id": str(event_row["revision_id"]),
                    "source": str(event_row["source"]),
                    "actor": str(event_row["actor"]),
                    "payload": json_wire_object(json.loads(str(event_row["payload_json"]))),
                }
                for event_row in connection.execute(
                    """
                    SELECT sequence, event_type, run_id, revision_id, source, actor, payload_json
                    FROM session_events
                    WHERE session_id = ?
                    ORDER BY sequence ASC
                    """,
                    (session_id,),
                ).fetchall()
            ]
    finally:
        connection.close()
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    return 0


@dataclass(frozen=True, slots=True)
class _TuiPrefs:
    border: TuiBorderName
    footer: Literal["full", "compact", "off"]
    show_session: bool
    banner: BannerConfig | None
    theme: str
    style: TuiStyleName
    tui_config: TuiConfig
    config_dir: Path

    def __getitem__(self, item: str) -> object:
        if hasattr(self, item):
            return getattr(self, item)
        raise KeyError(item)


def _tui_prefs(args: argparse.Namespace, *, workspace: Path) -> _TuiPrefs:
    """Per-field precedence CLI > file > defaults.

    Embedded reads the workspace file; remote reads the caller's LOCAL cwd file because
    the server owns its own. A missing file falls back to defaults, while a malformed or
    unreadable file fails visibly instead of silently dropping the user's preferences.
    """
    from .tui.chrome import resolve_chrome
    from .tui.themes import resolve_theme

    source = workspace if args.server is None else Path.cwd()
    try:
        parsed = load_config(source, allow_missing=True)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read TUI preferences from {source / CONFIG_FILE_NAME}: {exc}") from exc
    theme = getattr(args, "theme", None) or parsed.tui.theme
    style: TuiStyleName | None = getattr(args, "style", None)
    border_override: TuiBorderName | None = "borderless" if args.no_border else None
    chrome = resolve_chrome(parsed.tui, style_override=style, border_override=border_override, footer_override=args.footer)
    try:
        resolve_theme(theme, tui_config=parsed.tui, surfaces=parsed.tui.surfaces)
    except ValueError as exc:
        raise ValueError(f"cannot resolve TUI theme from {source / CONFIG_FILE_NAME}: {exc}") from exc
    show_session = True if args.show_session else parsed.tui.show_session
    return _TuiPrefs(
        border=chrome.border,
        footer=chrome.footer,
        show_session=show_session,
        banner=parsed.tui.banner,
        theme=theme,
        style=chrome.style,
        tui_config=parsed.tui,
        config_dir=source,
    )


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
    """Run the TUI directly against an in-process core: no socket, no HTTP framing."""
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


def _resolve_run_prompt(raw: str) -> str:
    """Resolve '-' sentinel to UTF-8 stdin text, refusing empty/whitespace stdin visibly."""
    if raw != "-":
        return raw
    text = sys.stdin.read()
    if not text.strip():
        raise ValueError("stdin prompt must not be empty when PROMPT is '-'")
    return text


def _run_stream_jsonl(
    core: Core,
    prompt: str,
    *,
    session_id: str | None,
    max_steps: int | None,
    root_action_budget: int | None,
    interaction: Literal["interactive", "unattended"] | None,
) -> CoreResult:
    """Execute one `core.run` while streaming committed session events as flushed JSON lines."""
    if session_id is None:
        target_session_id = core.create_session().session_id
        cursor = 0
    else:
        target_session_id = session_id
        try:
            cursor = core.session(target_session_id).last_event_sequence
        except UnknownSession:
            cursor = 0
    result_box: list[CoreResult] = []
    error_box: list[BaseException] = []
    done = threading.Event()

    def _worker() -> None:
        try:
            result_box.append(
                core.run(
                    prompt,
                    session_id=target_session_id,
                    max_steps=max_steps,
                    root_action_budget=root_action_budget,
                    interaction=interaction,
                )
            )
        except BaseException as exc:
            error_box.append(exc)
        finally:
            done.set()
            core.notify_commit()

    def _flush_events() -> None:
        nonlocal cursor
        while True:
            try:
                batch = core.events_after(target_session_id, after_sequence=cursor, limit=100)
            except UnknownSession:
                return
            if not batch:
                return
            for event in batch:
                print(json.dumps(event_payload(target_session_id, event), ensure_ascii=False, allow_nan=False), flush=True)
                cursor = event.sequence
            if len(batch) < 100:
                return

    worker = threading.Thread(target=_worker, name="voidcode-cli-run", daemon=True)
    worker.start()
    try:
        while not done.is_set():
            generation = core.commit_generation
            _flush_events()
            if done.is_set():
                break
            core.wait_for_commit(generation, 0.5)
    finally:
        worker.join()
    _flush_events()
    if error_box:
        raise error_box[0]
    result = result_box[0]
    print(json.dumps({"type": "run_result", "result": result.as_payload()}, ensure_ascii=False, allow_nan=False), flush=True)
    return result


def _dispatch(core: Core, args: argparse.Namespace) -> int:
    if args.command == "run":
        prompt = _resolve_run_prompt(args.prompt)
        if getattr(args, "stream_jsonl", False):
            result = _run_stream_jsonl(
                core,
                prompt,
                session_id=args.session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                interaction=args.interaction,
            )
        else:
            result = core.run(
                prompt,
                session_id=args.session_id,
                max_steps=args.max_steps,
                root_action_budget=args.root_action_budget,
                interaction=args.interaction,
            )
            print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "resume":
        result = core.resume(args.session_id, args.resume_request.spec)
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "answer-ask":
        result = core.answer_ask(
            args.session_id,
            args.request_id,
            args.parsed_values,
            expected_revision=args.expected_revision,
        )
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "cancel-ask":
        result = core.cancel_ask(
            args.session_id,
            args.request_id,
            expected_revision=args.expected_revision,
        )
        print(json.dumps(result.as_payload(), ensure_ascii=False, allow_nan=False))
        return 130 if result.status == "interrupted" else 1 if result.status == "failed" else 0
    if args.command == "approval-policies":
        if args.revoke:
            revoked = core.revoke_approval_policy(args.session_id, args.revoke)
            print(json.dumps({"revoked": revoked}))
            return 0 if revoked else 1
        policies = core.list_approval_policies(args.session_id)
        print(json.dumps([p.as_payload() for p in policies], ensure_ascii=False))
        return 0
    if args.command == "create-session":
        record = core.create_session(args.session_id)
        print(json.dumps(session_payload(record), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "rewind":
        if args.points:
            points = core.rewind_points(args.session_id)
            print(json.dumps({"session_id": args.session_id, "points": [pt.as_payload() for pt in points]}, ensure_ascii=False, allow_nan=False))
            return 0
        if args.plan:
            plan = core.rewind_plan(
                args.session_id,
                before_sequence=args.before_sequence,
                through_sequence=args.through_sequence,
            )
            print(json.dumps(plan.as_payload(), ensure_ascii=False, allow_nan=False))
            return 0
        if args.include_conflicts and not args.restore_files:
            raise ValueError("--include-conflicts requires --restore-files")
        catalog_snapshot = core.command_catalog()
        if args.restore_files and not any(cmd.name == "snapshots.restore" for cmd in catalog_snapshot.commands):
            raise ValueError("snapshots.restore command unavailable: enable the snapshots plugin to restore workspace files")
        receipt = core.rewind_session(
            args.session_id,
            before_sequence=args.before_sequence,
            through_sequence=args.through_sequence,
            new_session_id=args.new_session_id,
            cancel_active=not args.no_cancel_active,
        )
        payload = receipt.as_payload()
        if args.restore_files:
            child_cuts = (
                {child.source_child_id: child.through_sequence for child in receipt.effects.forked_children} if receipt.effects is not None else {}
            )
            restore_res = core.invoke_command(
                receipt.session.session_id,
                "snapshots.restore",
                {
                    "source_session_id": receipt.source_session_id,
                    "through_sequence": receipt.through_sequence,
                    "include_conflicts": args.include_conflicts,
                    **({"child_cuts": child_cuts} if child_cuts else {}),
                },
                expected_revision=catalog_snapshot.revision_id,
            )
            if restore_res.status == "pending_confirmation" and restore_res.confirmation is not None:
                restore_res = core.confirm_action(
                    receipt.session.session_id,
                    restore_res.confirmation.request_id,
                    "allow",
                    expected_revision=catalog_snapshot.revision_id,
                )
            payload["file_restore"] = (
                json_wire_object(restore_res.data) if restore_res.data is not None else {"status": restore_res.status, "error": restore_res.error}
            )
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "sessions":
        records = core.sessions(limit=args.limit)
        session_ids = [record.session_id for record in records]
        metas = core.store.session_metas(session_ids)
        origins = core.store.session_fork_origins(session_ids)
        payloads = [
            session_payload(
                record,
                summary=meta[0],
                created_at=meta[1],
                updated_at=meta[2],
                forked_from_session_id=None if fork_origin is None else fork_origin[0],
                forked_through_sequence=None if fork_origin is None else fork_origin[1],
            )
            for record in records
            for meta in (metas.get(record.session_id, (None, None, None)),)
            for fork_origin in (origins.get(record.session_id),)
        ]
        print(json.dumps({"sessions": payloads}, ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "catalog":
        catalog = core.command_catalog()
        print(json.dumps(catalog.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "invoke":
        result = core.invoke_command(
            args.session_id,
            _resolve_command_name(core, args.name),
            args.parsed_arguments,
            expected_revision=args.expected_revision,
        )
        payload = result.as_payload()
        settled = _waited_background(core, args, result)
        if settled is not None:
            payload["background"] = settled
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        if settled is not None and any(item.get("status") in ("failed", "interrupted", "pending", "running", "claimed") for item in settled):
            return 1
        return 0 if result.status == "ok" else 2 if result.status == "pending_confirmation" else 1
    if args.command == "confirm":
        result = core.confirm_action(
            args.session_id,
            args.request_id,
            args.decision,
            expected_revision=args.expected_revision,
        )
        payload = result.as_payload()
        settled = _waited_background(core, args, result)
        if settled is not None:
            payload["background"] = settled
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
        if settled is not None and any(item.get("status") in ("failed", "interrupted", "pending", "running", "claimed") for item in settled):
            return 1
        return 0 if result.status == "ok" else 2 if result.status == "pending_confirmation" else 1
    if args.command == "views":
        snapshot = core.plugin_views(args.session_id)
        print(json.dumps(snapshot.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "drain":
        results = core.drain_continuations(args.session_id, limit=args.limit)
        print(json.dumps({"continuations": [item.as_payload() for item in results]}, ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "usage":
        report = core.usage(args.session_id, since_sequence=args.since_sequence, until_sequence=args.until_sequence)
        print(json.dumps(report.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    if args.command == "trace":
        report = core.trace(
            args.session_id,
            since_sequence=args.since_sequence,
            until_sequence=args.until_sequence,
            include_children=not args.no_children,
        )
        print(json.dumps(report.as_payload(), ensure_ascii=False, allow_nan=False))
        return 0
    raise AssertionError(f"unhandled command: {args.command}")


def _waited_background(core: Core, args: argparse.Namespace, result: CommandResult) -> list[dict[str, object]] | None:
    """Wait after the command already committed, following the receipt's action when it has one."""
    if not getattr(args, "wait_background", False):
        return None
    timeout = float(args.wait_timeout)
    # Only an ok receipt names the action to follow; anything else waits on nothing stale.
    action_id: str | None = None
    if result.status == "ok" and isinstance(result.data, Mapping):
        candidate = result.data.get("action_id")
        if isinstance(candidate, str) and candidate:
            action_id = candidate
    if result.status != "ok":
        return []
    try:
        settled = core.wait_background_actions(args.session_id, action_id=action_id, timeout_seconds=float(timeout))
    except RuntimeError as exc:
        return [{"action_id": action_id or "", "status": "failed", "error": str(exc)}]
    return [dict(item) for item in settled]


if __name__ == "__main__":
    raise SystemExit(main())
