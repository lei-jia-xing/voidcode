"""Declarative, bounded UI view descriptors contributed by plugins."""

import json
import math
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import TypeAdapter

from ._tool_outputs import normalized_table
from ._ui_nodes import ui_view_adapter
from .codec import decode_payload
from .commands import CommandCatalog, ConfirmationUIType
from .json_values import json_wire_object, own_json_object
from .services import ArtifactReference, PluginServices
from .tools import ToolEffect
from .ui import (
    ComponentStyle as ComponentStyle,
)
from .ui import (
    FieldRow as FieldRow,
)
from .ui import (
    HighlightGroup as HighlightGroup,
)
from .ui import (
    StyleColor as StyleColor,
)
from .ui import (
    StyleColorName as StyleColorName,
)
from .ui import (
    UiViewData as UiViewData,
)
from .ui import (
    ViewAction as ViewAction,
)
from .ui import (
    ViewActionKind as ViewActionKind,
)

ViewPlacement = Literal["auto", "live", "overlay", "statusline"]


@dataclass(frozen=True, slots=True)
class NoticeViewData:
    message: str
    level: Literal["info", "warning", "error"] = "info"
    style: ComponentStyle | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> NoticeViewData:
        return decode_payload(_VIEW_ADAPTERS["notice"], payload, "view data")


@dataclass(frozen=True, slots=True)
class MarkdownViewData:
    content: str
    style: ComponentStyle | None = None
    actions: tuple[ViewAction, ...] = ()

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> MarkdownViewData:
        return decode_payload(_VIEW_ADAPTERS["markdown"], payload, "view data")


@dataclass(frozen=True, slots=True)
class FieldsViewData:
    rows: tuple[FieldRow, ...]
    style: ComponentStyle | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> FieldsViewData:
        return decode_payload(_VIEW_ADAPTERS["fields"], payload, "view data")


@dataclass(frozen=True, slots=True)
class ChoiceOption:
    id: str
    label: str
    #: At most one option per question may be recommended; UIs preselect it.
    recommended: bool = False
    #: Optional short metadata shown dimmed beside ``label`` in picker lists.
    detail: str | None = None
    #: Optional bounded preview text shown when this option is highlighted.
    preview: str | None = None

    def __post_init__(self) -> None:
        if type(self.recommended) is not bool:
            raise ValueError("choice option recommended must be a boolean")
        if self.detail is not None and not isinstance(self.detail, str):
            raise ValueError("choice option detail must be a string or null")
        if self.preview is not None and not isinstance(self.preview, str):
            raise ValueError("choice option preview must be a string or null")


@dataclass(frozen=True, slots=True)
class ChoicesViewData:
    options: tuple[ChoiceOption, ...]
    action: str
    argument_name: str = "choice"
    style: ComponentStyle | None = None
    #: True routes a selection to command.input (read-only); False invokes the action.
    prepare_input: bool = False

    def __post_init__(self) -> None:
        if sum(option.recommended for option in self.options) > 1:
            raise ValueError("choices options allow at most one recommended option")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ChoicesViewData:
        return decode_payload(_VIEW_ADAPTERS["choices"], payload, "view data")


@dataclass(frozen=True, slots=True)
class ConfirmationViewData:
    request_id: str
    message: str
    actions: tuple[str, ...] = ("allow", "deny")
    style: ComponentStyle | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ConfirmationViewData:
        return decode_payload(_VIEW_ADAPTERS["confirmation"], payload, "view data")


FormFieldType = Literal["text", "multiline", "integer", "number", "boolean"]


@dataclass(frozen=True, slots=True)
class FormField:
    name: str
    label: str
    field_type: FormFieldType = "text"
    required: bool = True
    #: None permits free text; an explicit option list restricts text to those ids.
    options: tuple[ChoiceOption, ...] | None = None

    def __post_init__(self) -> None:
        if self.options is not None:
            object.__setattr__(self, "options", tuple(self.options))
            ids = [option.id for option in self.options]
            if self.field_type != "text" or any(not identifier for identifier in ids) or len(set(ids)) != len(ids):
                raise ValueError("form options require a text field with unique non-empty ids")
            if sum(option.recommended for option in self.options) > 1:
                raise ValueError("form options allow at most one recommended option")


@dataclass(frozen=True, slots=True)
class FormViewData:
    fields: tuple[FormField, ...]
    action: str
    initial_values: Mapping[str, object] = field(default_factory=dict)
    load_action: str | None = None
    style: ComponentStyle | None = None
    #: Fixed action arguments (e.g. a state revision), never editable form fields.
    arguments: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        names = [item.name for item in self.fields]
        if len(names) != len(set(names)) or any(name in self.arguments for name in names):
            raise ValueError("form fields must be unique and cannot shadow fixed arguments")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> FormViewData:
        return decode_payload(_VIEW_ADAPTERS["form"], payload, "view data")


@dataclass(frozen=True, slots=True)
class DiffViewData:
    before: str
    after: str
    path: str | None = None
    style: ComponentStyle | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> DiffViewData:
        return decode_payload(_VIEW_ADAPTERS["diff"], payload, "view data")


@dataclass(frozen=True, slots=True)
class StatusViewData:
    label: str
    value: str
    style: ComponentStyle | None = None

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> StatusViewData:
        return decode_payload(_VIEW_ADAPTERS["status"], payload, "view data")


@dataclass(frozen=True, slots=True)
class TableViewData:
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    total_rows: int | None = None
    reference: ArtifactReference | None = None
    style: ComponentStyle | None = None

    def __post_init__(self) -> None:
        columns, rows = normalized_table(self.columns, self.rows)
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "rows", rows)
        if self.total_rows is not None:
            if type(self.total_rows) is not int or self.total_rows < 0:
                raise ValueError("table total_rows must be a non-negative integer or null")
            if self.total_rows < len(self.rows):
                raise ValueError("table total_rows must cover inline rows")
        if self.reference is not None and not isinstance(self.reference, ArtifactReference):
            raise ValueError("table reference must be an artifact reference or null")
        if self.total_rows is not None and self.total_rows > len(self.rows) and self.reference is None:
            raise ValueError("truncated table requires a reference to complete data")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> TableViewData:
        return decode_payload(_VIEW_ADAPTERS["table"], payload, "view data")


@dataclass(frozen=True, slots=True)
class JsonViewData:
    preview: str
    reference: ArtifactReference | None = None
    media_type: str = "application/json"
    style: ComponentStyle | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.preview, str) or not self.preview:
            raise ValueError("json preview must be a non-empty string")
        if self.reference is not None and not isinstance(self.reference, ArtifactReference):
            raise ValueError("json reference must be an artifact reference or null")
        if not isinstance(self.media_type, str) or not self.media_type:
            raise ValueError("json media_type must be a non-empty string")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> JsonViewData:
        return decode_payload(_VIEW_ADAPTERS["json"], payload, "view data")


@dataclass(frozen=True, slots=True)
class MediaViewData:
    reference: ArtifactReference
    mime: str
    alt: str
    style: ComponentStyle | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.reference, ArtifactReference):
            raise ValueError("media view requires an artifact reference")
        if not isinstance(self.mime, str) or not self.mime:
            raise ValueError("media view mime must be a non-empty string")
        if not isinstance(self.alt, str) or not self.alt:
            raise ValueError("media view alt must be a non-empty string")

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> MediaViewData:
        return decode_payload(_VIEW_ADAPTERS["media"], payload, "view data")


_VIEW_ADAPTERS: dict[str, TypeAdapter[Any]] = {
    "notice": TypeAdapter(NoticeViewData),
    "markdown": TypeAdapter(MarkdownViewData),
    "fields": TypeAdapter(FieldsViewData),
    "choices": TypeAdapter(ChoicesViewData),
    "confirmation": TypeAdapter(ConfirmationViewData),
    "form": TypeAdapter(FormViewData),
    "diff": TypeAdapter(DiffViewData),
    "status": TypeAdapter(StatusViewData),
    "table": TypeAdapter(TableViewData),
    "json": TypeAdapter(JsonViewData),
    "media": TypeAdapter(MediaViewData),
}


def _view_adapter(view_type: ConfirmationUIType) -> TypeAdapter[Any] | None:
    if view_type == "ui":
        return ui_view_adapter()
    return _VIEW_ADAPTERS.get(view_type)


MAX_VIEW_DATA_BYTES = 64 * 1024


def _validate_and_parse_view_data(view_type: ConfirmationUIType, data: Mapping[str, object]) -> tuple[Mapping[str, object], ViewData]:
    """Validate and decode view data in one pass, failing visibly on mismatch."""
    adapter = _view_adapter(view_type)
    if adapter is None:
        raise ValueError(f"Unknown view_type: {view_type}")
    if not isinstance(data, Mapping):
        raise ValueError(f"View data for {view_type} must be an object")
    raw_json = json.dumps(json_wire_object(data), allow_nan=False)
    parsed: ViewData = adapter.validate_json(raw_json, strict=True, extra="forbid")
    canonical = asdict(parsed)
    if isinstance(parsed, ChoicesViewData):
        for option in canonical["options"]:
            if option.get("detail") is None:
                option.pop("detail", None)
            if option.get("preview") is None:
                option.pop("preview", None)
    elif isinstance(parsed, (MarkdownViewData, UiViewData)):
        for action in canonical["actions"]:
            if action.get("kind") == "command":
                action.pop("kind", None)
    # The limit applies to the canonical (stored) form: defaults materialized by
    # validation (e.g. a choice option's recommended flag) are part of the payload
    # every consumer receives, so a raw-only check could store oversize data.
    if len(json.dumps(canonical, allow_nan=False).encode("utf-8")) > MAX_VIEW_DATA_BYTES:
        raise ValueError(f"View data exceeds {MAX_VIEW_DATA_BYTES} bytes limit")
    return own_json_object(canonical), parsed


def validate_view_data(view_type: ConfirmationUIType, data: Mapping[str, object]) -> Mapping[str, object]:
    """Validate data shape matches view_type exactly, failing visibly on mismatch."""
    owned, _parsed = _validate_and_parse_view_data(view_type, data)
    return owned


type ViewData = (
    NoticeViewData
    | MarkdownViewData
    | FieldsViewData
    | ChoicesViewData
    | ConfirmationViewData
    | FormViewData
    | DiffViewData
    | StatusViewData
    | TableViewData
    | JsonViewData
    | MediaViewData
    | UiViewData
)


def parse_view_data(view_type: ConfirmationUIType, data: Mapping[str, object]) -> ViewData:
    """Decode owned view data through the same strict adapters as admission."""
    adapter = _view_adapter(view_type)
    if adapter is None:
        raise ValueError(f"Unknown view_type: {view_type}")
    if not isinstance(data, Mapping):
        raise ValueError("view data payload must be an object")
    return adapter.validate_json(json.dumps(json_wire_object(data), allow_nan=False), strict=True, extra="forbid")


@dataclass(frozen=True, slots=True)
class ViewCatalogEntry:
    """One admitted view's catalog identity (name + owning plugin), without rendering it."""

    name: str
    owner: str


@dataclass(frozen=True, slots=True)
class PluginViewDescriptor:
    """Bounded, declarative view presentation contributed by an admitted plugin."""

    owner: str
    name: str
    title: str
    view_type: ConfirmationUIType
    data: Mapping[str, object]
    live: bool = False
    live_action: ViewAction | None = None
    placement: ViewPlacement = "auto"
    _parsed: ViewData = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.owner or not isinstance(self.owner, str):
            raise ValueError("owner must be a non-empty string")
        if not self.name or not isinstance(self.name, str):
            raise ValueError("name must be a non-empty string")
        if not self.title or not isinstance(self.title, str):
            raise ValueError("title must be a non-empty string")
        if type(self.live) is not bool:
            raise ValueError("live must be a boolean")
        if self.live_action is not None and not isinstance(self.live_action, ViewAction):
            raise ValueError("live_action must be a ViewAction or null")
        if self.placement not in ("auto", "live", "overlay", "statusline"):
            raise ValueError(f"unknown view placement: {self.placement!r}")
        validated, parsed = _validate_and_parse_view_data(self.view_type, self.data)
        object.__setattr__(self, "data", validated)
        object.__setattr__(self, "_parsed", parsed)

    @property
    def parsed_data(self) -> ViewData:
        """Cached typed view data decoded once at construction (zero render-loop JSON parsing)."""
        return self._parsed

    @property
    def is_statusline(self) -> bool:
        """Whether this descriptor targets the client statusline."""
        return self.placement == "statusline"

    @property
    def is_live_strip(self) -> bool:
        """Whether this descriptor renders inline above the composer."""
        return (self.live or self.placement == "live") and self.placement not in ("statusline", "overlay")

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "owner": self.owner,
            "name": self.name,
            "title": self.title,
            "view_type": self.view_type,
            "data": json_wire_object(self.data),
        }
        if self.live:
            payload["live"] = True
        if self.live_action is not None:
            payload["live_action"] = {
                "label": self.live_action.label,
                "action": self.live_action.action,
                "arguments": json_wire_object(self.live_action.arguments),
                "prepare_input": self.live_action.prepare_input,
            }
        if self.placement != "auto":
            payload["placement"] = self.placement
        return payload

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> PluginViewDescriptor:
        if not isinstance(payload, Mapping):
            raise ValueError("view descriptor payload must be an object")
        return _DESCRIPTOR_ADAPTER.validate_json(json.dumps(json_wire_object(payload), allow_nan=False), strict=True, extra="forbid")


_DESCRIPTOR_ADAPTER: TypeAdapter[PluginViewDescriptor] = TypeAdapter(PluginViewDescriptor)


@dataclass(frozen=True, slots=True)
class ViewsSnapshot:
    """Rendered views together with the capability revision of the snapshot that rendered them.

    A view rendered under one generation is never relabelled with a later revision:
    the client refreshes both together after an activation commit.
    """

    revision_id: str
    views: tuple[PluginViewDescriptor, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.revision_id, str) or not self.revision_id:
            raise ValueError("views snapshot requires the capability revision that rendered it")
        object.__setattr__(self, "views", tuple(self.views))

    def as_payload(self) -> dict[str, object]:
        return {
            "revision_id": self.revision_id,
            "views": [view.as_payload() for view in self.views],
        }

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> ViewsSnapshot:
        if not isinstance(payload, Mapping):
            raise ValueError("views snapshot payload must be an object")
        return _SNAPSHOT_ADAPTER.validate_json(json.dumps(json_wire_object(payload), allow_nan=False), strict=True, extra="forbid")


_SNAPSHOT_ADAPTER: TypeAdapter[ViewsSnapshot] = TypeAdapter(ViewsSnapshot)


@runtime_checkable
class PluginView(Protocol):
    """Declarative view provided by a plugin for session/workspace presentation."""

    @property
    def name(self) -> str: ...

    def render(
        self,
        session_id: str,
        services: PluginServices,
    ) -> PluginViewDescriptor: ...


def choices_dispatch(view: ChoicesViewData, option_id: str) -> tuple[str, dict[str, object]]:
    """Dispatch one choices selection: (action, {argument_name: option_id})."""
    for option in view.options:
        if option.id == option_id:
            return view.action, {view.argument_name: option_id}
    raise ValueError(f"unknown choice option: {option_id!r}")


#: Strict numeric literals: no silent truncation, no scientific-integer coercion.
#: Shared by form submission and ask answers so both clients admit the same shapes.
INTEGER_LITERAL_PATTERN = re.compile(r"^[+-]?\d+$")
NUMBER_LITERAL_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _field_schema_allows_null(schema: Mapping[str, object]) -> bool:
    """Whether a JSON Schema (Draft 2020-12) admits ``null`` for this position."""
    field_type = schema.get("type")
    if field_type == "null":
        return True
    if isinstance(field_type, (list, tuple)) and "null" in field_type:
        return True
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, (list, tuple)):
            if any(isinstance(branch, Mapping) and _field_schema_allows_null(branch) for branch in branches):
                return True
    return False


def _allows_null(action_schema: Mapping[str, object] | None, name: str) -> bool:
    properties = (action_schema or {}).get("properties")
    if not isinstance(properties, Mapping):
        return False
    field_schema = properties.get(name)
    return isinstance(field_schema, Mapping) and _field_schema_allows_null(field_schema)


def validate_form_submission(
    view: FormViewData,
    values: Mapping[str, object],
    *,
    action_schema: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Validate one form draft into command arguments, failing visibly.

    Absent (never loaded, never typed) is not the same as present-but-blank
    (the user cleared it): only the latter may clear a nullable value. Extra
    keys beyond the declared fields (load_action metadata) are ignored.
    """
    arguments = json_wire_object(view.arguments)
    for form_field in view.fields:
        name = form_field.name
        label = form_field.label or name
        raw = values.get(name)

        if form_field.options is not None and raw not in (None, ""):
            if not isinstance(raw, str) or raw not in {option.id for option in form_field.options}:
                raise ValueError(f"Field '{label}' must be one of the available choices.")

        # Absent (never loaded, never typed) is not the same as present-but-blank
        # (the user cleared it): only the latter may clear a nullable value.
        present = name in values

        if form_field.field_type == "boolean":
            if raw is True or raw is False:
                arguments[name] = raw
                continue
            if present and raw is not None and not isinstance(raw, bool) and not (isinstance(raw, str) and not raw.strip()):
                raise ValueError(f"Field '{label}' must be a boolean.")
            if form_field.required and (not present or not _allows_null(action_schema, name)):
                raise ValueError(f"Field '{label}' is required.")
            if present and _allows_null(action_schema, name):
                arguments[name] = None
                continue
            continue  # absent or optional non-nullable: omit

        if form_field.field_type == "integer" and isinstance(raw, int) and not isinstance(raw, bool):
            arguments[name] = raw
            continue
        if form_field.field_type == "number" and isinstance(raw, (int, float)) and not isinstance(raw, bool):
            if not math.isfinite(float(raw)):
                raise ValueError(f"Field '{label}' must be a finite number.")
            arguments[name] = raw
            continue
        if present and raw is not None and not isinstance(raw, str):
            raise ValueError(f"Field '{label}' must be text.")
        text = "" if raw is None else str(raw)
        if not text.strip():
            if form_field.required and (not present or not _allows_null(action_schema, name)):
                raise ValueError(f"Field '{label}' is required.")
            if present and _allows_null(action_schema, name):
                # A deliberate blank clears the nullable value.
                arguments[name] = None
                continue
            # Absent or optional non-nullable: omit rather than fabricate.
            continue
        # Numeric candidates are trimmed for parsing only; text stays verbatim.
        candidate = text.strip()
        if form_field.field_type == "integer":
            if not INTEGER_LITERAL_PATTERN.match(candidate):
                raise ValueError(f"Field '{label}' must be an integer.")
            arguments[name] = int(candidate)
        elif form_field.field_type == "number":
            if not NUMBER_LITERAL_PATTERN.match(candidate):
                raise ValueError(f"Field '{label}' must be a number.")
            value = float(candidate)
            if not math.isfinite(value):
                raise ValueError(f"Field '{label}' must be a finite number.")
            arguments[name] = value
        else:
            # Text is preserved exactly as typed, including whitespace.
            arguments[name] = text
    return arguments


def is_read_only_load(view: FormViewData, catalog: CommandCatalog) -> bool:
    """Whether the form's load_action is a catalog command declaring exactly read."""
    if view.load_action is None:
        return False
    for command in catalog.commands:
        if command.name == view.load_action:
            return command.effects == (ToolEffect.READ,)
    return False
