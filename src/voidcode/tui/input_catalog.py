"""One revision's slash paths for discovery and dispatch."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from voidcode.sdk.command_help import command_usage, public_command_parts
from voidcode.sdk.commands import CommandDescriptor, PrefixEntry, SlashEntry


@dataclass(frozen=True, slots=True)
class TuiControl:
    """A client-owned control, not an admitted plugin command."""

    name: str
    usage: str
    summary: str
    slash_visible: bool = True


_TUI_CONTROLS = (
    TuiControl(
        "session",
        "session [id|--include-archived|search <query>|archive [id]|unarchive [id]|prune-plan [id]]",
        "Browse, search, switch, or manage archived sessions.",
    ),
    TuiControl("new", "new", "Create a new session."),
    TuiControl("rewind", "rewind [turn|last]", "Fork back to before a prior user message."),
    TuiControl("model", "model [provider/model]", "Browse or switch the model."),
    TuiControl("effort", "effort [level|off]", "Show or set the reasoning effort."),
    TuiControl("permissions", "permissions", "Inspect active capabilities and revoke session approval rules.", slash_visible=False),
    TuiControl("theme", "theme [name]", "Browse or switch the TUI color theme."),
    TuiControl("hotkeys", "hotkeys", "Browse active keyboard shortcuts and chords.", slash_visible=False),
    TuiControl("palette", "palette", "Open fuzzy command palette (M-x / Telescope)."),
    TuiControl("edit", "edit [path]", "Edit composer draft or file in $VISUAL/$EDITOR."),
    TuiControl("views", "views [owner.name]", "Inspect all admitted plugin views for this session.", slash_visible=False),
    TuiControl("trace", "trace", "Inspect span timing, TTFT, token speed, cost, and truncation metrics."),
    TuiControl("thinking", "thinking [on|off|toggle]", "Browse committed reasoning blocks or toggle inline expansion."),
    TuiControl("copy", "copy", "Browse and copy code blocks, diffs, or replies to clipboard."),
    TuiControl("export", "export [md|markdown|jsonl] [path]", "Export session transcript to Markdown or JSONL."),
    TuiControl("quit", "quit", "Exit the TUI."),
)

_LOCAL_PATHS = {(control.name,): control for control in _TUI_CONTROLS}
type _Path = tuple[str, ...]
type _Target = TuiControl | CommandDescriptor


@dataclass(frozen=True, slots=True)
class SlashMatch:
    target: _Target | None  # None marks an ambiguous path, not an ancestor fallback.
    arguments: str


@dataclass(frozen=True, slots=True)
class PrefixMatch:
    target: CommandDescriptor | None
    entry: PrefixEntry | None
    arguments: str
    revision: str


@dataclass(frozen=True, slots=True)
class SlashSuggestion:
    path: str
    detail: str
    has_children: bool


@dataclass(frozen=True, slots=True)
class ArgumentSuggestions:
    suggestions: list[SlashSuggestion]
    partial: str


@dataclass(frozen=True, slots=True)
class PathArgumentHint:
    query: str


@dataclass(frozen=True, slots=True)
class SessionArgumentHint:
    query: str
    include_archived: bool = False
    only_archived: bool = False


type ArgumentCompletion = ArgumentSuggestions | PathArgumentHint | SessionArgumentHint

_EXPORT_FORMATS = frozenset({"md", "markdown", "jsonl"})
_SESSION_ID_SUBCOMMANDS: Mapping[str, tuple[bool, bool]] = {
    "archive": (False, False),
    "unarchive": (True, True),
    "prune-plan": (True, True),
}


class InputCatalog:
    """One immutable revision's slash and punctuation-prefix input routes."""

    __slots__ = ("commands", "revision", "_targets", "_prefixes", "_branches", "_details", "_depth")

    def __init__(self, commands: tuple[CommandDescriptor, ...] = (), *, revision: str = "") -> None:
        self.commands = commands
        self.revision = revision
        targets: dict[_Path, _Target | None] = dict(_LOCAL_PATHS)
        prefixes: dict[str, CommandDescriptor | None] = {}
        for command in commands:
            entry = command.entry
            if isinstance(entry, PrefixEntry):
                prefixes[entry.prefix] = command if entry.prefix not in prefixes else None
                continue
            if not isinstance(entry, SlashEntry):
                continue
            path = public_command_parts(command)
            if path is None or path in _LOCAL_PATHS:
                continue
            targets[path] = None if path in targets else command
        self._targets = targets
        self._prefixes = prefixes
        self._depth = max(map(len, targets))

        branches: dict[_Path, set[str]] = {}
        details: dict[_Path, str] = {}
        for path, target in targets.items():
            if isinstance(target, TuiControl) and path == (target.name,):
                if not target.slash_visible:
                    continue
                usage, summary = f"/{target.usage}", target.summary
            elif isinstance(target, CommandDescriptor):
                usage, summary = command_usage(target), target.description
            else:
                continue
            spelling = f"/{' '.join(path)} "
            hints = usage[len(spelling) :].strip() if usage.startswith(spelling) else ""
            details[path] = f"{hints} — {summary}" if hints else summary
            for index, part in enumerate(path):
                branches.setdefault(path[:index], set()).add(part)
        self._branches = {parent: tuple(sorted(parts)) for parent, parts in branches.items()}
        self._details = details

    @staticmethod
    def is_local(path: str) -> bool:
        return (path,) in _LOCAL_PATHS

    def is_prefix(self, text: str) -> bool:
        """Whether the first draft character names a declared prefix route."""
        return bool(text) and text[0] in self._prefixes

    def lookup_prefix(self, text: str) -> CommandDescriptor | None:
        """Return the unambiguous descriptor for a leading prefix without slicing its tail."""
        if not self.is_prefix(text):
            return None
        return self._prefixes[text[0]]

    def resolve_prefix(self, text: str) -> PrefixMatch | None:
        """Bind the complete raw tail to the declared field for this revision."""
        if not self.is_prefix(text):
            return None
        target = self._prefixes[text[0]]
        entry = target.entry if target is not None and isinstance(target.entry, PrefixEntry) else None
        return PrefixMatch(target, entry, text[1:], self.revision)

    def resolve(self, text: str) -> SlashMatch | None:
        """Match the longest slash path, keeping the original argument text."""
        words = tuple(text.split(maxsplit=self._depth))
        for size in range(min(len(words), self._depth), 0, -1):
            path = words[:size]
            if path in self._targets:
                tail = text.split(maxsplit=size)[size] if len(words) > size else ""
                return SlashMatch(self._targets[path], tail)
        return None

    def complete(self, prefix: str) -> list[SlashSuggestion]:
        words = tuple(prefix.split())
        parent, partial = (words[:-1], words[-1]) if words and not prefix[-1].isspace() else (words, "")
        suggestions: list[SlashSuggestion] = []
        for part in self._branches.get(parent, ()):
            if part.startswith(partial):
                path = (*parent, part)
                children = self._branches.get(path, ())
                detail = self._details.get(path)
                if detail is None:
                    detail = f"Subcommands: {', '.join(children)}"
                suggestions.append(SlashSuggestion(f"/{' '.join(path)}", detail, bool(children)))
        return suggestions

    def expand(self, candidate: str, *, tab: bool) -> str | None:
        """Tab enters a branch; Enter only does so for a namespace without a command."""
        if not candidate.startswith("/"):
            return None
        path = tuple(candidate[1:].split())
        if path in self._branches and (tab or path not in self._details):
            return f"{candidate} "
        return None

    def complete_arguments(
        self,
        prefix: str,
        *,
        local_choices: Mapping[str, Sequence[tuple[str, str]]] | None = None,
    ) -> ArgumentCompletion | None:
        """Complete first- or second-argument options from local state, paths, sessions, or schema."""
        if not prefix or not any(ch.isspace() for ch in prefix):
            return None
        match = self.resolve(prefix)
        if match is None or match.target is None:
            return None
        tail = match.arguments
        if not tail or tail[-1].isspace():
            preceding: tuple[str, ...] = tuple(tail.split())
            partial = ""
        else:
            words = tail.split()
            preceding = tuple(words[:-1])
            partial = words[-1]

        target = match.target
        if isinstance(target, TuiControl):
            if preceding:
                if len(preceding) == 1:
                    sub = preceding[0].casefold()
                    if target.name == "export" and sub in _EXPORT_FORMATS:
                        return PathArgumentHint(query=partial)
                    if target.name == "session" and sub in _SESSION_ID_SUBCOMMANDS:
                        include_archived, only_archived = _SESSION_ID_SUBCOMMANDS[sub]
                        return SessionArgumentHint(query=partial, include_archived=include_archived, only_archived=only_archived)
                return None
            if target.name == "edit":
                return PathArgumentHint(query=partial)
            raw_options = list((local_choices or {}).get(target.name, ()))
        elif not preceding and isinstance(target, CommandDescriptor) and isinstance(target.entry, SlashEntry) and target.entry.argument is not None:
            raw_options = _schema_argument_choices(target.argument_schema, target.entry.argument)
        else:
            return None

        if not raw_options:
            return None
        lowered = partial.casefold()
        suggestions = [SlashSuggestion(value, detail, False) for value, detail in raw_options if value.casefold().startswith(lowered)]
        if not suggestions:
            return None
        return ArgumentSuggestions(suggestions, partial)

    def namespace_hint(self, text: str) -> str | None:
        words = tuple(text.split(maxsplit=self._depth))
        for size in range(min(len(words), self._depth), 0, -1):
            path = words[:size]
            if children := self._branches.get(path):
                return f"/{' '.join(path)} subcommands: {', '.join(children)}"
        return None


def _schema_argument_choices(schema: Mapping[str, object], arg_name: str) -> list[tuple[str, str]]:
    """Extract literal/enum/boolean suggestions for a named schema property."""
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return []
    prop = properties.get(arg_name)
    if not isinstance(prop, Mapping):
        return []
    detail = str(prop.get("description") or f"{arg_name} option")
    seen: set[str] = set()
    choices: list[tuple[str, str]] = []

    def _collect(node: Mapping[str, object]) -> None:
        enum_vals = node.get("enum")
        if isinstance(enum_vals, (list, tuple)):
            for item in enum_vals:
                if item is None or isinstance(item, (dict, list)):
                    continue
                token = str(item).lower() if isinstance(item, bool) else str(item)
                if token and token not in seen:
                    seen.add(token)
                    choices.append((token, detail))
        if "const" in node and node["const"] is not None and not isinstance(node["const"], (dict, list)):
            const_val = node["const"]
            token = str(const_val).lower() if isinstance(const_val, bool) else str(const_val)
            if token and token not in seen:
                seen.add(token)
                choices.append((token, detail))
        if node.get("type") == "boolean":
            for token in ("true", "false"):
                if token not in seen:
                    seen.add(token)
                    choices.append((token, detail))
        for branch_key in ("anyOf", "oneOf"):
            branches = node.get(branch_key)
            if isinstance(branches, (list, tuple)):
                for branch in branches:
                    if isinstance(branch, Mapping):
                        _collect(branch)

    _collect(prop)
    return choices
