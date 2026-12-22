"""Neovim-style theme catalog, palette resolution, and highlight link engine."""

from __future__ import annotations

import os
import sys
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from voidcode.config import THEME_NAME_PATTERN
from voidcode.sdk.ui import (
    ColorRef,
    HighlightGroup,
    HighlightSpec,
    StyleColor,
    ThemeBackground,
    ThemeSpec,
)

if TYPE_CHECKING:
    from voidcode.config import CustomThemeConfig, HighlightRuleConfig, TuiConfig, TuiSurfacesMode

__all__ = [
    "BUILTIN_THEME_NAMES",
    "HIGHLIGHT_GROUPS",
    "ResolvedHighlight",
    "ResolvedTheme",
    "contrast_ratio",
    "default_themes_dir",
    "discover_themes",
    "resolve_theme",
    "theme_entries",
]

HIGHLIGHT_GROUPS: Final[tuple[str, ...]] = tuple(get_args(HighlightGroup))


@dataclass(frozen=True, slots=True)
class ResolvedHighlight:
    """Fully resolved highlight attributes (links and palette refs expanded)."""

    fg: str | None = None
    bg: str | None = None
    bold: bool = False
    italic: bool = False
    underline: bool = False
    dim: bool = False
    strike: bool = False
    reverse: bool = False


@dataclass(frozen=True, slots=True)
class ResolvedTheme:
    """Compiled theme ready for ``Styles`` and ``HighlightTable``."""

    name: str
    background: ThemeBackground
    palette: Mapping[str, str]
    groups: Mapping[str, ResolvedHighlight]

    def get(self, group: str) -> ResolvedHighlight:
        return self.groups.get(group, self.groups["text"])


class _ThemeFileRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    fg: ColorRef | None = None
    bg: ColorRef | None = None
    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    dim: bool | None = None
    strike: bool | None = None
    reverse: bool | None = None
    link: HighlightGroup | None = None

    @model_validator(mode="after")
    def _validate_link_exclusivity(self) -> _ThemeFileRule:
        if self.link is not None and any(
            getattr(self, attr) is not None for attr in ("fg", "bg", "bold", "italic", "underline", "dim", "strike", "reverse")
        ):
            raise ValueError("highlight 'link' cannot be combined with fg, bg, or style attributes")
        return self


class _ThemeFileSchema(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    name: str | None = Field(default=None, min_length=1, max_length=64, pattern=THEME_NAME_PATTERN)
    background: ThemeBackground = "dark"
    base: str | None = Field(default=None, min_length=1, max_length=64, pattern=THEME_NAME_PATTERN)
    palette: Mapping[str, StyleColor] = Field(default_factory=dict)
    highlights: Mapping[HighlightGroup, _ThemeFileRule] = Field(default_factory=dict)


def _h(
    fg: str | None = None,
    *,
    bg: str | None = None,
    bold: bool | None = None,
    italic: bool | None = None,
    underline: bool | None = None,
    dim: bool | None = None,
    strike: bool | None = None,
    reverse: bool | None = None,
    link: HighlightGroup | None = None,
) -> HighlightSpec:
    return HighlightSpec(fg=fg, bg=bg, bold=bold, italic=italic, underline=underline, dim=dim, strike=strike, reverse=reverse, link=link)


def _palette_theme(
    name: str,
    *,
    background: ThemeBackground,
    palette: Mapping[str, str],
    overrides: Mapping[HighlightGroup, HighlightSpec] | None = None,
) -> ThemeSpec:
    """Build a complete cohesive theme from a semantic palette."""
    rules: dict[HighlightGroup, HighlightSpec] = {
        "text": _h("$fg"),
        "muted": _h("$muted"),
        "dim": _h("$dim"),
        "border": _h("$border"),
        "border_active": _h("$accent"),
        "accent": _h("$accent"),
        "info": _h("$info"),
        "success": _h("$success"),
        "warning": _h("$warning"),
        "error": _h("$error"),
        "title": _h("$title", bold=True),
        "selection": _h("$fg", bg="$selection", bold=True),
        "cursor": _h("$accent"),
        "spinner": _h("$accent"),
        "status": _h("$fg"),
        "user": _h("$fg", bold=True),
        "assistant": _h("$fg"),
        "tool": _h("$function", bold=True),
        "tool_icon": _h("$accent"),
        "thinking": _h("$muted", italic=True),
        "link": _h("$link"),
        "heading": _h("$title", bold=True),
        "code": _h("$string"),
        "badge": _h("$accent", bold=True),
        "key_hint": _h("$info"),
        "progress_fill": _h("$accent"),
        "progress_track": _h("$border"),
        "statusline": _h("$fg", bg="$surface"),
        "statusline_mode": _h("$surface", bg="$accent", bold=True),
        "statusline_accent": _h("$accent", bg="$surface", bold=True),
        "statusline_muted": _h("$muted", bg="$surface"),
        "diff_added": _h("$success"),
        "diff_removed": _h("$error"),
        "diff_context": _h("$muted"),
        "diff_hunk": _h("$info"),
        "diff_lineno": _h("$dim"),
        "syntax_comment": _h("$muted", italic=True),
        "syntax_keyword": _h("$keyword"),
        "syntax_function": _h("$function"),
        "syntax_type": _h("$type"),
        "syntax_string": _h("$string"),
        "syntax_number": _h("$number"),
        "syntax_operator": _h("$operator"),
        "syntax_punctuation": _h("$muted"),
    }
    if overrides is not None:
        for group, rule in overrides.items():
            rules[group] = rule
    return ThemeSpec(name=name, background=background, base="native", palette=palette, highlights=rules)


_NATIVE_THEME = ThemeSpec(
    name="native",
    background="dark",
    palette={},
    highlights={
        "text": _h(None),
        "muted": _h("bright_black"),
        "dim": _h("bright_black"),
        "border": _h(None),
        "border_active": _h("bright_blue"),
        "accent": _h("bright_blue"),
        "info": _h("bright_blue"),
        "success": _h("green"),
        "warning": _h("yellow"),
        "error": _h("bright_red"),
        "title": _h("bright_blue", bold=True),
        "selection": _h("bright_blue", bold=True, reverse=True),
        "cursor": _h("bright_blue"),
        "spinner": _h("bright_blue"),
        "status": _h(None),
        "user": _h(None, bold=True),
        "assistant": _h(None),
        "tool": _h(None, bold=True),
        "tool_icon": _h("bright_black"),
        "thinking": _h("bright_black", italic=True),
        "link": _h("bright_blue"),
        "heading": _h("bright_blue", bold=True),
        "code": _h("bright_green"),
        "badge": _h("bright_blue", bold=True),
        "key_hint": _h("bright_blue"),
        "progress_fill": _h("bright_blue"),
        "progress_track": _h("bright_black"),
        "statusline": _h(None),
        "statusline_mode": _h("bright_blue", bold=True, reverse=True),
        "statusline_accent": _h("bright_blue"),
        "statusline_muted": _h("bright_black"),
        "diff_added": _h("green"),
        "diff_removed": _h("bright_red"),
        "diff_context": _h("bright_black"),
        "diff_hunk": _h("bright_blue"),
        "diff_lineno": _h("bright_black"),
        "syntax_comment": _h("bright_black", italic=True),
        "syntax_keyword": _h("bright_blue"),
        "syntax_function": _h("green"),
        "syntax_type": _h("cyan"),
        "syntax_string": _h("yellow"),
        "syntax_number": _h("yellow"),
        "syntax_operator": _h("bright_blue"),
        "syntax_punctuation": _h("bright_black"),
    },
)

_VOID_THEME = _palette_theme(
    "void",
    background="dark",
    palette={
        "fg": "#e2e8f0",
        "muted": "#94a3b8",
        "dim": "#64748b",
        "border": "#475569",
        "surface": "#1e1b2e",
        "selection": "#312e81",
        "accent": "#9d7cfe",
        "title": "#a78bfa",
        "info": "#7dcfff",
        "link": "#38bdf8",
        "success": "#34d399",
        "warning": "#fbbf24",
        "error": "#fb7185",
        "keyword": "#c084fc",
        "function": "#7dcfff",
        "type": "#2dd4bf",
        "string": "#6ee7b7",
        "number": "#f472b6",
        "operator": "#38bdf8",
    },
)

_TOKYONIGHT_THEME = _palette_theme(
    "tokyonight",
    background="dark",
    palette={
        "fg": "#c0caf5",
        "muted": "#737aa2",
        "dim": "#66709e",
        "border": "#3b4261",
        "surface": "#1f2335",
        "selection": "#283457",
        "accent": "#7aa2f7",
        "title": "#bb9af7",
        "info": "#7dcfff",
        "link": "#7aa2f7",
        "success": "#9ece6a",
        "warning": "#e0af68",
        "error": "#f7768e",
        "keyword": "#bb9af7",
        "function": "#7aa2f7",
        "type": "#2ac3de",
        "string": "#9ece6a",
        "number": "#ff9e64",
        "operator": "#89ddff",
    },
)

_CATPPUCCIN_MOCHA_THEME = _palette_theme(
    "catppuccin-mocha",
    background="dark",
    palette={
        "fg": "#cdd6f4",
        "muted": "#a6adc8",
        "dim": "#6c7086",
        "border": "#45475a",
        "surface": "#1e1e2e",
        "selection": "#313244",
        "accent": "#cba6f7",
        "title": "#b4befe",
        "info": "#89dceb",
        "link": "#89b4fa",
        "success": "#a6e3a1",
        "warning": "#f9e2af",
        "error": "#f38ba8",
        "keyword": "#cba6f7",
        "function": "#89b4fa",
        "type": "#94e2d5",
        "string": "#a6e3a1",
        "number": "#fab387",
        "operator": "#89dceb",
    },
)

_CATPPUCCIN_LATTE_THEME = _palette_theme(
    "catppuccin-latte",
    background="light",
    palette={
        "fg": "#4c4f69",
        "muted": "#6c6f85",
        "dim": "#727588",
        "border": "#acb0be",
        "surface": "#e6e9ef",
        "selection": "#ccd0da",
        "accent": "#8839ef",
        "title": "#7287fd",
        "info": "#04a5e5",
        "link": "#1e66f5",
        "success": "#2f801f",
        "warning": "#a4670a",
        "error": "#d20f39",
        "keyword": "#8839ef",
        "function": "#1e66f5",
        "type": "#179299",
        "string": "#40a02b",
        "number": "#fe640b",
        "operator": "#04a5e5",
    },
)

_GRUVBOX_THEME = _palette_theme(
    "gruvbox",
    background="dark",
    palette={
        "fg": "#ebdbb2",
        "muted": "#a89984",
        "dim": "#928374",
        "border": "#504945",
        "surface": "#282828",
        "selection": "#3c3836",
        "accent": "#fe8019",
        "title": "#fabd2f",
        "info": "#8ec07c",
        "link": "#83a598",
        "success": "#b8bb26",
        "warning": "#fabd2f",
        "error": "#fb4934",
        "keyword": "#fb4934",
        "function": "#b8bb26",
        "type": "#fabd2f",
        "string": "#b8bb26",
        "number": "#d3869b",
        "operator": "#8ec07c",
    },
)

_NORD_THEME = _palette_theme(
    "nord",
    background="dark",
    palette={
        "fg": "#eceff4",
        "muted": "#9aa7b8",
        "dim": "#74829e",
        "border": "#4c566a",
        "surface": "#2e3440",
        "selection": "#3b4252",
        "accent": "#88c0d0",
        "title": "#81a1c1",
        "info": "#8fbcbb",
        "link": "#81a1c1",
        "success": "#a3be8c",
        "warning": "#ebcb8b",
        "error": "#bf616a",
        "keyword": "#81a1c1",
        "function": "#88c0d0",
        "type": "#8fbcbb",
        "string": "#a3be8c",
        "number": "#b48ead",
        "operator": "#81a1c1",
    },
)

_MONO_THEME = ThemeSpec(
    name="mono",
    background="dark",
    base="native",
    palette={},
    highlights={
        "text": _h(None),
        "muted": _h(None, dim=True),
        "dim": _h(None, dim=True),
        "border": _h(None, dim=True),
        "border_active": _h(None, bold=True),
        "accent": _h(None, bold=True),
        "info": _h(None, bold=True),
        "success": _h(None, bold=True),
        "warning": _h(None, bold=True, underline=True),
        "error": _h(None, bold=True, reverse=True),
        "title": _h(None, bold=True),
        "selection": _h(None, bold=True, reverse=True),
        "cursor": _h(None, bold=True),
        "spinner": _h(None, bold=True),
        "status": _h(None),
        "user": _h(None, bold=True),
        "assistant": _h(None),
        "tool": _h(None, bold=True),
        "tool_icon": _h(None, dim=True),
        "thinking": _h(None, dim=True, italic=True),
        "link": _h(None, underline=True),
        "heading": _h(None, bold=True, underline=True),
        "code": _h(None, bold=True),
        "badge": _h(None, bold=True, reverse=True),
        "key_hint": _h(None, dim=True),
        "progress_fill": _h(None, bold=True),
        "progress_track": _h(None, dim=True),
        "statusline": _h(None),
        "statusline_mode": _h(None, bold=True, reverse=True),
        "statusline_accent": _h(None, bold=True),
        "statusline_muted": _h(None, dim=True),
        "diff_added": _h(None, bold=True),
        "diff_removed": _h(None, italic=True),
        "diff_context": _h(None, dim=True),
        "diff_hunk": _h(None, bold=True),
        "diff_lineno": _h(None, dim=True),
        "syntax_comment": _h(None, dim=True, italic=True),
        "syntax_keyword": _h(None, bold=True),
        "syntax_function": _h(None, bold=True),
        "syntax_type": _h(None, underline=True),
        "syntax_string": _h(None, italic=True),
        "syntax_number": _h(None),
        "syntax_operator": _h(None, bold=True),
        "syntax_punctuation": _h(None, dim=True),
    },
)

BUILTIN_THEMES: Final[Mapping[str, ThemeSpec]] = MappingProxyType(
    {
        theme.name: theme
        for theme in (
            _NATIVE_THEME,
            _VOID_THEME,
            _TOKYONIGHT_THEME,
            _CATPPUCCIN_MOCHA_THEME,
            _CATPPUCCIN_LATTE_THEME,
            _GRUVBOX_THEME,
            _NORD_THEME,
            _MONO_THEME,
        )
    }
)
BUILTIN_THEME_NAMES: Final[tuple[str, ...]] = tuple(BUILTIN_THEMES)


def default_themes_dir() -> Path:
    """User-global theme directory under XDG config home (or APPDATA on Windows)."""
    raw = (os.environ.get("XDG_CONFIG_HOME") or (os.environ.get("APPDATA") if sys.platform == "win32" else None) or "").strip()
    base = Path(raw) if raw else Path.home() / ".config"
    return base / "voidcode" / "themes"


def _spec_from_rule(rule: HighlightRuleConfig | _ThemeFileRule) -> HighlightSpec:
    return HighlightSpec(
        fg=rule.fg,
        bg=rule.bg,
        bold=rule.bold,
        italic=rule.italic,
        underline=rule.underline,
        dim=rule.dim,
        strike=rule.strike,
        reverse=rule.reverse,
        link=rule.link,
    )


def _load_theme_file(path: Path) -> ThemeSpec:
    if not path.is_file():
        raise ValueError(f"theme file is not a regular file: {path}")
    if path.stat().st_size > 128 * 1024:
        raise ValueError(f"theme file too large: {path}")
    try:
        raw = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"invalid theme TOML in {path.name}: {exc}") from exc
    try:
        parsed = _ThemeFileSchema.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"invalid theme schema in {path.name}: {exc}") from exc
    name = parsed.name or path.stem
    highlights = {group: _spec_from_rule(rule) for group, rule in parsed.highlights.items()}
    return ThemeSpec(name=name, background=parsed.background, base=parsed.base, palette=parsed.palette, highlights=highlights)


def _spec_from_custom(name: str, custom: CustomThemeConfig) -> ThemeSpec:
    return ThemeSpec(
        name=name,
        background=custom.background,
        base=custom.base,
        palette=custom.palette,
        highlights={group: _spec_from_rule(rule) for group, rule in custom.highlights.items()},
    )


def discover_themes(
    tui_config: TuiConfig | None = None,
    *,
    themes_dir: Path | None = None,
) -> dict[str, ThemeSpec]:
    """Collect built-ins, XDG theme files, and workspace ``[tui.themes]`` specs."""
    catalog: dict[str, ThemeSpec] = dict(BUILTIN_THEMES)
    directory = default_themes_dir() if themes_dir is None else themes_dir
    if directory.exists():
        if not directory.is_dir():
            raise ValueError(f"themes path is not a directory: {directory}")
        for path in sorted(directory.glob("*.toml")):
            spec = _load_theme_file(path)
            catalog[spec.name] = spec
    if tui_config is not None:
        for name, custom in tui_config.themes.items():
            catalog[name] = _spec_from_custom(name, custom)
    return catalog


def theme_entries(
    tui_config: TuiConfig | None = None,
    *,
    themes_dir: Path | None = None,
) -> tuple[tuple[str, ThemeBackground, str], ...]:
    """Ordered ``(name, background, source)`` tuples for pickers and diagnostics."""
    catalog = discover_themes(tui_config, themes_dir=themes_dir)
    workspace_names = set(tui_config.themes) if tui_config is not None else set()
    entries: list[tuple[str, ThemeBackground, str]] = []
    for name, spec in catalog.items():
        source = "workspace" if name in workspace_names else "builtin" if name in BUILTIN_THEMES else "user"
        entries.append((name, spec.background, source))
    return tuple(entries)


def _resolve_color_ref(ref: str | None, palette: Mapping[str, str], *, group: str) -> str | None:
    if ref is None:
        return None
    if ref.startswith("$"):
        key = ref[1:]
        resolved = palette.get(key)
        if resolved is None:
            raise ValueError(f"unknown palette color ${key} referenced by highlight {group!r}")
        return resolved
    return ref


def _merge_inheritance(name: str, catalog: Mapping[str, ThemeSpec]) -> tuple[ThemeBackground, dict[str, str], dict[str, HighlightSpec]]:
    chain: list[ThemeSpec] = []
    seen: set[str] = set()
    cursor: str | None = name
    while cursor is not None:
        if cursor in seen:
            raise ValueError(f"theme inheritance cycle involving {cursor!r}")
        seen.add(cursor)
        spec = catalog.get(cursor)
        if spec is None:
            available = ", ".join(sorted(catalog))
            if not chain:
                raise ValueError(f"unknown TUI theme {cursor!r} (available: {available})")
            raise ValueError(f"theme {chain[-1].name!r} extends unknown base theme {cursor!r}")
        chain.append(spec)
        cursor = spec.base
    palette: dict[str, str] = {}
    highlights: dict[str, HighlightSpec] = {}
    for spec in reversed(chain):
        for p_key, p_val in spec.palette.items():
            palette[p_key] = p_val
        for group, rule in spec.highlights.items():
            highlights[group] = rule
    return chain[0].background, palette, highlights


def _hex_rgb(color: str) -> tuple[int, int, int] | None:
    if not color.startswith("#") or len(color) != 7:
        return None
    try:
        return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
    except ValueError:
        return None


def _blend_hex(base: str, overlay: str, *, weight: float) -> str | None:
    base_rgb = _hex_rgb(base)
    over_rgb = _hex_rgb(overlay)
    if base_rgb is None or over_rgb is None:
        return None
    r = round(base_rgb[0] * (1.0 - weight) + over_rgb[0] * weight)
    g = round(base_rgb[1] * (1.0 - weight) + over_rgb[1] * weight)
    b = round(base_rgb[2] * (1.0 - weight) + over_rgb[2] * weight)
    return f"#{min(255, max(0, r)):02x}{min(255, max(0, g)):02x}{min(255, max(0, b)):02x}"


def subtle_diff_backgrounds(theme: ResolvedTheme) -> tuple[str | None, str | None]:
    """Return subtle (added_bg, removed_bg) for truecolor themes when surface tinting is enabled."""
    surface = theme.palette.get("surface")
    if surface is None:
        return None, None
    weight = 0.14 if theme.background == "dark" else 0.12
    added_fg = theme.get("diff_added").fg
    removed_fg = theme.get("diff_removed").fg
    added_bg = _blend_hex(surface, added_fg, weight=weight) if added_fg is not None else None
    removed_bg = _blend_hex(surface, removed_fg, weight=weight) if removed_fg is not None else None
    return added_bg, removed_bg


def resolve_theme(
    name: str,
    *,
    tui_config: TuiConfig | None = None,
    themes_dir: Path | None = None,
    surfaces: TuiSurfacesMode = "transparent",
) -> ResolvedTheme:
    """Resolve theme inheritance, user overrides, ``$palette`` refs, and ``link`` chains."""
    catalog = discover_themes(tui_config, themes_dir=themes_dir)
    background, palette, raw_rules = _merge_inheritance(name, catalog)
    explicit_highlights = set(tui_config.highlights) if tui_config is not None else set()
    if tui_config is not None:
        palette.update(tui_config.palette)
        for group, rule in tui_config.highlights.items():
            raw_rules[group] = _spec_from_rule(rule)

    if surfaces != "tinted":
        # Keep transparent terminal chrome clean in transparent/outputs modes unless explicitly overridden.
        for bar_group in ("statusline", "statusline_accent", "statusline_muted"):
            if bar_group not in explicit_highlights and bar_group in raw_rules:
                bar_rule = raw_rules[bar_group]
                if bar_rule.link is None and bar_rule.bg is not None:
                    raw_rules[bar_group] = HighlightSpec(
                        fg=bar_rule.fg,
                        bg=None,
                        bold=bar_rule.bold,
                        italic=bar_rule.italic,
                        underline=bar_rule.underline,
                        dim=bar_rule.dim,
                        strike=bar_rule.strike,
                        reverse=bar_rule.reverse,
                    )
        if "statusline_mode" not in explicit_highlights and "statusline_mode" in raw_rules:
            mode_rule = raw_rules["statusline_mode"]
            if mode_rule.link is None and mode_rule.bg == "$accent":
                raw_rules["statusline_mode"] = HighlightSpec(fg="$accent", bg=None, bold=True)

    resolved: dict[str, ResolvedHighlight] = {}
    resolving: list[str] = []

    def resolve_group(group: str) -> ResolvedHighlight:
        if group in resolved:
            return resolved[group]
        if group in resolving:
            cycle = " -> ".join([*resolving, group])
            raise ValueError(f"highlight link cycle: {cycle}")
        resolving.append(group)
        try:
            rule = raw_rules.get(group)
            if rule is None:
                fallback = _NATIVE_THEME.highlights.get(group)
                if fallback is None:
                    raise ValueError(f"missing highlight definition for {group!r}")
                rule = fallback
            if rule.link is not None:
                if rule.link not in HIGHLIGHT_GROUPS:
                    raise ValueError(f"highlight {group!r} links to unknown group {rule.link!r}")
                result = resolve_group(rule.link)
            else:
                result = ResolvedHighlight(
                    fg=_resolve_color_ref(rule.fg, palette, group=group),
                    bg=_resolve_color_ref(rule.bg, palette, group=group),
                    bold=bool(rule.bold),
                    italic=bool(rule.italic),
                    underline=bool(rule.underline),
                    dim=bool(rule.dim),
                    strike=bool(rule.strike),
                    reverse=bool(rule.reverse),
                )
            resolved[group] = result
            return result
        finally:
            resolving.pop()

    for group in HIGHLIGHT_GROUPS:
        resolve_group(group)

    return ResolvedTheme(
        name=name,
        background=background,
        palette=MappingProxyType(palette),
        groups=MappingProxyType(resolved),
    )


def _linear_channel(channel: int) -> float:
    srgb = channel / 255.0
    return srgb / 12.92 if srgb <= 0.03928 else ((srgb + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color: str) -> float:
    raw = hex_color.lstrip("#")
    r, g, b = int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)
    return 0.2126 * _linear_channel(r) + 0.7152 * _linear_channel(g) + 0.0722 * _linear_channel(b)


def contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    """WCAG 2.1 contrast ratio between two ``#RRGGBB`` hex colors."""
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    bright, dark = max(l1, l2), min(l1, l2)
    return (bright + 0.05) / (dark + 0.05)
