"""One revision's slash paths for discovery and dispatch."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from voidcode.sdk.command_help import command_usage, public_command_parts
from voidcode.sdk.commands import CommandDescriptor, PrefixEntry, SlashEntry


@dataclass(frozen=True, slots=True)
class TuiControl:
    """A client-owned control, not an admitted plugin command."""

    name: str
    argument_hint: str
    summary: str
    slash_visible: bool = True

    @property
    def usage(self) -> str:
        return f"{self.name} {self.argument_hint}" if self.argument_hint else self.name


_TUI_CONTROLS = (
    TuiControl(
        "session",
        "[id|--include-archived|search <query>|archive [id]|unarchive [id]|prune-plan [id]]",
        "Browse, search, switch, or manage archived sessions.",
    ),
    TuiControl("new", "", "Create a new session."),
    TuiControl("rewind", "[turn|last]", "Fork back to before a prior user message."),
    TuiControl("model", "[provider/model]", "Browse or switch the model."),
    TuiControl("login", "[provider [--api-key|--no-browser]]", "Sign in or store a provider API key."),
    TuiControl("effort", "[level|off]", "Show or set the reasoning effort."),
    TuiControl("permissions", "", "Inspect active capabilities and revoke session approval rules."),
    TuiControl("theme", "[name]", "Browse or switch the TUI color theme."),
    TuiControl("hotkeys", "", "Browse active keyboard shortcuts and chords."),
    TuiControl("palette", "", "Open fuzzy command palette (M-x / Telescope)."),
    TuiControl("edit", "[path]", "Edit composer draft or file in $VISUAL/$EDITOR."),
    TuiControl("views", "[owner.name]", "Inspect all admitted plugin views for this session."),
    TuiControl("trace", "", "Inspect span timing, TTFT, token speed, cost, and truncation metrics."),
    TuiControl("usage", "", "Show session token usage, cache rate, cost, and speed (see /trace for spans)."),
    TuiControl("thinking", "[on|off|toggle]", "Browse committed reasoning blocks or toggle inline expansion."),
    TuiControl("output", "<number>", "Show the full output of one numbered transcript result."),
    TuiControl("copy", "", "Browse and copy code blocks, diffs, or replies to clipboard."),
    TuiControl("export", "[md|markdown|jsonl] [path]", "Export session transcript to Markdown or JSONL."),
    TuiControl("quit", "", "Exit the TUI."),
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
    replacement: str | None = None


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

    def help_target(self, topic: str) -> _Target | None:
        """Exact advertised slash path; never dispatch an ancestor or guess a canonical ID."""
        return self._targets.get(tuple(topic.removeprefix("/").split()))

    def _complete_help_topic(self, tail: str) -> ArgumentSuggestions | None:
        prefix = tail.removeprefix("/")
        leading = "/" if tail.startswith("/") else ""
        suggestions = [
            SlashSuggestion(f"{leading}{' '.join(path)}", self._details[path], False)
            for path in sorted(self._details)
            if " ".join(path).startswith(prefix)
        ]
        return ArgumentSuggestions(suggestions, tail) if suggestions else None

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
        target = match.target
        if isinstance(target, TuiControl):
            if target.name == "edit":
                return PathArgumentHint(query=tail)
            if target.name == "export":
                parts = tail.split(maxsplit=1)
                if parts and parts[0].casefold() in _EXPORT_FORMATS and (len(parts) == 2 or tail[-1].isspace()):
                    return PathArgumentHint(query=parts[1] if len(parts) == 2 else "")
        if not tail or tail[-1].isspace():
            preceding: tuple[str, ...] = tuple(tail.split())
            partial = ""
        else:
            words = tail.split()
            preceding = tuple(words[:-1])
            partial = words[-1]

        if isinstance(target, TuiControl):
            if preceding:
                if len(preceding) == 1:
                    sub = preceding[0].casefold()
                    if target.name == "session" and sub in _SESSION_ID_SUBCOMMANDS:
                        include_archived, only_archived = _SESSION_ID_SUBCOMMANDS[sub]
                        return SessionArgumentHint(query=partial, include_archived=include_archived, only_archived=only_archived)
                return None
            raw_options = list((local_choices or {}).get(target.name, ()))
        elif isinstance(target, CommandDescriptor):
            if tail.lstrip().startswith("{"):
                return _json_object_key_completion(tail, target.argument_schema)
            if target.owner == "core" and target.name == "help":
                return self._complete_help_topic(tail)
            if not preceding and isinstance(target.entry, SlashEntry) and target.entry.argument is not None:
                raw_options = _schema_argument_choices(target.argument_schema, target.entry.argument)
            else:
                return None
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


def _schema_type_summary(node: Mapping[str, object]) -> str:
    declared = node.get("type")
    if isinstance(declared, str):
        return declared
    if isinstance(declared, (list, tuple)):
        types = [str(item) for item in declared if isinstance(item, str)]
        if types:
            return " | ".join(types)
    for branch_key in ("anyOf", "oneOf"):
        branches = node.get(branch_key)
        if isinstance(branches, (list, tuple)):
            parts: list[str] = []
            for branch in branches:
                if isinstance(branch, Mapping):
                    summary = _schema_type_summary(branch)
                    if summary and summary not in parts:
                        parts.append(summary)
            if parts:
                return " | ".join(parts)
    if "enum" in node:
        return "enum"
    return "any"


def _scan_json_key_position(raw: str) -> tuple[str, str, set[str]] | None:
    """Return ``(partial_token, key_prefix, used_keys)`` when caret expects a top-level JSON key."""
    start = raw.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    string_start = -1
    expect = "root"
    pending_key: str | None = None
    used_keys: set[str] = set()
    bare_start: int | None = None

    index = start
    length = len(raw)
    while index < length:
        ch = raw[index]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                if depth == 1 and expect in {"key_or_end", "key"}:
                    try:
                        decoded = json.loads(raw[string_start : index + 1])
                    except json.JSONDecodeError:
                        decoded = raw[string_start + 1 : index]
                    pending_key = decoded if isinstance(decoded, str) else None
                    expect = "colon"
            index += 1
            continue

        if ch.isspace():
            if depth == 1 and bare_start is not None:
                return None
            index += 1
            continue
        if ch == '"':
            if depth == 1 and bare_start is not None:
                return None
            in_string = True
            escape = False
            string_start = index
            if depth == 1 and expect == "value":
                expect = "comma_or_end"
            index += 1
            continue
        if ch == "{":
            if depth == 0:
                depth = 1
                expect = "key_or_end"
            else:
                depth += 1
            index += 1
            continue
        if ch == "[":
            depth += 1
            index += 1
            continue
        if ch in "}]":
            depth -= 1
            if depth <= 0:
                return None
            if depth == 1 and expect == "value":
                expect = "comma_or_end"
            index += 1
            continue
        if depth == 1:
            if expect == "colon":
                if ch != ":":
                    return None
                if pending_key is not None:
                    used_keys.add(pending_key)
                pending_key = None
                expect = "value"
            elif expect in {"key_or_end", "key"}:
                if bare_start is None:
                    if not (ch.isalnum() or ch in "_-"):
                        return None
                    bare_start = index
                elif not (ch.isalnum() or ch in "_-"):
                    return None
            elif expect == "value":
                if ch == ",":
                    return None
                expect = "comma_or_end"
            elif expect == "comma_or_end":
                if ch == ",":
                    expect = "key"
                    bare_start = None
        index += 1

    if depth != 1 or expect not in {"key_or_end", "key"}:
        return None
    if in_string:
        partial = raw[string_start:]
        return partial, raw[string_start + 1 :], used_keys
    if bare_start is not None:
        partial = raw[bare_start:]
        return partial, partial, used_keys
    return "", "", used_keys


def _json_object_key_completion(tail: str, schema: Mapping[str, object]) -> ArgumentSuggestions | None:
    """Suggest unused top-level JSON object field names from a command's argument schema."""
    properties = schema.get("properties")
    if not isinstance(properties, Mapping) or not properties:
        return None
    position = _scan_json_key_position(tail)
    if position is None:
        return None
    partial, key_prefix, used_keys = position
    raw_required = schema.get("required")
    required = {item for item in raw_required if isinstance(item, str)} if isinstance(raw_required, (list, tuple, set, frozenset)) else set()
    lowered = key_prefix.casefold()
    ordered_names = sorted((name for name in properties if isinstance(name, str)), key=lambda name: name not in required)
    suggestions: list[SlashSuggestion] = []
    for name in ordered_names:
        if name in used_keys or not name.casefold().startswith(lowered):
            continue
        spec = properties[name]
        if isinstance(spec, Mapping):
            req_label = "required" if name in required else "optional"
            type_label = _schema_type_summary(spec)
            desc = spec.get("description")
            detail = f"{req_label}, {type_label} — {desc}" if isinstance(desc, str) and desc else f"{req_label}, {type_label}"
        else:
            detail = "required" if name in required else "optional"
        suggestions.append(SlashSuggestion(name, detail, False, replacement=f"{json.dumps(name)}: "))
    if not suggestions:
        return None
    return ArgumentSuggestions(suggestions, partial)
