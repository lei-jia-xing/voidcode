"""Narrow typed command declarations and invocation models."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from string import punctuation
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

from pydantic import Field, ValidationError

from .arguments import ArgumentInput, _ArgumentSpec, argument_spec, validation_error_message
from .invocation import ToolContext
from .json_values import decode_payload, json_wire_object, own_json_object
from .services import PluginServices
from .tools import ToolEffect

if TYPE_CHECKING:
    from .views import PresentationData

ConfirmationUIType = Literal["notice", "markdown", "fields", "choices", "confirmation", "form", "diff", "status", "table", "json", "media", "ui"]


_SHORTCUT_MODIFIERS: tuple[str, ...] = ("shift", "ctrl", "alt", "super")
_SHORTCUT_MODIFIER_SET: frozenset[str] = frozenset(_SHORTCUT_MODIFIERS)
#: Canonical default-shortcut chords stay short enough for every client keymap.
_MAX_SHORTCUT_CHARS: int = 32


def normalize_default_shortcut(value: str) -> str:
    """Canonical ``modifier+...+base`` chord (Alt+A becomes ``alt+a``)."""
    if not isinstance(value, str):
        raise ValueError("default shortcut must be a string")
    text = value.strip().lower()
    if not text or len(text) > _MAX_SHORTCUT_CHARS:
        raise ValueError(f"default shortcut must be 1..{_MAX_SHORTCUT_CHARS} printable characters")
    parts = text.split("+")
    if len(parts) < 2:
        raise ValueError("default shortcut must carry at least one modifier (e.g. alt+a)")
    *modifiers, base = parts
    if not base or base in _SHORTCUT_MODIFIER_SET:
        raise ValueError("default shortcut needs a non-modifier base key")
    if any(modifier not in _SHORTCUT_MODIFIER_SET for modifier in modifiers):
        raise ValueError("default shortcut modifiers must be ctrl, alt, shift, or super")
    if len(set(modifiers)) != len(modifiers):
        raise ValueError("default shortcut modifiers must not repeat")
    for char in text:
        if char != "+" and (ord(char) < 33 or ord(char) > 126):
            raise ValueError("default shortcut must be printable without whitespace")
    ordered = sorted(modifiers, key=_SHORTCUT_MODIFIERS.index)
    return "+".join([*ordered, base])


@dataclass(frozen=True, slots=True)
class ConfirmationRequest:
    """Request for client/user confirmation before performing a governed command effect."""

    request_id: str
    owner: str
    command_name: str
    arguments: Mapping[str, object]
    ui_type: ConfirmationUIType
    ui_data: Mapping[str, object]
    expected_state_version: int | None = None

    def __post_init__(self) -> None:
        if not self.request_id or not isinstance(self.request_id, str):
            raise ValueError("request_id must be a non-empty string")
        if not self.owner or not isinstance(self.owner, str):
            raise ValueError("owner must be a non-empty string")
        if not self.command_name or not isinstance(self.command_name, str):
            raise ValueError("command_name must be a non-empty string")
        if not isinstance(self.arguments, Mapping):
            raise ValueError("arguments must be a mapping")
        from .views import validate_view_data

        validated_ui_data = validate_view_data(self.ui_type, self.ui_data)
        object.__setattr__(self, "arguments", own_json_object(self.arguments))
        object.__setattr__(self, "ui_data", validated_ui_data)

    def as_payload(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "owner": self.owner,
            "command_name": self.command_name,
            "arguments": json_wire_object(self.arguments),
            "ui_type": self.ui_type,
            "ui_data": json_wire_object(self.ui_data),
            "expected_state_version": self.expected_state_version,
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ConfirmationRequest:
        return decode_payload(ConfirmationRequest, payload, "confirmation request")


@dataclass(frozen=True, slots=True)
class SlashEntry:
    """A command addressable through the client's slash-command surface."""

    kind: Literal["slash"] = field(default="slash", kw_only=True)
    path: tuple[str, ...] = ()
    argument: str | None = None
    hint: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, tuple) or any(
            not isinstance(part, str) or not part or not part.isprintable() or any(char.isspace() for char in part) or "." in part or "/" in part
            for part in self.path
        ):
            raise ValueError("slash entry path must contain non-empty printable command tokens")
        if self.kind != "slash":
            raise ValueError("slash entry kind must be 'slash'")
        _validate_entry_argument(self.argument)
        if self.hint is not None and (not isinstance(self.hint, str) or (self.hint and (not self.hint.strip() or not self.hint.isprintable()))):
            raise ValueError("slash entry hint must be a printable non-empty suffix or an empty string")


@dataclass(frozen=True, slots=True)
class PrefixEntry:
    """A command addressable through a printable punctuation prefix."""

    kind: Literal["prefix"] = field(default="prefix", kw_only=True)
    prefix: str
    argument: str
    label: str
    dialect: Literal["posix", "cmd"] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.prefix, str) or len(self.prefix) != 1 or self.prefix not in punctuation or self.prefix in "/@":
            raise ValueError("prefix entry prefix must be one ASCII punctuation character other than '/' or '@'")
        if self.kind != "prefix":
            raise ValueError("prefix entry kind must be 'prefix'")
        if not isinstance(self.argument, str):
            raise ValueError("prefix entry argument must be a non-empty field name")
        _validate_entry_argument(self.argument)
        if not isinstance(self.label, str) or not self.label.strip() or not self.label.isprintable() or self.label != self.label.strip():
            raise ValueError("prefix entry label must be non-empty printable text")
        if self.dialect not in (None, "posix", "cmd"):
            raise ValueError("prefix entry dialect must be 'posix', 'cmd', or None")


def _validate_entry_argument(argument: str | None) -> None:
    if argument is not None and (
        not isinstance(argument, str) or not argument or not argument.isprintable() or any(char.isspace() for char in argument)
    ):
        raise ValueError("command entry argument must be a non-empty printable field name or None")


CommandEntry = Annotated[SlashEntry | PrefixEntry, Field(discriminator="kind")]


def _entry_payload(entry: CommandEntry | None) -> dict[str, object] | None:
    if entry is None:
        return None
    if isinstance(entry, SlashEntry):
        return {"kind": "slash", "path": list(entry.path), "argument": entry.argument, "hint": entry.hint}
    return {
        "kind": "prefix",
        "prefix": entry.prefix,
        "argument": entry.argument,
        "label": entry.label,
        "dialect": entry.dialect,
    }


def _validate_entry(entry: CommandEntry | None) -> None:
    if entry is not None and not isinstance(entry, (SlashEntry, PrefixEntry)):
        raise ValueError("command entry must be a SlashEntry, PrefixEntry, or None")


def _require_entry_payload(payload: object) -> None:
    if not isinstance(payload, Mapping) or "entry" not in payload:
        raise ValueError("command descriptor payload requires entry")
    entry = payload["entry"]
    if entry is not None and (not isinstance(entry, Mapping) or "kind" not in entry):
        raise ValueError("command descriptor entry payload requires a kind")


@dataclass(frozen=True, slots=True)
class CommandDescriptor:
    """Catalog entry describing a plugin command or reserved core command."""

    name: str
    owner: str
    description: str
    argument_schema: Mapping[str, object] = field(default_factory=dict)
    effects: tuple[ToolEffect, ...] = ()
    busy_gate: bool = False
    entry: CommandEntry | None = field(default_factory=SlashEntry)
    has_input: bool = False
    #: Canonical default-shortcut chords stay short enough for every client keymap.
    default_shortcut: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "argument_schema", own_json_object(self.argument_schema))
        _validate_entry(self.entry)
        if self.default_shortcut is not None:
            object.__setattr__(self, "default_shortcut", normalize_default_shortcut(self.default_shortcut))

    def as_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "owner": self.owner,
            "description": self.description,
            "argument_schema": json_wire_object(self.argument_schema),
            "effects": [e.value for e in self.effects],
            "busy_gate": self.busy_gate,
            "entry": _entry_payload(self.entry),
            "has_input": self.has_input,
            "default_shortcut": self.default_shortcut,
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CommandDescriptor:
        _require_entry_payload(payload)
        return decode_payload(CommandDescriptor, payload, "command descriptor")


@dataclass(frozen=True, slots=True)
class PluginCatalogEntry:
    """One admitted plugin as displayed by the catalog.

    ``name``/``version``/``description`` come from the plugin's optional display-only
    ``plugin.json``. None means "not declared", never a guess.
    """

    id: str
    name: str | None = None
    version: str | None = None
    description: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("plugin catalog entry requires a plugin id")
        for field_name in ("name", "version", "description"):
            value = getattr(self, field_name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"plugin catalog entry {field_name} must be a string or None")

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class CommandCatalog:
    """Command descriptors together with the capability revision they were captured from.

    Clients bind later actions to this revision, so a descriptor can never be
    displayed under one generation and executed under another.
    """

    revision_id: str
    commands: tuple[CommandDescriptor, ...]
    plugins: tuple[PluginCatalogEntry, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.revision_id, str) or not self.revision_id:
            raise ValueError("command catalog requires the capability revision it was captured from")
        object.__setattr__(self, "commands", tuple(self.commands))
        object.__setattr__(self, "plugins", tuple(self.plugins))

    def as_payload(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "commands": [command.as_payload() for command in self.commands],
            "plugins": [plugin.as_payload() for plugin in self.plugins],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CommandCatalog:
        commands = payload.get("commands")
        if not isinstance(commands, (list, tuple)):
            raise ValueError("command catalog payload commands must be a sequence")
        for command in commands:
            _require_entry_payload(command)
        return decode_payload(CommandCatalog, payload, "command catalog")


@dataclass(frozen=True, slots=True)
class CommandPresentation:
    """Bounded command UI, mounted only from a direct receipt, never replay."""

    title: str
    view_type: Literal["notice", "markdown", "fields", "choices", "form", "diff", "status", "table", "json", "media", "ui"]
    data: Mapping[str, object]
    #: Advisory client refresh cadence in ms; only carrying views refresh, only while open.
    refresh_after_ms: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("command presentation title must be non-empty")
        if self.view_type == "confirmation":
            raise ValueError("command presentations cannot carry confirmations")
        if self.refresh_after_ms is not None:
            if type(self.refresh_after_ms) is not int or not 250 <= self.refresh_after_ms <= 60000:
                raise ValueError("refresh_after_ms must be an integer in 250..60000")
        from .views import validate_view_data

        object.__setattr__(self, "data", validate_view_data(self.view_type, self.data))

    def as_payload(self) -> dict[str, object]:
        return {
            "title": self.title,
            "view_type": self.view_type,
            "data": json_wire_object(self.data),
            "refresh_after_ms": self.refresh_after_ms,
        }


def present(title: str, data: PresentationData, *, refresh_after_ms: int | None = None) -> CommandPresentation:
    """Build a typed command presentation via the same bounded view-data wire contract."""
    from .views import _view_payload

    view_type, payload = _view_payload(data)
    if view_type == "confirmation":
        raise ValueError("command presentations cannot carry confirmations")
    return CommandPresentation(title=title, view_type=view_type, data=payload, refresh_after_ms=refresh_after_ms)


@dataclass(frozen=True, slots=True)
class CommandInputSnapshot:
    """Read-only prepared input bound to the generation that produced it."""

    revision_id: str
    presentation: CommandPresentation

    def __post_init__(self) -> None:
        if not self.revision_id:
            raise ValueError("command input requires its captured revision")

    def as_payload(self) -> dict[str, object]:
        return {"revision_id": self.revision_id, "presentation": self.presentation.as_payload()}

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CommandInputSnapshot:
        return decode_payload(CommandInputSnapshot, payload, "command input")


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Outcome of a command invocation, returning data, error, or confirmation request."""

    status: Literal["ok", "error", "pending_confirmation"]
    output: str | None = None
    error: str | None = None
    data: Mapping[str, object] | None = None
    confirmation: ConfirmationRequest | None = None
    presentation: CommandPresentation | None = None

    def __post_init__(self) -> None:
        if self.presentation is not None and self.status != "ok":
            raise ValueError("only successful commands may carry a presentation")
        if self.status == "pending_confirmation":
            if self.confirmation is None:
                raise ValueError("CommandResult with status 'pending_confirmation' requires a confirmation request")
        else:
            if self.confirmation is not None:
                raise ValueError(f"CommandResult with status '{self.status}' cannot carry a confirmation request")

        if self.status == "error":
            if not self.error or not isinstance(self.error, str) or not self.error.strip():
                raise ValueError("CommandResult with status 'error' requires a non-empty error message")

        if self.data is not None:
            object.__setattr__(self, "data", own_json_object(self.data))

    def as_payload(self) -> dict[str, object]:
        return {
            "status": self.status,
            "output": self.output,
            "error": self.error,
            "data": None if self.data is None else json_wire_object(self.data),
            "confirmation": None if self.confirmation is None else self.confirmation.as_payload(),
            "presentation": None if self.presentation is None else self.presentation.as_payload(),
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> CommandResult:
        return decode_payload(CommandResult, payload, "command result")


@dataclass(frozen=True, slots=True)
class CommandInvocation:
    """Context and arguments handed to a command handler."""

    context: ToolContext
    name: str
    arguments: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", own_json_object(self.arguments))


@dataclass(frozen=True, slots=True)
class CommandDefinition:
    """Declared interface and requirements of a registered plugin command."""

    name: str
    description: str
    argument_schema: Mapping[str, object] = field(default_factory=dict)
    effects: frozenset[ToolEffect] | Sequence[ToolEffect] = frozenset()
    busy_gate: bool = False
    entry: CommandEntry | None = field(default_factory=SlashEntry)
    #: Canonical default key chord (e.g. "alt+a"); clients bind it unless reserved or conflicting.
    default_shortcut: str | None = None
    #: Keep the handler's explicit error result and staged events when the command lease is
    #: cancelled. Default false: a cancelled command's partial/paid body is discarded.
    preserve_cancelled_result: bool = False
    #: Retry the handler (bounded) when its commit loses an owner-state CAS. Only declare
    #: this for commands whose external side effects are idempotent: the handler re-runs
    #: from a fresh state read and may repeat its calls.
    retry_state_conflict: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "argument_schema", own_json_object(self.argument_schema))
        if not isinstance(self.effects, frozenset):
            object.__setattr__(self, "effects", frozenset(self.effects))
        _validate_entry(self.entry)
        if type(self.preserve_cancelled_result) is not bool:
            raise ValueError("command preserve_cancelled_result must be a boolean")
        if type(self.retry_state_conflict) is not bool:
            raise ValueError("command retry_state_conflict must be a boolean")
        if self.default_shortcut is not None:
            object.__setattr__(self, "default_shortcut", normalize_default_shortcut(self.default_shortcut))


class CommandHandler[A](Protocol):
    def __call__(self, args: A, /, *, invocation: CommandInvocation, services: PluginServices) -> CommandResult: ...


type PrepareInput = Callable[[CommandInvocation, PluginServices], CommandPresentation]


@dataclass(frozen=True, slots=True)
class Command:
    """An immutable command registration, including optional readonly input preparation."""

    definition: CommandDefinition
    _handler: Callable[[CommandInvocation, PluginServices], CommandResult]
    _arguments: _ArgumentSpec[object]
    prepare_input: PrepareInput | None = None

    def __post_init__(self) -> None:
        if self.definition.argument_schema != self._arguments.schema:
            raise ValueError("command definition must match its registered argument contract")

    def invoke(self, invocation: CommandInvocation, services: PluginServices) -> CommandResult:
        return self._handler(invocation, services)


def command[A](
    *,
    name: str,
    description: str,
    args: ArgumentInput[A],
    effects: frozenset[ToolEffect] | set[ToolEffect] = frozenset(),
    busy_gate: bool = False,
    entry: CommandEntry | None = SlashEntry(),
    default_shortcut: str | None = None,
    preserve_cancelled_result: bool = False,
    retry_state_conflict: bool = False,
    prepare_input: PrepareInput | None = None,
) -> Callable[[CommandHandler[A]], Command]:
    """Declare a command; the argument contract generates its admitted schema."""
    spec = argument_spec(args)
    definition = CommandDefinition(
        name=name,
        description=description,
        argument_schema=spec.schema,
        effects=frozenset(effects),
        busy_gate=busy_gate,
        entry=entry,
        default_shortcut=default_shortcut,
        preserve_cancelled_result=preserve_cancelled_result,
        retry_state_conflict=retry_state_conflict,
    )

    def register(handler: CommandHandler[A]) -> Command:
        def execute(invocation: CommandInvocation, services: PluginServices) -> CommandResult:
            try:
                parsed = spec.decode(invocation.arguments)
            except ValidationError as exc:
                return CommandResult(status="error", error=validation_error_message(name, exc))
            return handler(parsed, invocation=invocation, services=services)

        return Command(definition, execute, spec, prepare_input)

    return register


__all__ = [
    "Command",
    "command",
    "present",
    "CommandCatalog",
    "CommandDefinition",
    "CommandDescriptor",
    "CommandEntry",
    "PrefixEntry",
    "SlashEntry",
    "CommandInvocation",
    "CommandInputSnapshot",
    "CommandResult",
    "CommandPresentation",
    "ConfirmationRequest",
    "ConfirmationUIType",
    "normalize_default_shortcut",
]
