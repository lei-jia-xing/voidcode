"""Tests for Stage D2 fuzzy matching, previewing choices picker, M-x command palette, and $EDITOR."""

from __future__ import annotations

import sys
from pathlib import Path

from tests.fixtures.tui_stubs import StubClient, StubTerminal, plain_rows
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor, PluginCatalogEntry
from voidcode.sdk.views import ChoiceOption, ChoicesViewData
from voidcode.tui.keys import Key
from voidcode.tui.picker import InteractivePalette, fuzzy_filter, fuzzy_score
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import InteractiveChoices


def test_fuzzy_score_and_filter_rank_exact_prefix_boundary_and_subsequence() -> None:
    items = ("session.rewind", "plan.list", "plan.use", "permissions", "palette")
    ranked = fuzzy_filter(items, "pl", lambda x: (x,))
    # "plan.*" prefix matches beat subsequence matches ("palette"), with shorter prefix first.
    assert set(ranked[:2]) == {"plan.list", "plan.use"}
    assert "palette" in ranked
    assert "session.rewind" not in ranked

    # Multi-token Unicode fuzzy matching.
    cn_items = ("01-重构-auth-流程.md", "02-修复-数据库-锁.md")
    assert fuzzy_filter(cn_items, "重构 auth", lambda x: (x,)) == ("01-重构-auth-流程.md",)
    assert fuzzy_score("zzz", "plan.list") is None


def test_choices_picker_supports_fuzzy_filter_detail_and_live_preview() -> None:
    data = ChoicesViewData(
        options=(
            ChoiceOption(
                id="local://plans/01-auth.md",
                label="01-auth.md — Auth Refactor",
                detail="active",
                preview="# Auth Plan\nMigrate tokens to PKCE.",
            ),
            ChoiceOption(
                id="local://plans/02-cache.md",
                label="02-cache.md — Redis Cache",
                detail="14 lines",
                preview="# Cache Plan\nAdd LRU layer.",
            ),
        ),
        action="plan.use",
        argument_name="target",
    )
    picker = InteractiveChoices(data, revision_id="rev-1", title="Session Plans")
    styles = Styles(None)

    first_frame = plain_rows(picker.render_rows(80, styles, max_rows=20))
    assert "active" in first_frame
    assert "Migrate tokens to PKCE." in first_frame

    # Arrow down switches live preview to the second option.
    picker.handle_key(Key("down"))
    second_frame = plain_rows(picker.render_rows(80, styles, max_rows=20))
    assert "Add LRU layer." in second_frame

    # Fuzzy filter "rdc" matches "Redis Cache" via subsequence.
    for ch in "rdc":
        picker.handle_key(Key(ch, ch))
    assert picker.selected_id == "local://plans/02-cache.md"


def test_alt_p_opens_command_palette_and_dispatches_selected_control_or_command() -> None:
    plan_cmd = CommandDescriptor(name="plan.list", description="List all session plans", owner="plan")
    dispatched: list[str] = []

    class _CatClient(StubClient):
        def command_catalog(self) -> CommandCatalog:
            return CommandCatalog(revision_id="rev-1", commands=(plan_cmd,), plugins=(PluginCatalogEntry(id="plan"),))

    app = CoreTuiApp(_CatClient(), session_id="s1", terminal=StubTerminal(width=90, chrome_only=True))
    app._dispatch_catalog_command = lambda desc, arg: dispatched.append(desc.name)  # type: ignore[method-assign]

    # Alt+P opens the global palette.
    app._handle_composer_key(Key("alt+p"))
    assert isinstance(app.active_overlay, InteractivePalette)

    palette_text = plain_rows(app.active_overlay.render_rows(90, Styles(None)))
    assert "/theme" in palette_text
    assert any(entry.label == "/plan list" for entry in app.active_overlay.entries)

    # Fuzzy-filter to "plan list" -> surfaces /plan list with preview, and Enter dispatches it.
    for ch in "plan list":
        app._handle_overlay_key(Key(ch, ch))
    filtered_text = plain_rows(app.active_overlay.render_rows(90, Styles(None)))
    assert "/plan list" in filtered_text
    assert "Owner: plan" in filtered_text
    app._handle_overlay_key(Key("enter"))
    assert app.active_overlay is None
    assert dispatched == ["plan.list"]


def test_ctrl_g_external_editor_suspends_and_updates_composer_draft(tmp_path: Path, monkeypatch) -> None:
    script = tmp_path / "fake_editor.py"
    script.write_text(
        "import pathlib, sys\np = pathlib.Path(sys.argv[1])\np.write_text(p.read_text(encoding='utf-8') + ' + edited', encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VISUAL", f"{sys.executable} {script}")
    monkeypatch.delenv("EDITOR", raising=False)

    app = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal(width=80, chrome_only=True), workspace_dir=tmp_path)
    app.composer.set_text("initial draft")
    app._handle_composer_key(Key("ctrl+g"))

    assert app.composer.value == "initial draft + edited"
    assert "Draft updated" in app.status_line
