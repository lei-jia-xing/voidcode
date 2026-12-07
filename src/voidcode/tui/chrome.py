"""Neovim-style chrome presets: composer frame, overlay borders, glyphs, and statusline."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal

from rich.box import HEAVY, HORIZONTALS, MINIMAL, ROUNDED, SQUARE, Box

if TYPE_CHECKING:
    from voidcode.config import TuiBorderName, TuiConfig, TuiStyleName

__all__ = [
    "CHROME_PRESETS",
    "ChromeConfig",
    "PanelBoxName",
    "border_to_composer_style",
    "resolve_chrome",
]

type FooterMode = Literal["full", "compact", "off"]
type PanelBoxName = Literal["borderless", "rounded", "square", "heavy", "minimal", "horizontals"]

_RICH_BOXES: Final[Mapping[str, Box]] = MappingProxyType(
    {
        "rounded": ROUNDED,
        "square": SQUARE,
        "heavy": HEAVY,
        "minimal": MINIMAL,
        "horizontals": HORIZONTALS,
    }
)

_BORDER_TO_COMPOSER: Final[Mapping[str, str]] = MappingProxyType(
    {
        "lines": "claude",
        "box": "box",
        "borderless": "borderless",
        "rail": "rail",
        "rule": "rule",
        "band": "band",
        "pi": "pi",
        "field": "field",
    }
)


def border_to_composer_style(border: str) -> str:
    """Translate user-facing ``border`` into the composer frame profile."""
    return _BORDER_TO_COMPOSER.get(border, border)


@dataclass(frozen=True, slots=True)
class ChromeConfig:
    """Resolved TUI layout chrome derived from a preset plus explicit overrides."""

    style: TuiStyleName
    border: TuiBorderName
    composer_style: str
    gutter: Literal["prompt", "none"]
    padding: Literal["compact", "normal"]
    footer: FooterMode
    panel_box: PanelBoxName
    statusline_segments: tuple[str, ...]
    statusline_separator: str
    glyphs: Mapping[str, str]
    status_in_composer: bool = False

    @property
    def rich_box(self) -> Box | None:
        return None if self.panel_box == "borderless" else _RICH_BOXES[self.panel_box]


_DEFAULT_SEGMENTS: Final[tuple[str, ...]] = ("workspace", "session", "model", "effort", "context", "usage")

CHROME_PRESETS: Final[Mapping[str, ChromeConfig]] = MappingProxyType(
    {
        "classic": ChromeConfig(
            style="classic",
            border="rail",
            composer_style="rail",
            gutter="prompt",
            padding="compact",
            footer="full",
            panel_box="borderless",
            statusline_segments=_DEFAULT_SEGMENTS,
            statusline_separator=" · ",
            glyphs=MappingProxyType({"nav.cursor": "❯", "rail": "▎"}),
            status_in_composer=True,
        ),
        "boxed": ChromeConfig(
            style="boxed",
            border="box",
            composer_style="box",
            gutter="prompt",
            padding="compact",
            footer="full",
            panel_box="rounded",
            statusline_segments=("mode", "workspace", "session", "model", "effort", "context", "usage"),
            statusline_separator=" · ",
            glyphs=MappingProxyType({"nav.cursor": "❯"}),
        ),
        "minimal": ChromeConfig(
            style="minimal",
            border="borderless",
            composer_style="borderless",
            gutter="prompt",
            padding="compact",
            footer="compact",
            panel_box="minimal",
            statusline_segments=("model", "effort", "context"),
            statusline_separator=" · ",
            glyphs=MappingProxyType({"nav.cursor": "›", "bullet": "-", "progress.fill": "=", "progress.empty": "-"}),
            status_in_composer=True,
        ),
        "zen": ChromeConfig(
            style="zen",
            border="rule",
            composer_style="rule",
            gutter="prompt",
            padding="compact",
            footer="off",
            panel_box="horizontals",
            statusline_segments=("model", "effort"),
            statusline_separator="  ",
            glyphs=MappingProxyType({"nav.cursor": "›", "bullet": "·"}),
        ),
        "rail": ChromeConfig(
            style="rail",
            border="rail",
            composer_style="rail",
            gutter="prompt",
            padding="compact",
            footer="full",
            panel_box="rounded",
            statusline_segments=("mode", "workspace", "session", "model", "effort", "context", "usage"),
            statusline_separator=" │ ",
            glyphs=MappingProxyType({"nav.cursor": "❯"}),
            status_in_composer=True,
        ),
        "dense": ChromeConfig(
            style="dense",
            border="band",
            composer_style="band",
            gutter="prompt",
            padding="compact",
            footer="full",
            panel_box="square",
            statusline_segments=("mode", "workspace", "session", "model", "effort", "context", "usage", "theme"),
            statusline_separator=" │ ",
            glyphs=MappingProxyType({"nav.cursor": "▸"}),
            status_in_composer=True,
        ),
    }
)


def resolve_chrome(
    tui_config: TuiConfig | None = None,
    *,
    style_override: TuiStyleName | None = None,
    border_override: TuiBorderName | None = None,
    footer_override: FooterMode | None = None,
) -> ChromeConfig:
    """Build effective ``ChromeConfig`` with precedence: CLI > explicit config > preset."""
    style_name = style_override if style_override is not None else (tui_config.style if tui_config is not None else "classic")
    preset = CHROME_PRESETS.get(style_name)
    if preset is None:
        available = ", ".join(CHROME_PRESETS)
        raise ValueError(f"unknown TUI style {style_name!r} (available: {available})")

    border: TuiBorderName = preset.border
    if tui_config is not None and "border" in tui_config.model_fields_set:
        border = tui_config.border
    if border_override is not None:
        border = border_override

    footer: FooterMode = preset.footer
    if tui_config is not None and "footer" in tui_config.model_fields_set:
        footer = tui_config.footer
    if footer_override is not None:
        footer = footer_override

    segments = preset.statusline_segments
    separator = preset.statusline_separator
    if tui_config is not None:
        if tui_config.statusline.segments is not None:
            segments = tui_config.statusline.segments
        if tui_config.statusline.separator is not None:
            separator = tui_config.statusline.separator

    composer_style = border_to_composer_style(border)
    status_in_composer = border == "borderless" or preset.status_in_composer and border == preset.border
    return ChromeConfig(
        style=preset.style,
        border=border,
        composer_style=composer_style,
        gutter=preset.gutter,
        padding=preset.padding,
        footer=footer,
        panel_box=preset.panel_box,
        statusline_segments=segments,
        statusline_separator=separator,
        glyphs=preset.glyphs,
        status_in_composer=status_in_composer,
    )
