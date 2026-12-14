"""Declarative UI nodes and the bounded view-data decoder."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from ._ui_theme import ComponentStyle, HighlightGroup, StyleColor
from .json_values import decode_payload, json_wire_object

MAX_UI_DEPTH = 12
MAX_UI_NODES = 256


type ViewActionKind = Literal["command", "new_session", "seed_draft", "switch_session"]
_VALID_VIEW_ACTION_KINDS = frozenset({"command", "new_session", "seed_draft", "switch_session"})


@dataclass(frozen=True, slots=True)
class ViewAction:
    """An explicit command or client composition action from a live presentation."""

    label: str
    action: str = ""
    arguments: Mapping[str, object] = field(default_factory=dict)
    prepare_input: bool = False
    kind: ViewActionKind = "command"

    def __post_init__(self) -> None:
        if self.kind not in _VALID_VIEW_ACTION_KINDS:
            raise ValueError(f"unsupported view action kind: {self.kind!r}")
        if not self.label.strip():
            raise ValueError("view action label must be non-empty")
        if self.kind == "command":
            if not self.action.strip():
                raise ValueError("view action label and command must be non-empty")
        else:
            if self.prepare_input:
                raise ValueError("client view actions cannot set prepare_input=True")
            if not self.action.strip():
                object.__setattr__(self, "action", self.kind)
        object.__setattr__(self, "arguments", json_wire_object(self.arguments))

    def as_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "label": self.label,
            "action": self.action,
            "arguments": json_wire_object(self.arguments),
            "prepare_input": self.prepare_input,
        }
        if self.kind != "command":
            payload["kind"] = self.kind
        return payload


@dataclass(frozen=True, slots=True)
class FieldRow:
    label: str
    value: str


SizeSpec = Annotated[int, Field(ge=1, le=500)] | Literal["fit", "fill"]
TextAlign = Literal["left", "center", "right"]
WrapMode = Literal["word", "clip", "ellipsis"]
JustifyMode = Literal["start", "between", "end"]


@dataclass(frozen=True, slots=True)
class TextSpan:
    """One styled text run inside a ``TextNode``."""

    text: str
    highlight: HighlightGroup | None = None
    foreground: StyleColor | None = None
    background: StyleColor | None = None
    bold: bool | None = None
    italic: bool | None = None
    dim: bool | None = None
    underline: bool | None = None
    reverse: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise ValueError("text span text must be a string")
        for attr in ("bold", "italic", "dim", "underline", "reverse"):
            val = getattr(self, attr)
            if val is not None and type(val) is not bool:
                raise ValueError(f"text span {attr} must be a boolean or null")


@dataclass(frozen=True, slots=True)
class TextNode:
    """Wrapped or clipped rich text built from typed ``TextSpan`` fragments."""

    kind: Literal["text"] = "text"
    spans: tuple[TextSpan, ...] = ()
    wrap: WrapMode = "word"
    align: TextAlign = "left"
    highlight: HighlightGroup | None = None
    width: SizeSpec = "fit"

    def __post_init__(self) -> None:
        object.__setattr__(self, "spans", tuple(self.spans))


@dataclass(frozen=True, slots=True)
class RowNode:
    """Horizontal flex-like container laying out children across available width."""

    kind: Literal["row"] = "row"
    children: tuple[UiNode, ...] = ()
    gap: int = 1
    justify: JustifyMode = "start"
    width: SizeSpec = "fill"

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))
        if type(self.gap) is not int or not 0 <= self.gap <= 8:
            raise ValueError("row gap must be an integer in 0..8")


@dataclass(frozen=True, slots=True)
class ColNode:
    """Vertical stack of declarative UI nodes."""

    kind: Literal["col"] = "col"
    children: tuple[UiNode, ...] = ()
    gap: int = 0
    width: SizeSpec = "fill"

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))
        if type(self.gap) is not int or not 0 <= self.gap <= 8:
            raise ValueError("column gap must be an integer in 0..8")


@dataclass(frozen=True, slots=True)
class PanelNode:
    """Bordered card container following the client's active chrome and theme."""

    kind: Literal["panel"] = "panel"
    child: UiNode = field(default_factory=lambda: TextNode())
    title: str | None = None
    subtitle: str | None = None
    highlight: HighlightGroup = "border"
    title_highlight: HighlightGroup = "title"
    padding: int = 0
    width: SizeSpec = "fill"

    def __post_init__(self) -> None:
        if type(self.padding) is not int or not 0 <= self.padding <= 4:
            raise ValueError("panel padding must be an integer in 0..4")


@dataclass(frozen=True, slots=True)
class DividerNode:
    """Full-width horizontal rule with an optional centered or leading label."""

    kind: Literal["divider"] = "divider"
    label: str | None = None
    highlight: HighlightGroup = "border"


@dataclass(frozen=True, slots=True)
class SpacerNode:
    """Bounded blank vertical spacing."""

    kind: Literal["spacer"] = "spacer"
    rows: int = 1

    def __post_init__(self) -> None:
        if type(self.rows) is not int or not 1 <= self.rows <= 10:
            raise ValueError("spacer rows must be an integer in 1..10")


@dataclass(frozen=True, slots=True)
class BadgeNode:
    """Compact semantic tag (e.g. ``[running]``)."""

    kind: Literal["badge"] = "badge"
    label: str = ""
    highlight: HighlightGroup = "badge"

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("badge label must be non-empty")


@dataclass(frozen=True, slots=True)
class KeyHintNode:
    """Keybinding hint; if ``action`` is bound by user keys, renders the live chord."""

    kind: Literal["key_hint"] = "key_hint"
    chord: str = ""
    label: str = ""
    action: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.chord, str) or not self.chord.strip():
            raise ValueError("key_hint chord must be non-empty")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError("key_hint label must be non-empty")


@dataclass(frozen=True, slots=True)
class ProgressNode:
    """Bounded progress meter driven by numeric value/total."""

    kind: Literal["progress"] = "progress"
    value: float = 0.0
    total: float = 100.0
    label: str | None = None
    bar_width: int = 16
    highlight: HighlightGroup = "progress_fill"
    show_percent: bool = True

    def __post_init__(self) -> None:
        if type(self.value) is bool or not isinstance(self.value, (int, float)) or not math.isfinite(float(self.value)):
            raise ValueError("progress value must be a finite number")
        if type(self.total) is bool or not isinstance(self.total, (int, float)) or not math.isfinite(float(self.total)) or self.total <= 0:
            raise ValueError("progress total must be a positive finite number")
        if type(self.bar_width) is not int or not 1 <= self.bar_width <= 80:
            raise ValueError("progress bar_width must be an integer in 1..80")
        if type(self.show_percent) is not bool:
            raise ValueError("progress show_percent must be a boolean")


@dataclass(frozen=True, slots=True)
class SpinnerNode:
    """Client-animated spinner line; clients advance frames without server pushes."""

    kind: Literal["spinner"] = "spinner"
    label: str = ""
    highlight: HighlightGroup = "spinner"

    def __post_init__(self) -> None:
        if not isinstance(self.label, str):
            raise ValueError("spinner label must be a string")


@dataclass(frozen=True, slots=True)
class KeyValueNode:
    """Two-column aligned key/value rows."""

    kind: Literal["kv"] = "kv"
    rows: tuple[FieldRow, ...] = ()
    key_highlight: HighlightGroup = "link"
    value_highlight: HighlightGroup = "text"

    def __post_init__(self) -> None:
        object.__setattr__(self, "rows", tuple(self.rows))


@dataclass(frozen=True, slots=True)
class BulletsNode:
    """Bulleted list using theme-aware marker styling."""

    kind: Literal["bullets"] = "bullets"
    items: tuple[str, ...] = ()
    marker: str = "•"
    highlight: HighlightGroup = "accent"

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))
        if not isinstance(self.marker, str) or not self.marker or len(self.marker) > 4:
            raise ValueError("bullets marker must be 1..4 characters")


@dataclass(frozen=True, slots=True)
class TableNode:
    """Inline bounded table block inside a declarative UI tree."""

    kind: Literal["table"] = "table"
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()
    header_highlight: HighlightGroup = "link"
    cell_highlight: HighlightGroup = "text"

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "rows", tuple(tuple(row) for row in self.rows))
        if not self.columns:
            raise ValueError("table node requires at least one column")
        for col_name in self.columns:
            if not isinstance(col_name, str):
                raise ValueError("table column must be a string")
        for row in self.rows:
            if len(row) != len(self.columns) or any(not isinstance(cell, str) for cell in row):
                raise ValueError("table rows must match columns and contain strings")


@dataclass(frozen=True, slots=True)
class MarkdownNode:
    """Markdown block rendered with the client's active theme."""

    kind: Literal["markdown"] = "markdown"
    content: str = ""


@dataclass(frozen=True, slots=True)
class CodeNode:
    """Syntax-highlighted code block using the active theme's syntax groups."""

    kind: Literal["code"] = "code"
    source: str = ""
    language: str = "text"
    line_numbers: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.language, str) or not self.language:
            raise ValueError("code language must be non-empty")
        if type(self.line_numbers) is not bool:
            raise ValueError("code line_numbers must be a boolean")


@dataclass(frozen=True, slots=True)
class DiffNode:
    """Unified diff preview using the active theme's diff groups."""

    kind: Literal["diff"] = "diff"
    before: str = ""
    after: str = ""
    path: str | None = None


@dataclass(frozen=True, slots=True)
class WhenNode:
    """Responsive conditional branch evaluated by the client's viewport width."""

    kind: Literal["when"] = "when"
    min_width: int = 60
    then: UiNode = field(default_factory=lambda: TextNode())
    otherwise: UiNode | None = None

    def __post_init__(self) -> None:
        if type(self.min_width) is not int or self.min_width < 1:
            raise ValueError("when min_width must be an integer >= 1")


type UiNode = Annotated[
    TextNode
    | RowNode
    | ColNode
    | PanelNode
    | DividerNode
    | SpacerNode
    | BadgeNode
    | KeyHintNode
    | ProgressNode
    | SpinnerNode
    | KeyValueNode
    | BulletsNode
    | TableNode
    | MarkdownNode
    | CodeNode
    | DiffNode
    | WhenNode,
    Field(discriminator="kind"),
]


def _count_tree(node: UiNode, depth: int = 1) -> int:
    if depth > MAX_UI_DEPTH:
        raise ValueError(f"UI node tree exceeds maximum depth of {MAX_UI_DEPTH}")
    count = 1
    if isinstance(node, (RowNode, ColNode)):
        for child in node.children:
            count += _count_tree(child, depth + 1)
    elif isinstance(node, PanelNode):
        count += _count_tree(node.child, depth + 1)
    elif isinstance(node, WhenNode):
        count += _count_tree(node.then, depth + 1)
        if node.otherwise is not None:
            count += _count_tree(node.otherwise, depth + 1)
    if count > MAX_UI_NODES:
        raise ValueError(f"UI node tree exceeds maximum node count of {MAX_UI_NODES}")
    return count


@dataclass(frozen=True, slots=True)
class UiViewData:
    """Composable, bounded declarative UI tree view data."""

    root: UiNode
    style: ComponentStyle | None = None
    actions: tuple[ViewAction, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "actions", tuple(self.actions))
        _count_tree(self.root)

    @staticmethod
    def from_payload(payload: Mapping[str, object]) -> UiViewData:
        return decode_payload(ui_view_adapter(), payload, "ui view data")


@lru_cache(maxsize=1)
def ui_view_adapter() -> TypeAdapter[UiViewData]:
    return TypeAdapter(UiViewData)
