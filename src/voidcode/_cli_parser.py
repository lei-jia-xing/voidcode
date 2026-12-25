"""Argument parsing compiler (from declarative CLI schema) and TUI preference resolution."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ._cli_schema import CLI_SPEC, UNSET, CliCommand, CliOption, CliPositional
from .sdk.json_values import json_wire_object, own_json_object

if TYPE_CHECKING:
    from .config import BannerConfig, TuiBorderName, TuiConfig, TuiStyleName


def _parse_arguments(raw: str, *, field_name: str = "arguments") -> dict[str, object]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} must be a JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{field_name} must be a JSON object")
    return json_wire_object(own_json_object(payload))


def _default_dest(flags: tuple[str, ...]) -> str:
    for flag in flags:
        if flag.startswith("--"):
            return flag[2:].replace("-", "_")
    return flags[0].lstrip("-").replace("-", "_")


def _resolved_default(opt: CliOption, *, suppress_default: bool) -> object:
    if suppress_default:
        return argparse.SUPPRESS
    if opt.default is UNSET:
        return False if opt.action == "store_true" else None
    if opt.action == "append" and isinstance(opt.default, (list, tuple)):
        return list(opt.default)
    return opt.default


class _PrintVersion(argparse.Action):
    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: object, option_string: str | None = None) -> None:
        from . import __version__

        _ = namespace, values, option_string
        print(__version__)
        parser.exit()


def _add_option(target: argparse._ActionsContainer, opt: CliOption, *, suppress_default: bool = False) -> None:
    help_text = opt.help or None
    if opt.action == "version":
        target.add_argument(*opt.flags, action=_PrintVersion, nargs=0, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=help_text)
        return
    dest = opt.dest if opt.dest is not None else _default_dest(opt.flags)
    default_value = _resolved_default(opt, suppress_default=suppress_default)
    if opt.action == "store_true":
        target.add_argument(
            *opt.flags,
            action="store_true",
            dest=dest,
            default=default_value,
            required=opt.required,
            help=help_text,
        )
        return
    arg_type: type[int] | type[Path] | type[str] = int if opt.value_kind == "int" else Path if opt.value_kind in ("path", "dir") else str
    choices = opt.choices or None
    if opt.action == "append":
        target.add_argument(
            *opt.flags,
            action="append",
            dest=dest,
            default=default_value,
            type=arg_type,
            choices=choices,
            required=opt.required,
            metavar=opt.metavar,
            help=help_text,
        )
        return
    target.add_argument(
        *opt.flags,
        dest=dest,
        default=default_value,
        type=arg_type,
        choices=choices,
        required=opt.required,
        metavar=opt.metavar,
        help=help_text,
    )


def _add_positional(target: argparse._ActionsContainer, pos: CliPositional) -> None:
    default_value = None if pos.default is UNSET else pos.default
    target.add_argument(
        pos.name,
        nargs=pos.nargs,
        default=default_value,
        choices=pos.choices or None,
        metavar=pos.metavar,
        help=pos.help or None,
    )


_GLOBAL_OPTIONS_EPILOG = "Global options (before or after any subcommand): -C/--workspace, --state-dir, --json, --text, -q/--quiet"


def _build_subcommands(parser: argparse.ArgumentParser, node: CliCommand, *, suppress_global_defaults: bool) -> None:
    if not node.subcommands:
        return
    dest = node.subcommand_dest or f"{node.name}_command"
    subparsers = (
        parser.add_subparsers(prog=node.name, dest=dest, metavar="COMMAND", title="commands")
        if node is CLI_SPEC
        else parser.add_subparsers(dest=dest, metavar="COMMAND")
    )
    for child in node.subcommands:
        description = child.description or child.help
        epilog = f"{child.epilog}\n\n{_GLOBAL_OPTIONS_EPILOG}" if child.epilog else _GLOBAL_OPTIONS_EPILOG
        child_parser = subparsers.add_parser(
            child.name,
            aliases=child.aliases,
            help=child.help,
            description=description,
            epilog=epilog,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        for pos in child.positionals:
            _add_positional(child_parser, pos)
        for opt in child.options:
            _add_option(child_parser, opt, suppress_default=suppress_global_defaults and opt.is_global)
        _build_subcommands(child_parser, child, suppress_global_defaults=suppress_global_defaults)
    if node is not CLI_SPEC:
        subparsers.required = True


def _root_parser(spec: CliCommand = CLI_SPEC) -> argparse.ArgumentParser:
    """Root options are accepted before or after the subcommand."""
    parser = argparse.ArgumentParser(prog=spec.name, add_help=False)
    for opt in spec.options:
        if opt.is_global:
            _add_option(parser, opt, suppress_default=False)
    return parser


def build_cli_parser(spec: CliCommand = CLI_SPEC, *, interactive: bool = False) -> argparse.ArgumentParser:
    """Build the top-level ``voidcode`` argument parser declaratively from ``CLI_SPEC``."""
    parser = argparse.ArgumentParser(
        prog=spec.name,
        usage=f"{spec.name} [OPTIONS] [PROMPT | COMMAND]",
        description=spec.description,
        epilog=spec.epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        suggest_on_error=True,
    )
    groups: dict[str, argparse._ArgumentGroup] = {}
    for opt in spec.options:
        target: argparse._ActionsContainer = groups.setdefault(opt.group, parser.add_argument_group(opt.group)) if opt.group is not None else parser
        _add_option(target, opt, suppress_default=opt.is_global)
    if interactive or not spec.subcommands:
        for pos in spec.positionals:
            _add_positional(parser, pos)
        parser.set_defaults(command=None)
    else:
        _build_subcommands(parser, spec, suppress_global_defaults=True)
    return parser


def select_cli_parser(remaining: Sequence[str], spec: CliCommand = CLI_SPEC) -> argparse.ArgumentParser:
    """Classify the first positional via the declared root grammar, not its spelling or quoting.

    The probe never dispatches anything. Remaining tokens are parsed strictly by
    the selected grammar; explicit reserved commands never fall back to prompts.
    A literal `--` before the first positional selects the prompt grammar.
    """
    probe = argparse.ArgumentParser(prog=spec.name, add_help=False)
    for opt in spec.options:
        if not opt.is_global:
            _add_option(probe, opt, suppress_default=False)
    probe.add_argument("tail", nargs=argparse.REMAINDER)
    parsed, unknown = probe.parse_known_args(remaining)
    reserved = {name for child in spec.subcommands for name in (child.name, *child.aliases)}
    explicit_command = bool(parsed.tail and parsed.tail[0] in reserved)
    root_help = not parsed.tail and any(flag in unknown for flag in ("-h", "--help"))
    return build_cli_parser(spec, interactive=not (explicit_command or root_help))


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
