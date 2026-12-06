"""Declarative, bounded UI node tree, theme contracts, and fluent SDK builders."""

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import Field, TypeAdapter

from .json_values import json_wire_object

#: Closed theme vocabulary. Clients map every group to concrete colors through the
#: active theme, so a component naming a group stays legible under any theme.
HighlightGroup = Literal[
    "text",
    "muted",
    "dim",
    "border",
    "border_active",
    "accent",
    "info",
    "success",
    "warning",
    "error",
    "title",
    "selection",
    "cursor",
    "spinner",
    "status",
    "user",
    "assistant",
    "tool",
    "tool_icon",
    "thinking",
    "link",
    "heading",
    "code",
    "badge",
    "key_hint",
    "progress_fill",
    "progress_track",
    "statusline",
    "statusline_mode",
    "statusline_accent",
    "statusline_muted",
    "diff_added",
    "diff_removed",
    "diff_context",
    "diff_hunk",
    "diff_lineno",
    "syntax_comment",
    "syntax_keyword",
    "syntax_function",
    "syntax_type",
    "syntax_string",
    "syntax_number",
    "syntax_operator",
    "syntax_punctuation",
]

StyleColorName = Literal[
    "black",
    "red",
    "green",
    "yellow",
    "blue",
    "magenta",
    "cyan",
    "white",
    "bright_black",
    "bright_red",
    "bright_green",
    "bright_yellow",
    "bright_blue",
    "bright_magenta",
    "bright_cyan",
    "bright_white",
]

#: Validated typed color: 16 ANSI names or #RRGGBB. The pattern rides the JSON
#: Schema so OpenAPI carries the same constraint as SDK ingress.
_STYLE_COLOR_NAMES = (
    "black|red|green|yellow|blue|magenta|cyan|white"
    "|bright_black|bright_red|bright_green|bright_yellow"
    "|bright_blue|bright_magenta|bright_cyan|bright_white"
)
StyleColor = Annotated[str, Field(pattern=rf"^(?:#(?:[0-9a-fA-F]{{6}})|{_STYLE_COLOR_NAMES})$")]
ColorRef = Annotated[str, Field(pattern=rf"^(?:\$[a-zA-Z][a-zA-Z0-9_-]*|#(?:[0-9a-fA-F]{{6}})|{_STYLE_COLOR_NAMES})$")]
_THEME_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_PALETTE_KEY_PATTERN = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")

ThemeBackground = Literal["dark", "light"]

MAX_UI_DEPTH = 12
MAX_UI_NODES = 256


@dataclass(frozen=True, slots=True)
class ComponentStyle:
    """View-local tint: a theme highlight group plus optional explicit colors.

    Prefer ``highlight``: it follows the user's theme. Explicit colors win over
    the group and stay fixed under every theme.
    """

    highlight: HighlightGroup | None = None
    foreground: StyleColor | None = None
    background: StyleColor | None = None


@dataclass(frozen=True, slots=True)
class HighlightSpec:
    """Neovim-style highlight rule: explicit styling or a link to another group."""

    fg: ColorRef | None = None
    bg: ColorRef | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    dim: bool | None = None
    strike: bool | None = None
    reverse: bool | None = None
    link: HighlightGroup | None = None

    def __post_init__(self) -> None:
        for attr in ("bold", "italic", "underline", "dim", "strike", "reverse"):
            val = getattr(self, attr)
            if val is not None and type(val) is not bool:
                raise ValueError(f"highlight {attr} must be a boolean or null")
        if self.link is not None and any(
            value is not None for value in (self.fg, self.bg, self.bold, self.italic, self.underline, self.dim, self.strike, self.reverse)
        ):
            raise ValueError("highlight 'link' cannot be combined with fg, bg, or style attributes")


@dataclass(frozen=True, slots=True)
class ThemeSpec:
    """Pure-data theme: polarity, named palette, and highlight group rules."""

    name: str
    background: ThemeBackground = "dark"
    base: str | None = None
    palette: Mapping[str, StyleColor] = field(default_factory=dict)
    highlights: Mapping[HighlightGroup, HighlightSpec] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _THEME_NAME_PATTERN.fullmatch(self.name) is None:
            raise ValueError("theme name must match [a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
        if self.background not in ("dark", "light"):
            raise ValueError("theme background must be 'dark' or 'light'")
        if self.base is not None and (not isinstance(self.base, str) or _THEME_NAME_PATTERN.fullmatch(self.base) is None):
            raise ValueError("theme base must be a valid theme name or None")
        if not isinstance(self.palette, Mapping):
            raise ValueError("theme palette must be a mapping")
        palette: dict[str, str] = {}
        for key, value in self.palette.items():
            if not isinstance(key, str) or _PALETTE_KEY_PATTERN.fullmatch(key) is None:
                raise ValueError(f"invalid palette color key: {key!r}")
            if not isinstance(value, str):
                raise ValueError(f"palette color for {key!r} must be a string")
            palette[key] = value
        if not isinstance(self.highlights, Mapping):
            raise ValueError("theme highlights must be a mapping")
        highlights = {group: rule for group, rule in self.highlights.items()}
        object.__setattr__(self, "palette", MappingProxyType(palette))
        object.__setattr__(self, "highlights", MappingProxyType(highlights))


@dataclass(frozen=True, slots=True)
class ViewAction:
    """An explicit command action from a live, revision-bound presentation."""

    label: str
    action: str
    arguments: Mapping[str, object] = field(default_factory=dict)
    prepare_input: bool = False

    def __post_init__(self) -> None:
        if not self.label.strip() or not self.action.strip():
            raise ValueError("view action label and command must be non-empty")
        object.__setattr__(self, "arguments", json_wire_object(self.arguments))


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
        if not isinstance(payload, Mapping):
            raise ValueError("ui view data payload must be an object")
        return _UI_VIEW_ADAPTER.validate_json(json.dumps(json_wire_object(payload), allow_nan=False), strict=True, extra="forbid")


_UI_VIEW_ADAPTER: TypeAdapter[UiViewData] = TypeAdapter(UiViewData)


# ---------------------------------------------------------------------------
# Fluent builders
# ---------------------------------------------------------------------------


def _as_node(item: UiNode | str) -> UiNode:
    return text(item) if isinstance(item, str) else item


def span(
    value: str,
    *,
    highlight: HighlightGroup | None = None,
    foreground: StyleColor | None = None,
    background: StyleColor | None = None,
    bold: bool | None = None,
    italic: bool | None = None,
    dim: bool | None = None,
    underline: bool | None = None,
    reverse: bool | None = None,
) -> TextSpan:
    return TextSpan(
        text=value,
        highlight=highlight,
        foreground=foreground,
        background=background,
        bold=bold,
        italic=italic,
        dim=dim,
        underline=underline,
        reverse=reverse,
    )


def text(
    *parts: str | TextSpan,
    wrap: WrapMode = "word",
    align: TextAlign = "left",
    highlight: HighlightGroup | None = None,
    width: SizeSpec = "fit",
) -> TextNode:
    spans = tuple(TextSpan(text=part) if isinstance(part, str) else part for part in parts)
    return TextNode(spans=spans, wrap=wrap, align=align, highlight=highlight, width=width)


def row(
    *children: UiNode | str,
    gap: int = 1,
    justify: JustifyMode = "start",
    width: SizeSpec = "fill",
) -> RowNode:
    return RowNode(children=tuple(_as_node(child) for child in children), gap=gap, justify=justify, width=width)


def col(*children: UiNode | str, gap: int = 0, width: SizeSpec = "fill") -> ColNode:
    return ColNode(children=tuple(_as_node(child) for child in children), gap=gap, width=width)


def panel(
    child: UiNode | str,
    *,
    title: str | None = None,
    subtitle: str | None = None,
    highlight: HighlightGroup = "border",
    title_highlight: HighlightGroup = "title",
    padding: int = 0,
    width: SizeSpec = "fill",
) -> PanelNode:
    return PanelNode(
        child=_as_node(child),
        title=title,
        subtitle=subtitle,
        highlight=highlight,
        title_highlight=title_highlight,
        padding=padding,
        width=width,
    )


def divider(label: str | None = None, *, highlight: HighlightGroup = "border") -> DividerNode:
    return DividerNode(label=label, highlight=highlight)


def spacer(rows: int = 1) -> SpacerNode:
    return SpacerNode(rows=rows)


def badge(label: str, *, highlight: HighlightGroup = "badge") -> BadgeNode:
    return BadgeNode(label=label, highlight=highlight)


def key_hint(chord: str, label: str, *, action: str | None = None) -> KeyHintNode:
    return KeyHintNode(chord=chord, label=label, action=action)


def progress(
    value: float,
    total: float = 100.0,
    *,
    label: str | None = None,
    bar_width: int = 16,
    highlight: HighlightGroup = "progress_fill",
    show_percent: bool = True,
) -> ProgressNode:
    return ProgressNode(value=value, total=total, label=label, bar_width=bar_width, highlight=highlight, show_percent=show_percent)


def spinner(label: str, *, highlight: HighlightGroup = "spinner") -> SpinnerNode:
    return SpinnerNode(label=label, highlight=highlight)


def kv(
    *rows: FieldRow | tuple[str, str],
    key_highlight: HighlightGroup = "link",
    value_highlight: HighlightGroup = "text",
) -> KeyValueNode:
    items = tuple(item if isinstance(item, FieldRow) else FieldRow(label=item[0], value=item[1]) for item in rows)
    return KeyValueNode(rows=items, key_highlight=key_highlight, value_highlight=value_highlight)


def bullets(*items: str, marker: str = "•", highlight: HighlightGroup = "accent") -> BulletsNode:
    return BulletsNode(items=items, marker=marker, highlight=highlight)


def table(
    columns: tuple[str, ...] | list[str],
    rows: tuple[tuple[str, ...] | list[str], ...] | list[tuple[str, ...]] | list[list[str]],
    *,
    header_highlight: HighlightGroup = "link",
    cell_highlight: HighlightGroup = "text",
) -> TableNode:
    return TableNode(
        columns=tuple(columns),
        rows=tuple(tuple(r) for r in rows),
        header_highlight=header_highlight,
        cell_highlight=cell_highlight,
    )


def markdown(content: str) -> MarkdownNode:
    return MarkdownNode(content=content)


def code(source: str, *, language: str = "text", line_numbers: bool = False) -> CodeNode:
    return CodeNode(source=source, language=language, line_numbers=line_numbers)


def diff(before: str, after: str, *, path: str | None = None) -> DiffNode:
    return DiffNode(before=before, after=after, path=path)


def when(min_width: int, then: UiNode | str, otherwise: UiNode | str | None = None) -> WhenNode:
    return WhenNode(
        min_width=min_width,
        then=_as_node(then),
        otherwise=None if otherwise is None else _as_node(otherwise),
    )


def ui_view(
    *,
    owner: str,
    name: str,
    title: str,
    root: UiNode,
    style: ComponentStyle | None = None,
    actions: tuple[ViewAction, ...] = (),
    live: bool = False,
    live_action: ViewAction | None = None,
    placement: Literal["auto", "live", "overlay", "statusline"] = "auto",
):
    """Build a validated ``PluginViewDescriptor`` backed by a declarative UI tree."""
    from dataclasses import asdict

    from .views import PluginViewDescriptor

    data = asdict(UiViewData(root=root, style=style, actions=actions))
    return PluginViewDescriptor(
        owner=owner,
        name=name,
        title=title,
        view_type="ui",
        data=data,
        live=live,
        live_action=live_action,
        placement=placement,
    )


def ui_presentation(
    *,
    title: str,
    root: UiNode,
    style: ComponentStyle | None = None,
    actions: tuple[ViewAction, ...] = (),
    refresh_after_ms: int | None = None,
):
    """Build a validated ``CommandPresentation`` backed by a declarative UI tree."""
    from dataclasses import asdict

    from .commands import CommandPresentation

    data = asdict(UiViewData(root=root, style=style, actions=actions))
    return CommandPresentation(
        title=title,
        view_type="ui",
        data=data,
        refresh_after_ms=refresh_after_ms,
    )


__all__ = [
    "MAX_UI_DEPTH",
    "MAX_UI_NODES",
    "BadgeNode",
    "BulletsNode",
    "CodeNode",
    "ColNode",
    "ColorRef",
    "ComponentStyle",
    "DiffNode",
    "DividerNode",
    "FieldRow",
    "HighlightGroup",
    "HighlightSpec",
    "JustifyMode",
    "KeyHintNode",
    "KeyValueNode",
    "MarkdownNode",
    "PanelNode",
    "ProgressNode",
    "RowNode",
    "SizeSpec",
    "SpacerNode",
    "SpinnerNode",
    "StyleColor",
    "StyleColorName",
    "TableNode",
    "TextAlign",
    "TextNode",
    "TextSpan",
    "ThemeBackground",
    "ThemeSpec",
    "UiNode",
    "UiViewData",
    "ViewAction",
    "WhenNode",
    "WrapMode",
    "badge",
    "bullets",
    "code",
    "col",
    "diff",
    "divider",
    "key_hint",
    "kv",
    "markdown",
    "panel",
    "progress",
    "row",
    "spacer",
    "span",
    "spinner",
    "table",
    "text",
    "ui_presentation",
    "ui_view",
    "when",
]
