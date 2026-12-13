"""Declarative UI contracts and builders for plugin views."""

from dataclasses import asdict
from typing import Literal

from ._ui_nodes import (
    MAX_UI_DEPTH,
    MAX_UI_NODES,
    BadgeNode,
    BulletsNode,
    CodeNode,
    ColNode,
    DiffNode,
    DividerNode,
    FieldRow,
    JustifyMode,
    KeyHintNode,
    KeyValueNode,
    MarkdownNode,
    PanelNode,
    ProgressNode,
    RowNode,
    SizeSpec,
    SpacerNode,
    SpinnerNode,
    TableNode,
    TextAlign,
    TextNode,
    TextSpan,
    UiNode,
    UiViewData,
    ViewAction,
    ViewActionKind,
    WhenNode,
    WrapMode,
)
from ._ui_theme import ColorRef, ComponentStyle, HighlightGroup, HighlightSpec, StyleColor, StyleColorName, ThemeBackground, ThemeSpec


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
    "ViewActionKind",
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
