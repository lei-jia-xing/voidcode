"""One revision's slash paths for discovery and dispatch."""

from __future__ import annotations

from dataclasses import dataclass

from voidcode.sdk.command_help import command_usage, public_command_parts
from voidcode.sdk.commands import CommandDescriptor, PrefixEntry, SlashEntry


@dataclass(frozen=True, slots=True)
class TuiControl:
    """A client-owned control, not an admitted plugin command."""

    name: str
    usage: str
    summary: str


_TUI_CONTROLS = (
    TuiControl("session", "session [id]", "Browse or switch sessions."),
    TuiControl("new", "new", "Create a new session."),
    TuiControl("model", "model [provider/model]", "Browse or switch the model."),
    TuiControl("effort", "effort [level|off]", "Show or set the reasoning effort."),
    TuiControl("permissions", "permissions", "Inspect active capabilities and revoke session approval rules."),
    TuiControl("theme", "theme [name]", "Browse or switch the TUI color theme."),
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
        path = tuple(candidate[1:].split())
        if path in self._branches and (tab or path not in self._details):
            return f"{candidate} "
        return None

    def namespace_hint(self, text: str) -> str | None:
        words = tuple(text.split(maxsplit=self._depth))
        for size in range(min(len(words), self._depth), 0, -1):
            path = words[:size]
            if children := self._branches.get(path):
                return f"/{' '.join(path)} subcommands: {', '.join(children)}"
        return None
