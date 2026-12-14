"""Argument parsing and TUI preference resolution for the VoidCode CLI."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from . import __version__
from .sdk.json_values import json_wire_object, own_json_object

if TYPE_CHECKING:
    from .config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName

_DEFAULT_WAIT_TIMEOUT = 300.0


def _parse_arguments(raw: str, *, field_name: str = "arguments") -> dict[str, object]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} must be a JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return json_wire_object(own_json_object(payload))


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


def build_cli_parser() -> argparse.ArgumentParser:
    """Build the top-level ``voidcode`` argument parser and all subcommands."""
    parser = argparse.ArgumentParser(
        prog="voidcode",
        usage="voidcode [OPTIONS] [COMMAND]",
        description="VoidCode: one CLI for every operation.\nRun without a command to open the terminal UI.",
        epilog="Examples:\n"
        "  voidcode\n"
        "  voidcode --server http://127.0.0.1:8000 --token TOKEN --session ID\n"
        '  voidcode run "read README.md"\n'
        "  voidcode session show SESSION --events\n"
        "  voidcode serve --port 8000",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        suggest_on_error=True,
    )
    client = parser.add_argument_group("terminal client (no command)")
    client.add_argument("--server", metavar="URL", default=None, help="Attach to a running server instead of starting one")
    client.add_argument("--token", metavar="TOKEN", default=None, help="Bearer token for --server")
    client.add_argument(
        "--session",
        dest="tui_session_id",
        metavar="ID",
        default=None,
        help="Attach to an existing session (default: latest, or a new one)",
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
        epilog='Example:\n  voidcode run "read README.md" --session ID',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    agents.add_argument("prompt", metavar="PROMPT", help="Prompt to run (use '-' to read UTF-8 prompt from stdin)")
    agents.add_argument("--session", dest="session_id", metavar="ID", default=None, help="Session to continue, or create when absent")
    agents.add_argument("--max-steps", type=int, default=None, metavar="N", help="Optional provider-turn cap for this run")
    agents.add_argument(
        "--root-action-budget",
        type=int,
        default=None,
        metavar="N",
        help="Optional shared root-action cap for this run and its descendants",
    )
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
    resume.add_argument("--max-steps", type=int, default=None, metavar="N", help="Optional provider-turn cap for resumed work")
    resume.add_argument(
        "--extend-root-actions",
        type=int,
        default=None,
        metavar="N",
        help="Explicitly extend an existing finite root-action authorization",
    )

    auth = commands.add_parser(
        "auth",
        help="Manage stored provider credentials",
        description="Store, remove, or check a provider API key in the private auth store without opening a core.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    auth_sub = auth.add_subparsers(dest="auth_command", metavar="COMMAND")
    auth_login = auth_sub.add_parser(
        "login",
        help="Store an API key for a provider (prompted without echo)",
        description="Prompt for an API key and save it to the private auth store for one provider.\nRun /reload afterwards to adopt it.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    auth_login.add_argument("provider", metavar="PROVIDER", help="Provider id from the shipped provider table, or a configured custom provider")
    auth_login.add_argument(
        "--api-key",
        action="store_true",
        help="Store an API key instead of signing in with an account where the provider offers both",
    )
    auth_login.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open a browser; use the provider's other sign-in method (device code or pasted code)",
    )
    auth_logout = auth_sub.add_parser(
        "logout",
        help="Remove a provider's stored credential",
        description="Remove the stored credential for one provider. Environment variables and voidcode.toml are unchanged.",
    )
    auth_logout.add_argument("provider", metavar="PROVIDER", help="Provider id whose stored credential to remove")
    auth_check = auth_sub.add_parser(
        "check",
        help="Report whether a provider credential resolves",
        description="Print the credential check as JSON: exit 0 ready, 1 not ready, 2 invalid stored credential.",
    )
    auth_check.add_argument("provider", metavar="PROVIDER", help="Provider id to check")
    auth_sub.required = True

    session = commands.add_parser(
        "session",
        help="Manage durable sessions, history, branches, and reports",
        description="List, create, inspect, archive, prune, trace, and rewind sessions.",
    )
    session_sub = session.add_subparsers(dest="session_command", metavar="COMMAND")
    session_list = session_sub.add_parser("list", help="List sessions, newest first", description="List this workspace's sessions, newest first.")
    session_list.add_argument("--limit", type=int, default=100, metavar="N", help="Maximum sessions to list (default: 100)")
    session_list.add_argument("--include-archived", action="store_true", help="Include archived branches")
    session_search = session_sub.add_parser(
        "search",
        help="Full-text search across durable session history",
        description="Search committed user/assistant messages across workspace sessions via SQLite FTS5 without starting a core.",
    )
    session_search.add_argument("query", metavar="QUERY", help="Search keywords")
    session_search.add_argument("--limit", type=int, default=20, metavar="N", help="Maximum matching sessions (default: 20)")
    session_search.add_argument("--include-archived", action="store_true", help="Include archived branches")
    session_new = session_sub.add_parser(
        "new", help="Create a session and print it as JSON", description="Create an empty session and print it as JSON."
    )
    session_new.add_argument("--session", dest="session_id", metavar="ID", default=None, help="Session id, generated when absent")
    session_show = session_sub.add_parser(
        "show",
        help="Read durable session history without starting a server",
        description="Read durable session history straight from SQLite: no config, runtime, or revision checks.",
    )
    session_show.add_argument("session_id", metavar="SESSION", help="Session to read")
    session_show.add_argument("--events", action="store_true", help="Include the persisted event history")
    session_archive = session_sub.add_parser(
        "archive", help="Archive a settled session branch", description="Archive a session branch and pause its queued work."
    )
    session_archive.add_argument("session_id", metavar="SESSION", help="Root session of the branch")
    session_unarchive = session_sub.add_parser(
        "unarchive", help="Restore an archived branch", description="Make an archived session branch available for work."
    )
    session_unarchive.add_argument("session_id", metavar="SESSION", help="Root session of the branch")
    session_prune_plan = session_sub.add_parser(
        "prune-plan",
        help="Inspect an archived branch before pruning",
        description="Report an archived branch's persisted footprint and known blockers as JSON.",
    )
    session_prune_plan.add_argument("session_id", metavar="SESSION", help="Root session of the archived branch")
    session_prune = session_sub.add_parser(
        "prune",
        help="Permanently remove one unreferenced archived branch",
        description="Check blockers again under the offline state directory lease, then permanently prune the archived branch.",
    )
    session_prune.add_argument("session_id", metavar="SESSION", help="Root session of the archived branch")
    session_prune.add_argument("--confirm", action="store_true", required=True, help="Confirm permanent deletion of this branch's history")
    session_usage = session_sub.add_parser(
        "usage", help="Print the session usage report as JSON", description="Print the truthful session token usage report as JSON."
    )
    session_usage.add_argument("session_id", metavar="SESSION", help="Session to report on")
    session_usage.add_argument("--since-sequence", type=int, default=0, metavar="SEQ", help="First event sequence to include (default: 0)")
    session_usage.add_argument("--until-sequence", type=int, default=None, metavar="SEQ", help="Last event sequence to include")
    session_trace = session_sub.add_parser(
        "trace",
        help="Print the session span/TTFT and truncation trace report as JSON",
        description="Project session_events into a hierarchical Span tree with TTFT and truncation re-read metrics.",
    )
    session_trace.add_argument("session_id", metavar="SESSION", help="Session to trace")
    session_trace.add_argument("--since-sequence", type=int, default=0, metavar="SEQ", help="First event sequence to include (default: 0)")
    session_trace.add_argument("--until-sequence", type=int, default=None, metavar="SEQ", help="Last event sequence to include")
    session_trace.add_argument("--no-children", action="store_true", help="Exclude delegated child session spans")
    session_rewind = session_sub.add_parser(
        "rewind",
        help="Fork a derived idle session backward to an earlier rewind point",
        description="List rewind points or fork a new idle session containing events before a chosen user message.",
    )
    session_rewind.add_argument("session_id", metavar="SESSION", help="Source session to rewind")
    session_rewind.add_argument("--before-sequence", type=int, default=None, metavar="SEQ", help="Fork right before this USER_MESSAGE sequence")
    session_rewind.add_argument("--through-sequence", type=int, default=None, metavar="SEQ", help="Fork through this exact event sequence")
    session_rewind.add_argument("--new-session", dest="new_session_id", metavar="ID", default=None, help="Target session id, generated when absent")
    session_rewind.add_argument("--points", action="store_true", help="List available user-turn rewind points as JSON instead of forking")
    session_rewind.add_argument("--plan", action="store_true", help="Preview causal subagent/process/state rewind effects as JSON instead of forking")
    session_rewind.add_argument(
        "--no-cancel-active",
        action="store_true",
        help="Refuse rewinding instead of auto-cancelling active descendant subagents or processes",
    )
    session_rewind.add_argument("--restore-files", action="store_true", help="Also restore tracked workspace files via the snapshots plugin")
    session_rewind.add_argument(
        "--include-conflicts",
        action="store_true",
        help="With --restore-files, overwrite files modified outside tracked tools",
    )
    session_rewind.add_argument(
        "--carry-summary",
        action="store_true",
        help="Carry a concise summary of the abandoned branch's dead ends and findings into the forked session",
    )
    session_sub.required = True

    state = commands.add_parser(
        "state",
        help="Inspect and maintain the offline state directory",
        description="Report usage, compact SQLite, garbage-collect unreferenced files, or adopt a build.",
    )
    state_sub = state.add_subparsers(dest="state_command", metavar="COMMAND")
    state_usage = state_sub.add_parser(
        "usage",
        help="Report the state directory's file usage as JSON",
        description="Measure files in the whole state directory without starting the Core.",
    )
    state_usage.add_argument("--artifact-references", action="store_true", help="Scan SQLite values for mentions of stored artifact digests")
    state_sub.add_parser(
        "compact",
        help="Reclaim unused pages in the offline state database",
        description="Repack the SQLite database under an exclusive state directory lease and report its page bytes as JSON.",
    )
    state_gc = state_sub.add_parser(
        "gc",
        help="Preview offline state garbage collection",
        description="Report unused state files. Run with --confirm after stopping all Cores that share the directory.",
    )
    state_gc.add_argument("--spool-age-days", type=int, metavar="DAYS", help="Also consider orphaned managed process logs this old")
    state_gc.add_argument("--confirm", action="store_true", help="Remove the files found under the exclusive state directory lease")
    state_adopt = state_sub.add_parser(
        "adopt",
        help="Adopt the current installation build as the workspace generation",
        description="Adopt this installation build and recover any orphaned run without opening a live core.",
    )
    state_adopt.add_argument(
        "--session",
        dest="session_id",
        metavar="SESSION",
        default=None,
        help="Optional session to check/recover alongside adoption",
    )
    state_sub.required = True

    rpc = commands.add_parser(
        "rpc",
        help="Low-level Core RPC and automation commands",
        description="Inspect the catalog, invoke commands, confirm approvals, drain continuations, and manage asks/policies.",
    )
    rpc_sub = rpc.add_subparsers(dest="rpc_command", metavar="COMMAND")
    rpc_sub.add_parser(
        "catalog", help="Print the admitted command catalog as JSON", description="Print the admitted command catalog and its revision as JSON."
    )
    rpc_invoke = rpc_sub.add_parser(
        "invoke",
        help="Invoke an admitted command and print one JSON result",
        description="Invoke one admitted command and print the result\nas JSON.",
        epilog=(
            "Examples:\n"
            "  voidcode rpc invoke SESSION help \\\n"
            "      --expected-revision ID\n"
            '  voidcode rpc invoke SESSION "goal set" \\\n'
            '      --arguments \'{"objective": "Ship it"}\' \\\n'
            "      --expected-revision ID"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rpc_invoke.add_argument("session_id", metavar="SESSION", help="Session that owns the invocation")
    rpc_invoke.add_argument("name", metavar="NAME", help="Command ID from the catalog, or its space-separated public path")
    rpc_invoke.add_argument("--arguments", default="{}", metavar="JSON", help="Command arguments as a JSON object")
    rpc_invoke.add_argument("--expected-revision", required=True, metavar="ID", help="Capability revision the displayed catalog was captured under")
    rpc_invoke.add_argument(
        "--wait-background",
        action="store_true",
        help="After the command commits, wait for this session's background actions to settle and print their statuses",
    )
    rpc_invoke.add_argument(
        "--wait-timeout", type=float, default=_DEFAULT_WAIT_TIMEOUT, metavar="SECONDS", help="Wait bound for --wait-background (default: 300)"
    )
    rpc_confirm = rpc_sub.add_parser(
        "confirm",
        help="Decide a pending confirmation and print one JSON result",
        description="Decide one stored plugin confirmation and print the result as JSON.",
    )
    rpc_confirm.add_argument("session_id", metavar="SESSION", help="Session that owns the request")
    rpc_confirm.add_argument("request_id", metavar="REQUEST", help="Pending request id")
    rpc_confirm.add_argument("--decision", choices=("allow", "deny"), required=True, help="Decision for the pending request")
    rpc_confirm.add_argument("--expected-revision", required=True, metavar="ID", help="Capability revision the displayed catalog was captured under")
    rpc_confirm.add_argument(
        "--wait-background",
        action="store_true",
        help="After the decision commits, wait for this session's background actions to settle and print their statuses",
    )
    rpc_confirm.add_argument(
        "--wait-timeout", type=float, default=_DEFAULT_WAIT_TIMEOUT, metavar="SECONDS", help="Wait bound for --wait-background (default: 300)"
    )
    rpc_views = rpc_sub.add_parser(
        "views", help="Print this session's plugin views as JSON", description="Print this session's rendered plugin views as JSON."
    )
    rpc_views.add_argument("session_id", metavar="SESSION", help="Session to inspect")
    rpc_drain = rpc_sub.add_parser(
        "drain",
        help="Execute pending continuations and print results as JSON",
        description="Execute pending durable continuations and print their results as JSON.",
    )
    rpc_drain.add_argument("session_id", metavar="SESSION", help="Session to drain")
    rpc_drain.add_argument("--limit", type=int, default=10, metavar="N", help="Maximum continuations (default: 10)")
    rpc_answer_ask = rpc_sub.add_parser(
        "answer-ask", help="Answer a parked ask in a session", description="Answer a parked interactive ask request and continue the run."
    )
    rpc_answer_ask.add_argument("session_id", metavar="SESSION", help="Session with the parked ask")
    rpc_answer_ask.add_argument("request_id", metavar="REQUEST", help="Parked ask request id")
    rpc_answer_ask.add_argument("--values", metavar="JSON", default="{}", help="Answers JSON dictionary (default: {})")
    rpc_answer_ask.add_argument("--expected-revision", metavar="REVISION", required=True, help="Expected capability revision")
    rpc_cancel_ask = rpc_sub.add_parser(
        "cancel-ask",
        help="Cancel a parked ask in a session",
        description="Cancel a parked interactive ask request and continue the run.",
    )
    rpc_cancel_ask.add_argument("session_id", metavar="SESSION", help="Session with the parked ask")
    rpc_cancel_ask.add_argument("request_id", metavar="REQUEST", help="Parked ask request id")
    rpc_cancel_ask.add_argument("--expected-revision", metavar="REVISION", required=True, help="Expected capability revision")
    rpc_policies = rpc_sub.add_parser(
        "approval-policies",
        help="List or revoke session tool approval policies",
        description="List active session tool approval policies or revoke one by rule id.",
    )
    rpc_policies.add_argument("session_id", metavar="SESSION", help="Session id")
    rpc_policies.add_argument("--revoke", metavar="RULE_ID", default=None, help="Revoke a policy rule id")
    rpc_sub.required = True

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
    return parser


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


def _tui_prefs(args: argparse.Namespace, *, workspace: Path) -> _TuiPrefs:
    """Resolve terminal client preferences from the workspace or local config file.

    Embedded reads the workspace file; remote reads the caller's LOCAL cwd file because
    the server owns its own. A missing file falls back to defaults, while a malformed or
    unreadable file fails visibly instead of silently dropping the user's preferences.
    """
    from .config import CONFIG_FILE_NAME, load_config
    from .tui.chrome import resolve_chrome
    from .tui.themes import resolve_theme

    source = workspace if args.server is None else Path.cwd()
    try:
        parsed = load_config(source, allow_missing=True)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read TUI preferences from {source / CONFIG_FILE_NAME}: {exc}") from exc
    chrome = resolve_chrome(parsed.tui)
    try:
        resolve_theme(parsed.tui.theme, tui_config=parsed.tui, surfaces=parsed.tui.surfaces)
    except ValueError as exc:
        raise ValueError(f"cannot resolve TUI theme from {source / CONFIG_FILE_NAME}: {exc}") from exc
    return _TuiPrefs(
        border=chrome.border,
        footer=chrome.footer,
        show_session=parsed.tui.show_session,
        banner=parsed.tui.banner,
        theme=parsed.tui.theme,
        style=chrome.style,
        tui_config=parsed.tui,
        config_dir=source,
    )
