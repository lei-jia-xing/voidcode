"""Declarative CLI schema shared by the ``argparse`` builder and completion generators."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type ValueKind = Literal["none", "str", "int", "path", "dir", "file"]
type OptionAction = Literal["store", "store_true", "append", "version"]


@dataclass(frozen=True, slots=True)
class _UnsetType:
    pass


UNSET = _UnsetType()


@dataclass(frozen=True, slots=True)
class CliOption:
    """Declarative CLI flag shared between ``argparse`` construction and completions."""

    flags: tuple[str, ...]
    help: str = ""
    dest: str | None = None
    action: OptionAction = "store"
    default: object = UNSET
    value_kind: ValueKind = "str"
    choices: tuple[str, ...] = ()
    metavar: str | None = None
    required: bool = False
    is_global: bool = False
    group: str | None = None

    @property
    def takes_value(self) -> bool:
        return self.action in ("store", "append")

    @property
    def repeatable(self) -> bool:
        return self.action == "append"


@dataclass(frozen=True, slots=True)
class CliPositional:
    """Declarative positional CLI argument."""

    name: str
    help: str = ""
    metavar: str | None = None
    nargs: Literal["?", "*"] | None = None
    default: object = UNSET
    choices: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CliCommand:
    """Declarative CLI command or subcommand tree node."""

    name: str
    help: str = ""
    description: str = ""
    epilog: str | None = None
    aliases: tuple[str, ...] = ()
    options: tuple[CliOption, ...] = ()
    positionals: tuple[CliPositional, ...] = ()
    subcommands: tuple[CliCommand, ...] = ()
    subcommand_dest: str | None = None


CLI_SPEC = CliCommand(
    name="voidcode",
    description=(
        "VoidCode: local-first coding agent runtime.\n"
        "Start a fresh interactive session with an optional prompt. "
        "Explicit commands support machine JSON with --json or piped stdout."
    ),
    epilog=(
        "Examples:\n"
        "  voidcode                              Start a fresh interactive session\n"
        '  voidcode "explain src/main.py"         Start interactive work\n'
        "  voidcode -c                           Restore the latest active session\n"
        "  voidcode --session ID                 Restore a named session or unique ID prefix\n"
        "  voidcode -- run                       Treat a reserved command word as the prompt\n"
        '  voidcode run "explain src/main.py"    Run a single prompt\n'
        '  voidcode run -c "fix the tests"       Continue the latest session\n'
        '  voidcode run -i bug.png "what failed" Attach an image to the prompt\n'
        "  voidcode session list                 List workspace sessions\n"
        "  voidcode session show latest --events Inspect latest session history\n"
        "  voidcode session export latest --format md\n"
        "  voidcode auth status                  Inspect configured & stored credentials\n"
        "  voidcode doctor                       Diagnose workspace, state & sandbox\n"
        "  voidcode completions zsh              Generate shell completions"
    ),
    subcommand_dest="command",
    positionals=(CliPositional("initial_prompt", nargs="?", default=None, metavar="PROMPT", help="Optional initial interactive instruction"),),
    options=(
        # Terminal client options (root only)
        CliOption(
            ("--server",),
            metavar="URL",
            default=None,
            help="Attach to a running server instead of starting one",
            group="terminal client (no command)",
        ),
        CliOption(
            ("--token",),
            metavar="TOKEN",
            default=None,
            help="Bearer token for --server",
            group="terminal client (no command)",
        ),
        CliOption(
            ("-s", "--session"),
            dest="tui_session_id",
            metavar="ID",
            default=None,
            help="Restore an existing session by ID or unique prefix",
            group="terminal client (no command)",
        ),
        CliOption(
            ("-c", "--continue"),
            dest="tui_continue_latest",
            action="store_true",
            default=False,
            value_kind="none",
            help="Restore the latest active session in this workspace",
            group="terminal client (no command)",
        ),
        # Global options (accepted before OR after any subcommand)
        CliOption(
            ("-C", "--workspace"),
            dest="workspace",
            default=None,
            value_kind="dir",
            metavar="PATH",
            is_global=True,
            help="Workspace directory holding voidcode.toml (default: current directory)",
            group="workspace & output options",
        ),
        CliOption(
            ("--state-dir",),
            dest="state_dir",
            default=None,
            value_kind="dir",
            metavar="PATH",
            is_global=True,
            help="State directory (default: derived from the workspace)",
            group="workspace & output options",
        ),
        CliOption(
            ("--json",),
            dest="json",
            action="store_true",
            default=False,
            value_kind="none",
            is_global=True,
            help="Force compact JSON output on stdout (default when stdout is piped)",
            group="workspace & output options",
        ),
        CliOption(
            ("--text",),
            dest="text",
            action="store_true",
            default=False,
            value_kind="none",
            is_global=True,
            help="Force human-readable output on stdout (default on interactive TTY)",
            group="workspace & output options",
        ),
        CliOption(
            ("-q", "--quiet"),
            dest="quiet",
            action="store_true",
            default=False,
            value_kind="none",
            is_global=True,
            help="Suppress live progress lines and status footers on stderr",
            group="workspace & output options",
        ),
        CliOption(
            ("-V", "--version"),
            action="version",
            value_kind="none",
            help="Print the version and exit",
            group="workspace & output options",
        ),
    ),
    subcommands=(
        CliCommand(
            name="run",
            help="Run one prompt against the workspace",
            description="Run one agent turn. Piped text follows PROMPT, or supplies the whole prompt when PROMPT is omitted or '-'.",
            epilog=(
                "Examples:\n"
                '  voidcode run "read README.md"\n'
                '  voidcode run -c "follow up on that"\n'
                '  voidcode run -i shot.png "inspect the UI failure"\n'
                '  git diff | voidcode run "review this diff"'
            ),
            positionals=(
                CliPositional(
                    "prompt",
                    nargs="?",
                    default=None,
                    metavar="PROMPT",
                    help="Instruction to send before any piped text (use '-' to read the prompt from stdin)",
                ),
            ),
            options=(
                CliOption(
                    ("-s", "--session"),
                    dest="session_id",
                    metavar="ID",
                    default=None,
                    help="Continue an existing session by ID, unique prefix, or latest",
                ),
                CliOption(
                    ("-c", "--continue"),
                    dest="continue_latest",
                    action="store_true",
                    default=False,
                    value_kind="none",
                    help="Continue the most recent active root conversation in this workspace",
                ),
                CliOption(
                    ("-i", "--image"),
                    dest="images",
                    action="append",
                    default=(),
                    value_kind="file",
                    metavar="PATH",
                    help="Attach a local image (PNG, JPEG, GIF, WebP; repeatable)",
                ),
                CliOption(("--max-steps",), value_kind="int", default=None, metavar="N", help="Optional provider-turn cap for this run"),
                CliOption(
                    ("--output-schema",),
                    value_kind="file",
                    default=None,
                    metavar="FILE",
                    help="Validate the final reply against a JSON Schema file",
                ),
                CliOption(
                    ("--root-action-budget",),
                    value_kind="int",
                    default=None,
                    metavar="N",
                    help="Optional shared root-action cap for this run and its descendants",
                ),
                CliOption(
                    ("--stream-jsonl",),
                    action="store_true",
                    value_kind="none",
                    help="Stream committed events and one terminal run_result JSON line, including setup failures (not with --text)",
                ),
                CliOption(
                    ("--approval-mode",),
                    dest="approval_mode",
                    choices=("ask", "write", "yolo"),
                    default=None,
                    metavar="MODE",
                    help="Override approval mode without modifying voidcode.toml (ask, write, or yolo; needs a fresh state dir)",
                ),
                CliOption(
                    ("--ephemeral",),
                    dest="ephemeral",
                    action="store_true",
                    default=False,
                    value_kind="none",
                    help="Use temporary state outside the workspace, deleted on exit; parked approvals, asks and exhausted budgets cannot be resumed",
                ),
                CliOption(
                    ("--bare",),
                    dest="bare",
                    action="store_true",
                    default=False,
                    value_kind="none",
                    help="Disable hooks, skills, mcp, and .voidcode/plugins for this run without modifying voidcode.toml",
                ),
            ),
        ),
        CliCommand(
            name="resume",
            help="Resume a session, optionally deciding a parked approval",
            description="Resume a session, optionally deciding one parked native tool approval.",
            positionals=(CliPositional("session_id", metavar="SESSION", help="Session to resume"),),
            options=(
                CliOption(("--approval-request-id",), metavar="ID", default=None, help="Parked approval to decide"),
                CliOption(("--decision",), choices=("allow", "deny"), default=None, help="Decision for the parked approval"),
                CliOption(("--reason",), default=None, help="Optional explanation for a denial decision"),
                CliOption(
                    ("--grant-policy",),
                    action="store_true",
                    default=False,
                    value_kind="none",
                    help="Grant session-scoped auto-approval policy for this tool",
                ),
                CliOption(
                    ("--stream-jsonl",),
                    action="store_true",
                    value_kind="none",
                    help="Stream newly committed events and one terminal run_result JSON line, including setup failures (not with --text)",
                ),
                CliOption(("--max-steps",), value_kind="int", default=None, metavar="N", help="Optional provider-turn cap for resumed work"),
                CliOption(
                    ("--extend-root-actions",),
                    value_kind="int",
                    default=None,
                    metavar="N",
                    help="Explicitly extend an existing finite root-action authorization",
                ),
            ),
        ),
        CliCommand(
            name="auth",
            help="Manage stored provider credentials",
            description="Store, remove, or check a provider API key in the private auth store without opening a core.",
            subcommand_dest="auth_command",
            subcommands=(
                CliCommand(
                    name="login",
                    help="Store an API key for a provider (prompted without echo)",
                    description=(
                        "Prompt for an API key and save it to the private auth store for one provider.\nRun /reload afterwards to adopt it."
                    ),
                    positionals=(CliPositional("provider", metavar="PROVIDER", help="Provider id from the shipped table or config"),),
                    options=(
                        CliOption(
                            ("--api-key",),
                            action="store_true",
                            value_kind="none",
                            help="Store an API key instead of signing in with an account where the provider offers both",
                        ),
                        CliOption(
                            ("--no-browser",),
                            action="store_true",
                            value_kind="none",
                            help="Do not open a browser; use the provider's other sign-in method (device code or pasted code)",
                        ),
                    ),
                ),
                CliCommand(
                    name="logout",
                    help="Remove a provider's stored credential",
                    description="Remove the stored credential for one provider. Environment variables and voidcode.toml are unchanged.",
                    positionals=(CliPositional("provider", metavar="PROVIDER", help="Provider id whose stored credential to remove"),),
                ),
                CliCommand(
                    name="check",
                    help="Report whether a provider credential resolves",
                    description="Check credential readiness: exit 0 ready, 1 not ready, 2 invalid stored credential.",
                    positionals=(CliPositional("provider", metavar="PROVIDER", help="Provider id to check"),),
                ),
                CliCommand(
                    name="status",
                    aliases=("list",),
                    help="Summarize configured, stored, and environment provider credentials",
                    description="Inspect credential readiness across configured, stored, and environment-backed providers without printing secrets.",
                ),
            ),
        ),
        CliCommand(
            name="session",
            help="Manage durable sessions, history, branches, and reports",
            description="List, create, inspect, export, archive, prune, trace, and rewind sessions.",
            subcommand_dest="session_command",
            subcommands=(
                CliCommand(
                    name="list",
                    help="List sessions, newest first",
                    description="List this workspace's sessions, newest first.",
                    options=(
                        CliOption(("--limit",), value_kind="int", default=100, metavar="N", help="Maximum sessions to list (default: 100)"),
                        CliOption(("--include-archived",), action="store_true", value_kind="none", help="Include archived branches"),
                    ),
                ),
                CliCommand(
                    name="search",
                    help="Full-text search across durable session history",
                    description="Search committed user/assistant messages across workspace sessions via SQLite FTS5 without starting a core.",
                    positionals=(CliPositional("query", metavar="QUERY", help="Search keywords"),),
                    options=(
                        CliOption(("--limit",), value_kind="int", default=20, metavar="N", help="Maximum matching sessions (default: 20)"),
                        CliOption(("--include-archived",), action="store_true", value_kind="none", help="Include archived branches"),
                    ),
                ),
                CliCommand(
                    name="new",
                    help="Create a session",
                    description="Create an empty session.",
                    options=(CliOption(("--session",), dest="session_id", metavar="ID", default=None, help="Session id, generated when absent"),),
                ),
                CliCommand(
                    name="show",
                    help="Read durable session history without starting a server",
                    description=(
                        "Read durable session history straight from SQLite: no config, runtime, or revision checks. "
                        "Supports 'latest' and unique prefixes."
                    ),
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session id, unique prefix, or 'latest'"),),
                    options=(CliOption(("--events",), action="store_true", value_kind="none", help="Include the persisted event history"),),
                ),
                CliCommand(
                    name="export",
                    help="Export durable session transcript to Markdown or JSONL offline",
                    description="Render a committed session transcript as Markdown or JSONL without starting a Core.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session id, unique prefix, or 'latest'"),),
                    options=(
                        CliOption(
                            ("--format",),
                            choices=("md", "markdown", "jsonl"),
                            default=None,
                            help="Output format (md/markdown or jsonl; inferred from --out suffix or defaults to md)",
                        ),
                        CliOption(("--out",), value_kind="path", default=None, metavar="PATH", help="Write export to PATH instead of stdout"),
                    ),
                ),
                CliCommand(
                    name="archive",
                    help="Archive a settled session branch",
                    description="Archive a session branch and pause its queued work.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Root session of the branch"),),
                ),
                CliCommand(
                    name="unarchive",
                    help="Restore an archived branch",
                    description="Make an archived session branch available for work.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Root session of the branch"),),
                ),
                CliCommand(
                    name="prune-plan",
                    help="Inspect an archived branch before pruning",
                    description="Report an archived branch's persisted footprint and known blockers.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Root session of the archived branch"),),
                ),
                CliCommand(
                    name="prune",
                    help="Permanently remove one unreferenced archived branch",
                    description="Check blockers again under the offline state directory lease, then permanently prune the archived branch.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Root session of the archived branch"),),
                    options=(
                        CliOption(
                            ("--confirm",),
                            action="store_true",
                            required=True,
                            value_kind="none",
                            help="Confirm permanent deletion of this branch's history",
                        ),
                    ),
                ),
                CliCommand(
                    name="usage",
                    help="Show token and cost usage report",
                    description="Show the truthful session token usage report.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session to report on"),),
                    options=(
                        CliOption(
                            ("--since-sequence",),
                            value_kind="int",
                            default=0,
                            metavar="SEQ",
                            help="First event sequence to include (default: 0)",
                        ),
                        CliOption(("--until-sequence",), value_kind="int", default=None, metavar="SEQ", help="Last event sequence to include"),
                    ),
                ),
                CliCommand(
                    name="trace",
                    help="Show hierarchical span/TTFT and truncation trace report",
                    description="Project session_events into a hierarchical Span tree with TTFT and truncation re-read metrics.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session to trace"),),
                    options=(
                        CliOption(
                            ("--since-sequence",),
                            value_kind="int",
                            default=0,
                            metavar="SEQ",
                            help="First event sequence to include (default: 0)",
                        ),
                        CliOption(("--until-sequence",), value_kind="int", default=None, metavar="SEQ", help="Last event sequence to include"),
                        CliOption(("--no-children",), action="store_true", value_kind="none", help="Exclude delegated child session spans"),
                    ),
                ),
                CliCommand(
                    name="rewind",
                    help="Fork a derived idle session backward to an earlier rewind point",
                    description=(
                        "List rewind points or fork a new idle session containing events before a chosen user message.\n"
                        "Defaults to rewinding right before the latest user message when neither --before-sequence "
                        "nor --through-sequence is specified."
                    ),
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Source session to rewind"),),
                    options=(
                        CliOption(
                            ("--before-sequence",),
                            value_kind="int",
                            default=None,
                            metavar="SEQ",
                            help="Fork right before this USER_MESSAGE sequence",
                        ),
                        CliOption(
                            ("--through-sequence",),
                            value_kind="int",
                            default=None,
                            metavar="SEQ",
                            help="Fork through this exact event sequence",
                        ),
                        CliOption(
                            ("--new-session",),
                            dest="new_session_id",
                            metavar="ID",
                            default=None,
                            help="Target session id, generated when absent",
                        ),
                        CliOption(
                            ("--points",),
                            action="store_true",
                            value_kind="none",
                            help="List available user-turn rewind points instead of forking",
                        ),
                        CliOption(
                            ("--plan",),
                            action="store_true",
                            value_kind="none",
                            help="Preview rewind state actions, external effects, and active work remaining on the source branch",
                        ),
                        CliOption(
                            ("--restore-files",),
                            action="store_true",
                            value_kind="none",
                            help="Also restore tracked workspace files via the snapshots plugin",
                        ),
                        CliOption(
                            ("--include-conflicts",),
                            action="store_true",
                            value_kind="none",
                            help="With --restore-files, overwrite files modified outside tracked tools",
                        ),
                        CliOption(
                            ("--carry-summary",),
                            action="store_true",
                            value_kind="none",
                            help="Carry a concise summary of the abandoned branch's dead ends and findings into the forked session",
                        ),
                    ),
                ),
            ),
        ),
        CliCommand(
            name="state",
            help="Inspect and maintain the offline state directory",
            description="Locate retained workspace history, report usage, compact SQLite, collect unreferenced files, or adopt a build.",
            subcommand_dest="state_command",
            subcommands=(
                CliCommand(
                    name="list",
                    help="Locate stored workspaces, including missing or renamed projects",
                    description="List recorded paths under the default state root, or inspect one explicit --state-dir. "
                    "Use -C <original-path> session list/show/export to read retained history without reopening the workspace.",
                ),
                CliCommand(
                    name="usage",
                    help="Report state directory file usage",
                    description="Measure files in the whole state directory without starting the Core.",
                    options=(
                        CliOption(
                            ("--artifact-references",),
                            action="store_true",
                            value_kind="none",
                            help="Scan SQLite values for mentions of stored artifact digests",
                        ),
                    ),
                ),
                CliCommand(
                    name="compact",
                    help="Reclaim unused pages in the offline state database",
                    description="Repack the SQLite database under an exclusive state directory lease and report its page bytes.",
                ),
                CliCommand(
                    name="gc",
                    help="Preview offline state garbage collection",
                    description="Report unused state files. Run with --confirm after stopping all Cores that share the directory.",
                    options=(
                        CliOption(
                            ("--spool-age-days",), value_kind="int", metavar="DAYS", help="Also consider orphaned managed process logs this old"
                        ),
                        CliOption(
                            ("--confirm",),
                            action="store_true",
                            value_kind="none",
                            help="Remove the files found under the exclusive state directory lease",
                        ),
                    ),
                ),
                CliCommand(
                    name="adopt",
                    help="Adopt the current installation build as the workspace generation",
                    description="Adopt this installation build and recover any orphaned run without opening a live core.",
                    options=(
                        CliOption(
                            ("--session",),
                            dest="session_id",
                            metavar="SESSION",
                            default=None,
                            help="Optional session to check/recover alongside adoption",
                        ),
                    ),
                ),
            ),
        ),
        CliCommand(
            name="rpc",
            help="Low-level Core RPC and automation commands",
            description="Inspect the catalog, invoke commands, confirm approvals, drain continuations, and manage asks/policies.",
            subcommand_dest="rpc_command",
            subcommands=(
                CliCommand(
                    name="catalog", help="Inspect the admitted command catalog", description="Print the admitted command catalog and its revision."
                ),
                CliCommand(
                    name="invoke",
                    help="Invoke an admitted command",
                    description="Invoke one admitted command and print the result.",
                    epilog=(
                        "Examples:\n"
                        "  voidcode rpc invoke SESSION help \\\n"
                        "      --expected-revision ID\n"
                        "  voidcode rpc invoke SESSION goal.set \\\n"
                        '      --arguments \'{"objective": "Ship it"}\' \\\n'
                        "      --expected-revision ID"
                    ),
                    positionals=(
                        CliPositional("session_id", metavar="SESSION", help="Session that owns the invocation"),
                        CliPositional("name", metavar="NAME", help="Command ID from the catalog, or its space-separated public path"),
                    ),
                    options=(
                        CliOption(("--arguments",), default="{}", metavar="JSON", help="Command arguments as a JSON object"),
                        CliOption(
                            ("--expected-revision",),
                            required=True,
                            metavar="ID",
                            help="Capability revision the displayed catalog was captured under",
                        ),
                    ),
                ),
                CliCommand(
                    name="confirm",
                    help="Decide a pending confirmation",
                    description="Decide one stored plugin confirmation and print the result.",
                    positionals=(
                        CliPositional("session_id", metavar="SESSION", help="Session that owns the request"),
                        CliPositional("request_id", metavar="REQUEST", help="Pending request id"),
                    ),
                    options=(
                        CliOption(("--decision",), choices=("allow", "deny"), required=True, help="Decision for the pending request"),
                        CliOption(
                            ("--expected-revision",),
                            required=True,
                            metavar="ID",
                            help="Capability revision the displayed catalog was captured under",
                        ),
                    ),
                ),
                CliCommand(
                    name="views",
                    help="Inspect this session's plugin views",
                    description="Print this session's rendered plugin views.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session to inspect"),),
                ),
                CliCommand(
                    name="drain",
                    help="Execute pending continuations",
                    description="Execute pending durable continuations and print their results.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session to drain"),),
                    options=(CliOption(("--limit",), value_kind="int", default=10, metavar="N", help="Maximum continuations (default: 10)"),),
                ),
                CliCommand(
                    name="answer-ask",
                    help="Answer a parked ask in a session",
                    description="Answer a parked interactive ask request and continue the run.",
                    positionals=(
                        CliPositional("session_id", metavar="SESSION", help="Session with the parked ask"),
                        CliPositional("request_id", metavar="REQUEST", help="Parked ask request id"),
                    ),
                    options=(
                        CliOption(("--values",), metavar="JSON", default="{}", help="Answers JSON dictionary (default: {})"),
                        CliOption(("--expected-revision",), metavar="ID", required=True, help="Expected capability revision"),
                    ),
                ),
                CliCommand(
                    name="cancel-ask",
                    help="Cancel a parked ask in a session",
                    description="Cancel a parked interactive ask request and continue the run.",
                    positionals=(
                        CliPositional("session_id", metavar="SESSION", help="Session with the parked ask"),
                        CliPositional("request_id", metavar="REQUEST", help="Parked ask request id"),
                    ),
                    options=(CliOption(("--expected-revision",), metavar="ID", required=True, help="Expected capability revision"),),
                ),
                CliCommand(
                    name="approval-policies",
                    help="List or revoke session tool approval policies",
                    description="List active session tool approval policies or revoke one by rule id.",
                    positionals=(CliPositional("session_id", metavar="SESSION", help="Session id"),),
                    options=(CliOption(("--revoke",), metavar="RULE_ID", default=None, help="Revoke a policy rule id"),),
                ),
            ),
        ),
        CliCommand(
            name="serve",
            help="Run WebSocket/HTTP RPC API server",
            description="Run the VoidCode WebSocket/HTTP RPC API server on loopback.",
            epilog="Example:\n  voidcode serve --port 8000",
            options=(
                CliOption(("--host",), default="127.0.0.1", metavar="HOST", help="Loopback bind address (default: 127.0.0.1)"),
                CliOption(("--port",), value_kind="int", default=8000, metavar="PORT", help="Port, 0 for an ephemeral one (default: 8000)"),
                CliOption(("--bearer-token",), default=None, metavar="TOKEN", help="API bearer token, generated when absent"),
            ),
        ),
        CliCommand(
            name="doctor",
            help="Run offline workspace, credential, sandbox, and state checks",
            description="Check Python runtime, workspace config, credentials, sandbox helper, SQLite schema, and plugins without opening a Core.",
            options=(CliOption(("--plugins",), action="store_true", help="Check local dependencies of enabled bundled plugins"),),
        ),
        CliCommand(
            name="completions",
            help="Generate shell completion script (bash, zsh, fish)",
            description="Print a shell completion script for voidcode to stdout.",
            positionals=(CliPositional("shell", choices=("bash", "zsh", "fish"), metavar="SHELL", help="Target shell (bash, zsh, or fish)"),),
        ),
    ),
)
