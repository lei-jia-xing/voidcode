"""Chrome presets, declarative statusline segments, config revision neutrality, and keymaps."""

from __future__ import annotations

import re
from argparse import Namespace
from pathlib import Path

import pytest
from rich.color import ColorSystem

from voidcode.bootstrap import admit_live, bundled_sources
from voidcode.cli import _tui_prefs
from voidcode.config import parse_config
from voidcode.sdk import ui
from voidcode.sdk._client_common import (
    HealthModel,
    HealthStatus,
)
from voidcode.sdk._client_protocol import ClientCapabilities
from voidcode.sdk.commands import CommandDescriptor
from voidcode.sdk.views import UiViewData, ViewContent, describe_view
from voidcode.tui.chrome import CHROME_PRESETS, resolve_chrome
from voidcode.tui.formatting import resolve_keymaps
from voidcode.tui.statusline import StatuslineSnapshot, render_statusline_row
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.themes import resolve_theme

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return ANSI_RE.sub("", text)


def test_chrome_presets_and_precedence() -> None:
    for style_name in ("classic", "boxed", "minimal", "zen", "rail", "dense"):
        assert style_name in CHROME_PRESETS
    cfg = parse_config({"tui": {"style": "boxed", "footer": "compact"}})
    chrome = resolve_chrome(cfg.tui)
    assert chrome.style == "boxed"
    assert chrome.border == "box"
    assert chrome.composer_style == "box"
    assert chrome.footer == "compact"  # explicit field beats preset default

    cli_chrome = resolve_chrome(cfg.tui, border_override="borderless", footer_override="off")
    assert cli_chrome.border == "borderless"
    assert cli_chrome.footer == "off"


def test_extended_tui_config_causes_zero_revision_churn(tmp_path: Path) -> None:
    base = {"schema_version": 1, "plugins": {}}
    extended = {
        **base,
        "tui": {
            "theme": "tokyonight",
            "style": "dense",
            "statusline": {"segments": ["mode", "model", "theme"], "separator": " │ "},
            "palette": {"brand": "#ff79c6"},
            "highlights": {"accent": {"fg": "$brand", "bold": True}},
            "keys": {"alt+t": "theme.picker", "alt+r": False},
        },
    }
    first = admit_live(parse_config(base), workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-1")
    second = admit_live(parse_config(extended), workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-1")
    assert dict(first.revision_payload) == dict(second.revision_payload)
    assert dict(first.private_snapshot) == dict(second.private_snapshot)
    assert first.config == second.config


def test_cli_tui_prefs_reject_unknown_theme_before_launch(tmp_path: Path) -> None:
    (tmp_path / "voidcode.toml").write_text('schema_version = 1\n\n[tui]\ntheme = "missing-theme"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="cannot resolve TUI theme"):
        _tui_prefs(Namespace(server=None, no_border=False, footer=None, show_session=False), workspace=tmp_path)


def test_statusline_renders_custom_segments_plugin_views_and_narrow_fit() -> None:
    from tests.fixtures.tui_stubs import StubClient

    class _Client(StubClient):
        capabilities = ClientCapabilities()

        def __init__(self) -> None:
            super().__init__()

        def health(self) -> HealthStatus:
            # Undriven: refresh_health swallows failures, whereas StubClient's
            # None would crash _handle_health (precedent: test_client_capabilities).
            raise NotImplementedError("health refresh is not driven by this stub")

    health = HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/srv/project",
        revision_id="rev-1",
        launch_protocol=1,
        core_version="test",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="openai/gpt-5.2",
            provider="openai",
            model="gpt-5.2",
            reasoning_effort="high",
            reasoning_levels=("low", "high"),
            context_window=200000,
        ),
    )
    cfg = parse_config(
        {
            "tui": {
                "theme": "tokyonight",
                "style": "dense",
                "statusline": {"segments": ["mode", "plugin:vcs.qualified", "workspace", "model", "effort", "theme"], "separator": " │ "},
            }
        }
    )
    chrome = resolve_chrome(cfg.tui)
    styles = Styles(ColorSystem.TRUECOLOR, theme=resolve_theme("tokyonight", themes_dir=Path("/nonexistent")))
    status_view = describe_view("vcs", "branch", ViewContent("Branch", UiViewData(ui.text("git:main")), placement="statusline"))
    qualified = describe_view("vcs", "vcs.qualified", ViewContent("Qualified", UiViewData(ui.text("qual:yes")), placement="statusline"))
    snap = StatuslineSnapshot(
        chrome=chrome,
        upgrade=health,
        client=_Client(),
        session_id="sess-1234",
        show_session=False,
        catalog_revision="rev-1234",
        latest_input_tokens=4000,
        cumulative_input_tokens=4000,
        cumulative_output_tokens=1000,
        run_active=True,
        gate_open=False,
        shell_input=False,
        live_views=(status_view, qualified),
        custom_configured=True,
    )
    wide = _plain(render_statusline_row(snap, width=140, styles=styles))
    assert "RUN" in wide
    assert "/srv/project" in wide
    assert "openai/gpt-5.2" in wide
    assert "theme:tokyonight" in wide
    assert "git:main" in wide
    assert wide.count("qual:yes") == 1
    assert wide.index("qual:yes") < wide.index("/srv/project")

    narrow = _plain(render_statusline_row(snap, width=28, styles=styles))
    assert "openai/gpt-5.2" in narrow
    assert len(narrow) <= 28


def test_statusline_shows_context_percent_cache_hit_and_style_label() -> None:
    from tests.fixtures.tui_stubs import StubClient

    class _Client(StubClient):
        capabilities = ClientCapabilities()

    cfg = parse_config({"tui": {"theme": "tokyonight", "style": "dense", "statusline": {"segments": ["context", "style"]}}})
    styles = Styles(ColorSystem.TRUECOLOR, theme=resolve_theme("tokyonight", themes_dir=Path("/nonexistent")))
    health = HealthStatus(
        status="ok",
        stage="serving",
        pid=1,
        workspace="/srv/project",
        revision_id="rev-1234",
        launch_protocol=1,
        core_version="1",
        generation=1,
        active_upgrade=None,
        model=HealthModel(
            raw="openai/gpt-5.2",
            provider="openai",
            model="gpt-5.2",
            reasoning_effort=None,
            reasoning_levels=(),
            context_window=200_000,
        ),
    )
    snap = StatuslineSnapshot(
        chrome=resolve_chrome(cfg.tui),
        upgrade=health,
        client=_Client(),
        session_id="sess-1234",
        show_session=False,
        catalog_revision="rev-1234",
        latest_input_tokens=40_000,
        latest_cache_read_tokens=30_000,
        cumulative_input_tokens=40_000,
        cumulative_output_tokens=1_000,
        run_active=False,
        gate_open=False,
        shell_input=False,
        custom_configured=True,
    )
    rendered = _plain(render_statusline_row(snap, width=100, styles=styles))
    assert "40.0k/200k (20%) · 75% cache" in rendered
    assert "style:dense" in rendered


def test_keymap_overrides_unbind_and_effective_hints() -> None:
    descriptors = (CommandDescriptor(name="subagents.monitor", owner="subagents", description="Monitor", default_shortcut="alt+a"),)
    bindings, conflicts, client_bindings, action_chords = resolve_keymaps(
        descriptors,
        overrides={
            "alt+a": False,
            "alt+m": "subagents.monitor",
            "alt+t": "theme.picker",
            "ctrl+o": False,
        },
    )
    assert conflicts == {}
    assert "alt+a" not in bindings
    assert bindings["alt+m"].name == "subagents.monitor"
    assert "ctrl+o" not in client_bindings
    assert client_bindings["alt+t"] == "theme.picker"
    assert action_chords["subagents.monitor"] == "alt+m"
    assert action_chords["theme.picker"] == "alt+t"

    with pytest.raises(ValueError, match="reserved for core editor navigation"):
        parse_config({"tui": {"keys": {"ctrl+c": "theme.picker"}}})


def test_app_remapped_shortcut_opens_theme_picker() -> None:
    from tests.fixtures.tui_stubs import StubClient, StubTerminal
    from voidcode.tui.keys import Key
    from voidcode.tui.theme_picker import InteractiveThemePicker

    cfg = parse_config({"tui": {"keys": {"alt+t": "theme.picker"}}})
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal(width=80), tui_config=cfg.tui, themes_dir=Path("/nonexistent"))
    app._handle_composer_key(Key("alt+t"))
    assert isinstance(app.active_overlay, InteractiveThemePicker)


def test_chord_modifier_order_canonicalized_across_decoder_composer_and_config() -> None:
    from voidcode.tui.composer import Composer
    from voidcode.tui.formatting import RESERVED_SHORTCUTS, normalize_chord
    from voidcode.tui.keys import Key, KeyDecoder

    # Legacy ESC + uppercase E and Kitty CSI-u Shift+Alt+e produce the same canonical chord.
    esc_keys = KeyDecoder().feed(b"\x1bE")
    kitty_keys = KeyDecoder(kitty_active=True).feed(b"\x1b[101;4u")
    assert esc_keys[0].name == "shift+alt+e"
    assert kitty_keys[0].name == "shift+alt+e"

    assert normalize_chord("alt+shift+e") == "shift+alt+e"
    assert "shift+alt+e" in RESERVED_SHORTCUTS
    assert Composer.owns_key("alt+shift+e")
    assert Composer.owns_key("shift+alt+e")

    composer = Composer(width=60, max_height=5)
    composer.handle_key(Key("paste", text="\n".join(f"line {i}" for i in range(20))))
    assert composer.paste_blocks[0][2] is True
    composer.handle_key(Key("left"))
    composer.handle_key(Key("shift+alt+e"))
    assert composer.paste_blocks[0][2] is False
    composer.handle_key(Key("alt+shift+e"))
    assert composer.paste_blocks[0][2] is True

    with pytest.raises(ValueError, match="reserved for core editor navigation"):
        parse_config({"tui": {"keys": {"alt+shift+e": "theme.picker"}}})
