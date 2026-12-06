"""Neovim-style themes, highlight link resolution, overrides, and contrast checks."""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.color import ColorSystem

from voidcode.config import parse_config
from voidcode.tui.styles import Styles
from voidcode.tui.themes import BUILTIN_THEME_NAMES, HIGHLIGHT_GROUPS, contrast_ratio, resolve_theme, theme_entries


@pytest.mark.parametrize("theme_name", BUILTIN_THEME_NAMES)
@pytest.mark.parametrize("color_system", [ColorSystem.TRUECOLOR, ColorSystem.EIGHT_BIT, ColorSystem.STANDARD, None])
def test_builtin_themes_resolve_all_groups_and_render_across_depths(
    theme_name: str,
    color_system: ColorSystem | None,
) -> None:
    resolved = resolve_theme(theme_name, themes_dir=Path("/nonexistent"))
    assert resolved.name == theme_name
    for group in HIGHLIGHT_GROUPS:
        assert group in resolved.groups

    styles = Styles(color_system, theme=resolved)
    for group in ("text", "accent", "success", "warning", "error", "diff_added", "diff_removed", "statusline_mode"):
        rendered = styles.render(group, "sample")
        fg_only = styles.fg(group, "sample")
        if color_system is None:
            assert "\x1b" not in rendered
            assert "\x1b" not in fg_only
        assert "sample" in rendered
        assert "sample" in fg_only

    assert styles.rich_theme() is not None
    assert styles.syntax_theme() is not None


def test_truecolor_themes_maintain_accessible_contrast() -> None:
    for theme_name in ("void", "tokyonight", "catppuccin-mocha", "catppuccin-latte", "gruvbox", "nord"):
        resolved = resolve_theme(theme_name, themes_dir=Path("/nonexistent"))
        fg = resolved.palette["fg"]
        surface = resolved.palette["surface"]
        accent = resolved.palette["accent"]
        assert contrast_ratio(fg, surface) >= 4.5, f"{theme_name} fg/surface contrast too low"
        assert contrast_ratio(accent, surface) >= 3.0, f"{theme_name} accent/surface contrast too low"


def test_workspace_theme_inheritance_links_and_highlight_overrides(tmp_path: Path) -> None:
    cfg = parse_config(
        {
            "schema_version": 1,
            "tui": {
                "theme": "custom-night",
                "palette": {"emerald": "#10b981"},
                "highlights": {
                    "diff_added": {"fg": "$emerald", "bold": True},
                    "heading": {"link": "diff_added"},
                },
                "themes": {
                    "custom-night": {
                        "background": "dark",
                        "base": "tokyonight",
                        "palette": {"mint": "#34d399"},
                        "highlights": {"accent": {"fg": "$mint"}},
                    }
                },
            },
        }
    )
    resolved = resolve_theme(cfg.tui.theme, tui_config=cfg.tui, themes_dir=tmp_path)
    assert resolved.get("accent").fg == "#34d399"
    assert resolved.get("diff_added").fg == "#10b981"
    assert resolved.get("diff_added").bold is True
    assert resolved.get("heading") == resolved.get("diff_added")


def test_xdg_theme_files_discovered_and_malformed_fails_visibly(tmp_path: Path) -> None:
    good = tmp_path / "ocean.toml"
    good.write_text(
        'background = "dark"\nbase = "nord"\n\n[palette]\nsea = "#38bdf8"\n\n[highlights]\naccent = { fg = "$sea", bold = true }\n',
        encoding="utf-8",
    )
    entries = dict((name, (bg, src)) for name, bg, src in theme_entries(themes_dir=tmp_path))
    assert entries["ocean"] == ("dark", "user")
    resolved = resolve_theme("ocean", themes_dir=tmp_path)
    assert resolved.get("accent").fg == "#38bdf8"

    (tmp_path / "broken.toml").write_text("not = [valid", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid theme TOML"):
        resolve_theme("ocean", themes_dir=tmp_path)


def test_theme_validation_refuses_unknown_names_palette_refs_and_cycles(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown TUI theme"):
        resolve_theme("does-not-exist", themes_dir=tmp_path)

    bad_cycle = parse_config(
        {
            "tui": {
                "theme": "tokyonight",
                "highlights": {
                    "accent": {"link": "title"},
                    "title": {"link": "accent"},
                },
            }
        }
    )
    with pytest.raises(ValueError, match="highlight link cycle"):
        resolve_theme("tokyonight", tui_config=bad_cycle.tui, themes_dir=tmp_path)

    bad_palette = parse_config({"tui": {"theme": "tokyonight", "highlights": {"accent": {"fg": "$missing"}}}})
    with pytest.raises(ValueError, match="unknown palette color"):
        resolve_theme("tokyonight", tui_config=bad_palette.tui, themes_dir=tmp_path)

    bad_inherit = parse_config(
        {
            "tui": {
                "theme": "a",
                "themes": {
                    "a": {"base": "b"},
                    "b": {"base": "a"},
                },
            }
        }
    )
    with pytest.raises(ValueError, match="inheritance cycle"):
        resolve_theme("a", tui_config=bad_inherit.tui, themes_dir=tmp_path)
