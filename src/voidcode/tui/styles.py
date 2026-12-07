"""Theme-backed semantic rendering: Neovim-style highlight groups + Unicode glyphs.

Built-in ``native`` theme uses the terminal's own ANSI-16 colors and default
foreground without probing, while named themes (``void``, ``tokyonight``,
``catppuccin-mocha``, ``catppuccin-latte``, ``gruvbox``, ``nord``, ``mono``, or
user/workspace definitions) drive every UI component through ``Styles``.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

from pygments.token import Comment, Error, Generic, Keyword, Name, Number, Operator, Punctuation, String
from rich.color import Color, ColorSystem
from rich.style import Style
from rich.syntax import SyntaxTheme, TokenType
from rich.theme import Theme as RichTheme

from voidcode.sdk.icons import Icon
from voidcode.sdk.ui import ComponentStyle, HighlightGroup

from .themes import HIGHLIGHT_GROUPS, ResolvedHighlight, ResolvedTheme, subtle_diff_backgrounds

__all__ = [
    "SPINNER_FRAMES",
    "SYMBOLS",
    "TOOL_ICON",
    "Style",
    "Styles",
    "color_system_name",
    "markdown_theme",
    "render_icon",
    "resolve_component",
    "style_for",
    "symbol",
    "syntax_theme",
]

#: The literals rich's ``Console`` accepts for ``color_system``.
ColorSystemName = Literal["standard", "256", "truecolor", "windows"]

COLOR_SYSTEM_NAMES: Final[Mapping[ColorSystem, ColorSystemName]] = MappingProxyType(
    {
        ColorSystem.STANDARD: "standard",
        ColorSystem.EIGHT_BIT: "256",
        ColorSystem.TRUECOLOR: "truecolor",
        ColorSystem.WINDOWS: "windows",
    }
)


def color_system_name(system: ColorSystem | None) -> ColorSystemName | None:
    """Name rich's ``Console`` wants for ``system`` (``None`` = no colour)."""
    return None if system is None else COLOR_SYSTEM_NAMES.get(system, "truecolor")


#: Default glyphs (ported omp ``theme/symbols.ts``; attribution in ``LICENSE.oh-my-pi``).
SYMBOLS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "nav.cursor": "❯",
        "rail": "▎",
        "tool.glyph": "⬡",
        "thought.glyph": "◇",
        "boxRound.topLeft": "╭",
        "boxRound.topRight": "╮",
        "boxRound.bottomLeft": "╰",
        "boxRound.bottomRight": "╯",
        "boxRound.horizontal": "─",
        "boxRound.vertical": "│",
        "bullet": "•",
        "divider": "─",
        "progress.fill": "█",
        "progress.empty": "░",
    }
)
#: Braille spinner; the only animation advanced.
SPINNER_FRAMES: Final[tuple[str, ...]] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
#: Single generic tool glyph. Tools declare their own icon (SDK contract owns
#: the mark).
TOOL_ICON: Final[str] = "⬡"


def symbol(key: str) -> str:
    """Resolve a semantic glyph; unknown keys render as nothing."""
    return SYMBOLS.get(key, "")


def render_icon(icon: Icon | None) -> str:
    """One tool icon: the declared glyph, control-free.

    ``None`` icon: the generic placeholder. Empty strings render nothing.
    Never Rich/SGR markup: callers print the result as plain ``Text``.
    """
    if icon is None:
        return TOOL_ICON
    from .term import escape_terminal_controls

    return escape_terminal_controls(icon.glyph)


def _sgr(color: Color | None, *, background: bool, color_system: ColorSystem | None) -> str:
    """SGR prefix for ``color`` under ``color_system`` (``None`` = default)."""
    if color_system is None:
        return ""
    if color is None:
        return "\x1b[49m" if background else "\x1b[39m"
    codes = color.downgrade(color_system).get_ansi_codes(foreground=not background)
    return f"\x1b[{';'.join(codes)}m" if codes else ""


#: Built-in default resolved theme (never touches disk).


def _default_native_theme() -> ResolvedTheme:
    from .themes import _NATIVE_THEME

    resolved_groups: dict[str, ResolvedHighlight] = {}
    for group in HIGHLIGHT_GROUPS:
        rule = _NATIVE_THEME.highlights.get(group)
        if rule is None:
            resolved_groups[group] = ResolvedHighlight()
        else:
            resolved_groups[group] = ResolvedHighlight(
                fg=rule.fg,
                bg=rule.bg,
                bold=bool(rule.bold),
                italic=bool(rule.italic),
                underline=bool(rule.underline),
                dim=bool(rule.dim),
                strike=bool(rule.strike),
                reverse=bool(rule.reverse),
            )
    return ResolvedTheme(
        name="native",
        background="dark",
        palette=MappingProxyType({}),
        groups=MappingProxyType(resolved_groups),
    )


_DEFAULT_THEME: Final[ResolvedTheme] = _default_native_theme()


def resolve_component(style: ComponentStyle | None, *, level: str | None = None) -> tuple[str | None, str | None, HighlightGroup | None]:
    """(fg, bg, highlight-group) for one component per the frozen precedence.

    Explicit fg/bg win; then a declared highlight group; then a notice level;
    then the client's built-in default (``None`` here = caller group).
    """
    highlight: HighlightGroup | None = style.highlight if style is not None else None
    fg = style.foreground if style is not None else None
    bg = style.background if style is not None else None
    if highlight is None and level in ("info", "warning", "error"):
        highlight = level
    return fg, bg, highlight


def _build_style(
    rule: ResolvedHighlight,
    *,
    bold: bool | None = None,
    dim: bool | None = None,
    italic: bool | None = None,
    underline: bool | None = None,
    strike: bool | None = None,
    reverse: bool | None = None,
    color: str | None = None,
    background: str | None = None,
) -> Style:
    fg_name = color if color is not None else rule.fg
    bg_name = background if background is not None else rule.bg
    return Style(
        color=None if fg_name is None else Color.parse(fg_name),
        bgcolor=None if bg_name is None else Color.parse(bg_name),
        bold=rule.bold if bold is None else bold,
        dim=rule.dim if dim is None else dim,
        italic=rule.italic if italic is None else italic,
        underline=rule.underline if underline is None else underline,
        strike=rule.strike if strike is None else strike,
        reverse=rule.reverse if reverse is None else reverse,
    )


def style_for(
    slot: str,
    *,
    bold: bool | None = None,
    dim: bool | None = None,
    italic: bool | None = None,
    underline: bool | None = None,
    strike: bool | None = None,
    reverse: bool | None = None,
    color: str | None = None,
    background: str | None = None,
    theme: ResolvedTheme | None = None,
) -> Style:
    """Rich style for a highlight group, optionally overridden by explicit colors/attrs."""
    active = _DEFAULT_THEME if theme is None else theme
    return _build_style(
        active.get(slot),
        bold=bold,
        dim=dim,
        italic=italic,
        underline=underline,
        strike=strike,
        reverse=reverse,
        color=color,
        background=background,
    )


def _build_markdown_theme(theme: ResolvedTheme) -> RichTheme:
    """Rich style table for ``rich.markdown`` element names derived from ``theme``."""
    return RichTheme(
        {
            "markdown.paragraph": style_for("text", theme=theme),
            "markdown.text": style_for("text", theme=theme),
            "markdown.em": style_for("text", italic=True, theme=theme),
            "markdown.emph": style_for("text", italic=True, theme=theme),
            "markdown.strong": style_for("text", bold=True, theme=theme),
            "markdown.code": style_for("code", bold=True, theme=theme),
            "markdown.code_block": style_for("muted", theme=theme),
            "markdown.block_quote": style_for("muted", theme=theme),
            "markdown.list": style_for("accent", theme=theme),
            "markdown.item": style_for("text", theme=theme),
            "markdown.item.bullet": style_for("accent", bold=True, theme=theme),
            "markdown.item.number": style_for("accent", theme=theme),
            "markdown.hr": style_for("border", theme=theme),
            "markdown.h1": style_for("heading", bold=True, theme=theme),
            "markdown.h1.border": style_for("border", theme=theme),
            "markdown.h2": style_for("heading", bold=True, theme=theme),
            "markdown.h3": style_for("title", bold=True, theme=theme),
            "markdown.h4": style_for("heading", italic=True, theme=theme),
            "markdown.h5": style_for("muted", italic=True, theme=theme),
            "markdown.h6": style_for("muted", dim=True, theme=theme),
            "markdown.h7": style_for("muted", italic=True, dim=True, theme=theme),
            "markdown.link": style_for("link", theme=theme),
            "markdown.link_url": style_for("muted", underline=True, theme=theme),
            "markdown.s": style_for("text", strike=True, theme=theme),
            "markdown.table.border": style_for("border", theme=theme),
            "markdown.table.header": style_for("title", bold=True, theme=theme),
            "markdown.kbd": style_for("key_hint", bold=True, theme=theme),
        },
        inherit=True,
    )


_MARKDOWN_THEME = _build_markdown_theme(_DEFAULT_THEME)


def markdown_theme() -> RichTheme:
    """Shared default ``native`` markdown style table (stateless, safe to reuse)."""
    return _MARKDOWN_THEME


class _ThemeSyntaxTheme(SyntaxTheme):
    """``rich.syntax.SyntaxTheme`` backed by a resolved theme's syntax groups."""

    __slots__ = ("_background", "_styles")

    def __init__(self, theme: ResolvedTheme, *, background: str | None = None) -> None:
        self._background = background
        self._styles = {
            "default": style_for("text", theme=theme),
            "comment": style_for("syntax_comment", theme=theme),
            "keyword": style_for("syntax_keyword", theme=theme),
            "function": style_for("syntax_function", theme=theme),
            "type": style_for("syntax_type", theme=theme),
            "variable": style_for("text", theme=theme),
            "string": style_for("syntax_string", theme=theme),
            "number": style_for("syntax_number", theme=theme),
            "operator": style_for("syntax_operator", theme=theme),
            "punctuation": style_for("syntax_punctuation", theme=theme),
            "error": style_for("error", theme=theme),
        }

    def get_style_for_token(self, token_type: TokenType) -> Style:
        """Map a pygments token type onto the closest theme highlight group."""
        if token_type in Comment:
            return self._styles["comment"]
        if token_type in Keyword.Type:
            return self._styles["type"]
        if token_type in Keyword:
            return self._styles["keyword"]
        if token_type in Name.Function or token_type in Name.Class:
            return self._styles["function"]
        if token_type in Name:
            return self._styles["variable"]
        if token_type in String:
            return self._styles["string"]
        if token_type in Number:
            return self._styles["number"]
        if token_type in Operator:
            return self._styles["operator"]
        if token_type in Punctuation:
            return self._styles["punctuation"]
        if token_type in Generic or token_type in Error:
            return self._styles["error"]
        return self._styles["default"]

    def get_background_style(self) -> Style:
        """Keep transparent terminals clean unless tinted surface shading is enabled."""
        return Style() if self._background is None else Style(bgcolor=Color.parse(self._background))


_SYNTAX_THEME = _ThemeSyntaxTheme(_DEFAULT_THEME)


def syntax_theme() -> SyntaxTheme:
    """Shared default ``native`` syntax theme."""
    return _SYNTAX_THEME


class Styles:
    """Color-depth + active-theme handle for rendering highlight groups.

    ``None`` color system strips every SGR code (``NO_COLOR`` / non-tty path).
    """

    __slots__ = ("_diff_added_bg", "_diff_removed_bg", "_glyphs", "_rich_theme", "_surfaces", "_syntax_theme", "color_system", "theme")

    def __init__(
        self,
        color_system: ColorSystem | None = ColorSystem.TRUECOLOR,
        theme: ResolvedTheme | None = None,
        glyphs: Mapping[str, str] | None = None,
        *,
        surfaces: Literal["transparent", "outputs", "tinted"] = "transparent",
    ) -> None:
        self.color_system = color_system
        self.theme = _DEFAULT_THEME if theme is None else theme
        self._surfaces: Literal["transparent", "outputs", "tinted"] = surfaces
        self._glyphs: Mapping[str, str] = SYMBOLS if glyphs is None else MappingProxyType({**SYMBOLS, **glyphs})
        self._rich_theme = _MARKDOWN_THEME if self.theme is _DEFAULT_THEME else _build_markdown_theme(self.theme)
        code_surface = self.theme.palette.get("surface") if surfaces in ("outputs", "tinted") else None
        self._syntax_theme: SyntaxTheme = (
            _SYNTAX_THEME if (self.theme is _DEFAULT_THEME and code_surface is None) else _ThemeSyntaxTheme(self.theme, background=code_surface)
        )
        self._diff_added_bg, self._diff_removed_bg = subtle_diff_backgrounds(self.theme) if surfaces in ("outputs", "tinted") else (None, None)

    @property
    def surfaces(self) -> Literal["transparent", "outputs", "tinted"]:
        return self._surfaces

    @property
    def theme_name(self) -> str:
        return self.theme.name

    def surface_bg(self, kind: Literal["panel", "user", "code", "diff_added", "diff_removed"] = "panel") -> str | None:
        """Optional surface background hex/color for transparent vs output-only vs full-tinted modes."""
        if self._surfaces == "transparent":
            return None
        if kind == "diff_added":
            return self._diff_added_bg
        if kind == "diff_removed":
            return self._diff_removed_bg
        if self._surfaces == "outputs":
            return self.theme.palette.get("surface") if kind == "code" else None
        return self.theme.palette.get("surface")

    def with_theme(self, theme: ResolvedTheme) -> Styles:
        """Return a handle sharing color depth, surfaces mode, and glyphs with a new theme."""
        return Styles(self.color_system, theme=theme, glyphs=self._glyphs, surfaces=self._surfaces)

    def with_glyphs(self, glyphs: Mapping[str, str]) -> Styles:
        """Return a handle sharing color depth, surfaces mode, and theme with updated glyphs."""
        return Styles(self.color_system, theme=self.theme, glyphs=glyphs, surfaces=self._surfaces)

    def symbol(self, key: str) -> str:
        """Resolve a semantic glyph for the active style preset."""
        return self._glyphs.get(key, "")

    def fg(self, slot: str, text: str, *, color: str | None = None) -> str:
        """Wrap ``text`` in the highlight's foreground colour (fg-only reset)."""
        if self.color_system is None:
            return text
        rule = self.theme.get(slot)
        if color is None and rule.fg is None and any((rule.bold, rule.dim, rule.italic, rule.underline, rule.strike, rule.reverse)):
            return self.style(slot).render(text, color_system=self.color_system)
        name = color if color is not None else rule.fg
        parsed = None if name is None else Color.parse(name)
        return f"{_sgr(parsed, background=False, color_system=self.color_system)}{text}\x1b[39m"

    def style(
        self,
        slot: str,
        *,
        color: str | None = None,
        background: str | None = None,
        bold: bool | None = None,
        dim: bool | None = None,
        italic: bool | None = None,
        underline: bool | None = None,
        strike: bool | None = None,
        reverse: bool | None = None,
    ) -> Style:
        """Rich style for a highlight group, with optional explicit overrides."""
        return style_for(
            slot,
            color=color,
            background=background,
            bold=bold,
            dim=dim,
            italic=italic,
            underline=underline,
            strike=strike,
            reverse=reverse,
            theme=self.theme,
        )

    def rich_theme(self) -> RichTheme:
        """Markdown style table for the active theme."""
        return self._rich_theme

    def syntax_theme(self) -> SyntaxTheme:
        """Syntax theme for the active theme."""
        return self._syntax_theme

    def render(
        self,
        slot: str,
        text: str,
        *,
        bold: bool | None = None,
        dim: bool | None = None,
        italic: bool | None = None,
        underline: bool | None = None,
        strike: bool | None = None,
        reverse: bool | None = None,
        color: str | None = None,
        background: str | None = None,
    ) -> str:
        """Render ``text`` with full highlight attributes under ``color_system``."""
        return self.style(
            slot,
            color=color,
            background=background,
            bold=bold,
            dim=dim,
            italic=italic,
            underline=underline,
            strike=strike,
            reverse=reverse,
        ).render(text, color_system=self.color_system)
