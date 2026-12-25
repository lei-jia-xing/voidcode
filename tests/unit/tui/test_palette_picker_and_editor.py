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


def test_palette_shows_canonical_name_for_entry_none_commands() -> None:
    hidden = CommandDescriptor(name="snapshots.preview", description="Preview file undo actions", owner="snapshots", entry=None)

    class _CatClient(StubClient):
        def command_catalog(self) -> CommandCatalog:
            return CommandCatalog(revision_id="rev-1", commands=(hidden,), plugins=(PluginCatalogEntry(id="snapshots"),))

    app = CoreTuiApp(_CatClient(), session_id="s1", terminal=StubTerminal(width=90, chrome_only=True))
    app._handle_composer_key(Key("alt+p"))
    assert isinstance(app.active_overlay, InteractivePalette)
    entry = next(item for item in app.active_overlay.entries if item.id == "cmd:snapshots.preview")
    assert entry.label == "snapshots.preview"
    assert entry.detail == "Preview file undo actions"


def test_choices_caps_detail_approval_shows_scroll_indicator_and_tinted_fills_gap() -> None:
    from rich.color import ColorSystem
    from rich.text import Text

    from voidcode.sdk.tools import ApprovalDiffPreview, ToolCall
    from voidcode.tui.gates import ApprovalGate
    from voidcode.tui.themes import resolve_theme
    from voidcode.tui.view_overlays import InteractiveApproval, frame_overlay_panel

    # 1) Long detail never crushes the option label to "M…" or wraps onto a second line.
    choices = InteractiveChoices(
        ChoicesViewData(
            options=(
                ChoiceOption(
                    id="opt-1",
                    label="Model Alpha",
                    detail="A very long descriptive detail sentence that would otherwise crush the label or wrap",
                ),
            ),
            action="pick",
        ),
        title="Pick",
    )
    rendered = plain_rows(choices.render_rows(52, Styles(None), max_rows=10))
    opt_lines = [line for line in rendered.splitlines() if "Model" in line]
    assert len(opt_lines) == 1
    assert "Model Alpha" in opt_lines[0] or "Model Al" in opt_lines[0]
    assert "M…" not in opt_lines[0]

    # 2) Overflowing approval diff displays a scroll position indicator.
    before = "\n".join(f"line-{i}" for i in range(25))
    after = before + "\nline-25"
    approval = InteractiveApproval(
        ApprovalGate(
            call=ToolCall(tool_name="edit", arguments={"path": "a.py"}),
            request_id="appr-scroll",
            run_id="r1",
            revision_id="rev-1",
            preview=ApprovalDiffPreview(path="a.py", before=before, after=after),
        )
    )
    approval_text = plain_rows(approval.render_rows(80, Styles(None), max_rows=10))
    assert "Lines 1–" in approval_text

    # 3) Tinted overlay panel paints surface_bg on the rail gap and padded tail.
    theme = resolve_theme("tokyonight", themes_dir=Path("/nonexistent"), surfaces="tinted")
    tinted = Styles(ColorSystem.TRUECOLOR, theme=theme, surfaces="tinted")
    rows = frame_overlay_panel(Text("hi"), title="T", width=30, styles=tinted, panel_box=None)
    body_text = Text.from_ansi(rows[1])
    assert body_text.plain.startswith("▎ hi")
    assert len(body_text.plain) == 30
    assert any(span.style is not None and not isinstance(span.style, str) and span.style.bgcolor is not None for span in body_text.spans)


def test_key_decoder_ctrl_j_and_fast_escape_punctuation() -> None:
    from voidcode.tui.keys import KeyDecoder

    decoder = KeyDecoder()
    assert decoder.feed(b"\r") == [Key("enter")]
    assert decoder.feed(b"\n") == [Key("ctrl+j")]
    assert decoder.feed(b"\x1b/") == [Key("escape"), Key("/", "/")]
    assert decoder.feed(b"\x1b?") == [Key("escape"), Key("?", "?")]
    assert decoder.feed(b"\x1b!") == [Key("escape"), Key("!", "!")]
    assert decoder.feed(b"\x1b1") == [Key("escape"), Key("1", "1")]


def test_remote_theme_does_not_create_local_toml_and_dedups_errors_and_overlays(tmp_path: Path) -> None:
    from tests.fixtures.tui_stubs import make_stream_event
    from voidcode.sdk.commands import CommandPresentation, CommandResult
    from voidcode.tui.stream_handlers import handle_stream_event

    # Remote /theme when no voidcode.toml exists leaves tmp_path untouched.
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal(width=80), tui_config_dir=tmp_path)
    app._dispatch_slash_command("/theme tokyonight")
    assert not (tmp_path / "voidcode.toml").exists()
    assert "session only" in app.status_line

    # Duplicate failed plugin command error renders once and strips ValueError: prefix.
    app2 = CoreTuiApp(StubClient(), session_id="s1", terminal=StubTerminal(width=80))
    assert app2._overlay_actions.claim_command_error("reload", "ValueError: bad config") is True
    assert app2._overlay_actions.claim_command_error("reload", "bad config") is False
    rows: list[str] = []
    handle_stream_event(
        app2,
        make_stream_event(
            1,
            "core.command_completed",
            session_id="s1",
            name="reload",
            result=CommandResult(status="error", error="bad config").as_payload(),
        ),
        rows,
    )
    assert rows == []

    # Local command opening a markdown/ui overlay skips duplicate scrollback dump.
    app2._overlay_actions.mark_overlay_command("todo")
    md_result = CommandResult(
        status="ok",
        output="Todo table",
        presentation=CommandPresentation(title="Todo", view_type="markdown", data={"content": "# Tasks"}),
    )
    handle_stream_event(
        app2,
        make_stream_event(2, "core.command_completed", session_id="s1", name="todo", result=md_result.as_payload()),
        rows,
    )
    assert rows == []


def test_load_model_choices_fetches_dynamic_provider_models_with_cache(tmp_path: Path, monkeypatch) -> None:
    from voidcode.capabilities.providers.registry import PROVIDER_TABLE
    from voidcode.tui import operations
    from voidcode.tui.views import InteractiveModelPicker

    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(operations, "auth_path", lambda: tmp_path / "no-auth.json")
    (tmp_path / "voidcode.toml").write_text('[providers.openrouter]\napi_key = "test-key"\n', encoding="utf-8")
    calls: list[str] = []

    class _FakeRegistered:
        def __init__(self, name: str, _configs: object) -> None:
            self.name = name

        def list_models(self) -> tuple[str, ...]:
            calls.append(self.name)
            return ("anthropic/claude-3.5-sonnet", "openai/gpt-4o")

        def close(self) -> None:
            pass

    monkeypatch.setattr(operations, "RegisteredProvider", _FakeRegistered)
    operations._LIVE_MODEL_CACHE.clear()
    picker = InteractiveModelPicker(revision_id="rev-1")
    first = operations.load_model_choices(tmp_path, picker=picker, session_id="s1", generation=0)
    second = operations.load_model_choices(tmp_path, picker=picker, session_id="s1", generation=0)
    assert first.error is None
    assert first.models == ("openrouter/anthropic/claude-3.5-sonnet", "openrouter/openai/gpt-4o")
    assert second.models == first.models
    assert calls == ["openrouter"]


def test_model_picker_keeps_external_configured_models_without_native_discovery(tmp_path: Path, monkeypatch) -> None:
    from voidcode.capabilities.providers.registry import PROVIDER_TABLE
    from voidcode.tui import operations
    from voidcode.tui.views import InteractiveModelPicker

    for row in PROVIDER_TABLE:
        for variable in row.env_vars:
            monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(operations, "auth_path", lambda: tmp_path / "no-auth.json")
    (tmp_path / "voidcode.toml").write_text('[model]\nmodel = "echo/demo"\n[providers.echo]\ncustom = "local"\n', encoding="utf-8")

    def discovery_forbidden(*args, **kwargs):
        raise AssertionError("native model discovery must not guess an external provider's wire")

    monkeypatch.setattr(operations, "_live_provider_models", discovery_forbidden)
    picker = InteractiveModelPicker(revision_id="rev")
    result = operations.load_model_choices(tmp_path, picker=picker, session_id="s", generation=0)
    assert result.error is None and result.models == ("echo/demo",)


def test_busy_command_serializes_with_reload_without_sequence_mismatch(tmp_path: Path) -> None:
    import threading
    import time

    from voidcode.bootstrap import bundled_sources, open_core
    from voidcode.config import dumps_toml

    plugin_dir = tmp_path / "slowbusy"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text(
        "from voidcode.sdk.arguments import NoArguments\n"
        "from voidcode.sdk.commands import command, CommandResult\n"
        "from voidcode.sdk.plugin import Plugin\n"
        "from voidcode.sdk.tools import ToolEffect\n"
        "import pathlib, time\n"
        "@command(name='slowbusy', description='Slow', args=NoArguments, effects={ToolEffect.SESSION}, busy_gate=True)\n"
        "def slowbusy(args, *, invocation, services):\n"
        "    marker = pathlib.Path(__file__).with_name('started')\n"
        "    marker.touch()\n"
        "    gate = pathlib.Path(__file__).with_name('release')\n"
        "    while not gate.exists():\n"
        "        time.sleep(0.01)\n"
        "    return CommandResult(status='ok', output='done')\n"
        "def create_plugin(_config):\n"
        "    return Plugin(commands=(slowbusy,))\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plugins: dict[str, object] = {name: {"enabled": False} for name in bundled_sources()}
    plugins["slowbusy"] = {"path": str(plugin_dir)}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}), encoding="utf-8")
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        sid = core.create_session().session_id
        rev = core.command_catalog().revision_id
        results: list[object] = []

        def run_busy() -> None:
            results.append(core.invoke_command(sid, "slowbusy", {}, expected_revision=rev))

        t = threading.Thread(target=run_busy)
        t.start()
        deadline = time.monotonic() + 3.0
        while not (plugin_dir / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (plugin_dir / "started").exists()

        reload_res = core.invoke_command(sid, "reload", {}, expected_revision=rev)
        assert reload_res.status == "error"
        assert "sequence mismatch" not in (reload_res.error or "").lower()
        assert "active work" in (reload_res.error or "").lower()

        (plugin_dir / "release").touch()
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert results and getattr(results[0], "status", None) == "ok"


def test_help_lists_tui_controls_and_dispatch_coerces_integer_arg() -> None:
    from voidcode.sdk.commands import CommandResult, SlashEntry
    from voidcode.tui.events import CommandDoneEvent

    terminal = StubTerminal(width=90, chrome_only=True)
    app = CoreTuiApp(StubClient(), session_id="s1", terminal=terminal)
    app._streams.mark_command_active()
    app.event_queue.put(
        CommandDoneEvent(
            name="help",
            status="ok",
            result=CommandResult(status="ok", output="Available commands:", data={"commands": []}),
            session_id="s1",
            generation=0,
        )
    )
    app._drain_events()
    committed = plain_rows(terminal.committed)
    assert "Available commands:" in committed
    assert "TUI Controls:" in committed
    assert "/hotkeys" in committed

    calls: list[tuple[str, dict[str, object]]] = []
    app._invoke_async = lambda name, arguments, revision, **kwargs: calls.append((name, dict(arguments)))  # type: ignore[method-assign]
    int_cmd = CommandDescriptor(
        name="demo.page",
        owner="demo",
        description="Page",
        entry=SlashEntry(path=("demo", "page"), argument="offset"),
        argument_schema={"type": "object", "properties": {"offset": {"type": "integer"}}},
    )
    app._dispatch_catalog_command(int_cmd, "12")
    assert calls == [("demo.page", {"offset": 12})]
