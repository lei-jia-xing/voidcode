"""Theme names, colors, and declarative styles for SDK views."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import Field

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
