"""Automatic slash-name suggestions for the catalog and local controls."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tests.fixtures.tui_stubs import StubClient as _BaseStubClient
from tests.fixtures.tui_stubs import StubTerminal as _StubTerminal
from tests.fixtures.tui_stubs import settle_app as _settle
from voidcode.capabilities.files.path_queries import PathCompletionRequest, complete_workspace_paths
from voidcode.sdk.commands import CommandCatalog, CommandDescriptor, CommandResult, SlashEntry
from voidcode.sdk.plugin import PluginQueryCaller
from voidcode.tui.catalog import cache as cache_catalog
from voidcode.tui.composer import Composer, ComposerAction
from voidcode.tui.events import CommandPresentationEvent
from voidcode.tui.keys import Key
from voidcode.tui.styles import Styles, symbol
from voidcode.tui.term import visible_width
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.views import OverlayActionSelected


class _StubClient(_BaseStubClient):
    def __init__(self, workspace: Path | None = None) -> None:
        self.workspace_path = workspace or Path.cwd()
        super().__init__(workspace=str(self.workspace_path))

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(
            revision_id="rev-1",
            commands=(
                CommandDescriptor(name="show", owner="core", description="show"),
                CommandDescriptor(name="show.more", owner="core", description="more"),
                CommandDescriptor(name="shout", owner="core", description="shout"),
            ),
        )

    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, object] | None:
        payload = PathCompletionRequest.from_payload(dict(request))
        return complete_workspace_paths(payload, PluginQueryCaller(session_id=session_id, workspace=self.workspace_path)).as_payload()


def _app(workspace: Path | None = None) -> tuple[CoreTuiApp, _StubTerminal]:
    terminal = _StubTerminal()
    client = _StubClient(workspace)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    shown = client.command_catalog()
    cache_catalog(app, shown.commands, shown.revision_id)
    return app, terminal


def _type(app: CoreTuiApp, text: str) -> None:
    for char in text:
        app._handle_composer_key(Key(char, text=char))


def _type_path(app: CoreTuiApp, text: str) -> None:
    _type(app, text)
    _settle(app)


def test_typing_slash_opens_and_filters_without_tab() -> None:
    app, _ = _app()
    app._handle_composer_key(Key("/", text="/"))
    assert app.composer.completion
    _type(app, "ef")
    assert app.composer.completion == ("/effort",)
    app._handle_composer_key(Key("backspace"))
    assert app.composer.value == "/e"
    assert app.composer.completion == ("/edit", "/effort", "/export")


def test_no_match_closes_and_editing_reopens() -> None:
    app, _ = _app()
    _type(app, "/zzz")
    assert app.composer.completion == ()
    for _ in range(3):
        app._handle_composer_key(Key("backspace"))
    assert app.composer.value == "/"
    assert app.composer.completion


def test_arrows_move_tab_accepts_and_esc_keeps_draft() -> None:
    app, _ = _app()
    _type(app, "/sh")
    assert app.composer.completion == ("/shout", "/show")
    app._handle_composer_key(Key("down"))
    assert app.composer.completion_index == 1
    app._handle_composer_key(Key("up"))
    assert app.composer.completion_index == 0
    app._handle_composer_key(Key("down"))
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "/show "
    assert app.composer.completion == ("/show more",)
    _type(app, "x")
    assert app.composer.value == "/show x"
    assert app.composer.completion == ()
    app.composer.clear()
    _type(app, "/sh")
    app._handle_composer_key(Key("escape"))
    assert app.composer.completion == ()
    assert app.composer.value == "/sh"
    app._handle_composer_key(Key("escape"))
    assert app.composer.completion == ()
    assert app.composer.value == "/sh"
    app._handle_composer_key(Key("o", text="o"))
    assert app.composer.value == "/sho"
    assert app.composer.completion == ("/shout", "/show")


def test_partial_enter_fills_without_running_exact_enter_submits() -> None:
    app, _ = _app()
    calls: list[str] = []
    app._dispatch_slash_command = lambda line: calls.append(line) or True
    _type(app, "/sh")
    app._handle_composer_key(Key("down"))
    app._handle_composer_key(Key("enter"))
    assert app.composer.value == "/show"
    assert app.composer.completion == ()
    assert calls == []
    app._handle_composer_key(Key("enter"))
    assert calls == ["/show"]
    assert app.composer.value == ""

    _type(app, "/effort")
    assert app.composer.completion == ("/effort",)
    app._handle_composer_key(Key("enter"))
    assert calls == ["/show", "/effort"]
    assert app.composer.value == ""


def test_moved_highlight_enter_fills_instead_of_running_typed_exact() -> None:
    app, _ = _app()
    calls: list[str] = []
    app._dispatch_slash_command = lambda line: calls.append(line) or True
    _type(app, "/show ")
    assert app.composer.completion == ("/show more",)
    app._handle_composer_key(Key("enter"))
    assert calls == []
    assert app.composer.value == "/show more"
    assert app.composer.completion == ()


def test_args_multiline_plain_and_outside_token_never_open() -> None:
    app, _ = _app()
    _type(app, "/show ")
    assert app.composer.completion == ("/show more",)
    _type(app, "x")
    assert app.composer.completion == ()
    app.composer.clear()
    _type(app, "hello")
    assert app.composer.completion == ()
    app.composer.clear()
    _type(app, "/sh")
    assert app.composer.completion
    app._handle_composer_key(Key("shift+enter"))
    assert "\n" in app.composer.value
    assert app.composer.completion == ()
    app.composer.clear()
    _type(app, "/sh")
    for _ in range(3):
        app._handle_composer_key(Key("left"))
    assert app.composer.cursor == 0
    assert app.composer.completion == ()


def test_midline_slash_completion_replaces_token_without_submitting() -> None:
    app, _ = _app()
    calls: list[str] = []
    app._dispatch_user_prompt = lambda prompt, *, images=(): calls.append(prompt)
    app._dispatch_slash_command = lambda line: calls.append(line) or True

    # Mid-line typing gives candidates. Tab replaces token without dispatching.
    _type(app, "hello /ef")
    assert app.composer.completion == ("/effort",)
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "hello /effort"
    assert app.composer.cursor == len("hello /effort")
    assert app.composer.completion == ()
    assert calls == []

    # Enter on mid-line replaces token without dispatching.
    app.composer.clear()
    _type(app, "prefix /ef")
    assert app.composer.completion == ("/effort",)
    app._handle_composer_key(Key("enter"))
    assert app.composer.value == "prefix /effort"
    assert app.composer.cursor == len("prefix /effort")
    assert app.composer.completion == ()
    assert calls == []
    # 2nd Enter dispatches the user prompt.
    app._handle_composer_key(Key("enter"))
    assert calls == ["prefix /effort"]


def test_midline_trailing_arguments_preserved() -> None:
    app, _ = _app()
    calls: list[str] = []
    app._dispatch_slash_command = lambda line: calls.append(line) or True
    app._dispatch_user_prompt = lambda prompt, *, images=(): calls.append(prompt)

    # /ef now with cursor at /ef completes to /effort now preserving " now"
    _type(app, "/ef now")
    assert app.composer.completion == ()
    for _ in range(4):
        app._handle_composer_key(Key("left"))
    assert app.composer.cursor == 3
    assert app.composer.completion == ("/effort",)

    # Tab completes token and preserves arguments
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "/effort now"
    assert app.composer.cursor == len("/effort")
    assert app.composer.completion == ()
    assert calls == []

    # 2nd Enter dispatches the command with arguments
    app._handle_composer_key(Key("enter"))
    assert calls == ["/effort now"]

    # Enter on /ef now with cursor at /ef also completes without premature dispatch
    calls.clear()
    app.composer.clear()
    _type(app, "/ef now")
    for _ in range(4):
        app._handle_composer_key(Key("left"))
    assert app.composer.completion == ("/effort",)
    app._handle_composer_key(Key("enter"))
    assert app.composer.value == "/effort now"
    assert app.composer.cursor == len("/effort")
    assert app.composer.completion == ()
    assert calls == []


def test_cursor_moving_outside_slash_token_closes_completion() -> None:
    app, _ = _app()
    _type(app, "hello /sh")
    assert app.composer.completion == ("/shout", "/show")
    # Move inside token keeps completion open
    app._handle_composer_key(Key("left"))
    assert app.composer.cursor == 8
    assert app.composer.completion == ("/session", "/shout", "/show")
    app._handle_composer_key(Key("left"))
    assert app.composer.cursor == 7
    assert app.composer.completion  # "/" still matches commands
    # Move before "/" (outside token) closes completion
    app._handle_composer_key(Key("left"))
    assert app.composer.cursor == 6
    assert app.composer.completion == ()
    # Move back right into token reopens completion
    app._handle_composer_key(Key("right"))
    assert app.composer.cursor == 7
    assert app.composer.completion


def test_direct_control_completion_and_cjk_plain_text_safe() -> None:
    app, _ = _app()
    app._handle_composer_key(Key("paste", text="/ef"))
    assert app.composer.completion == ("/effort",)
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "/effort"
    assert app.composer.completion == ()
    app.composer.clear()
    _type(app, "/effort ")
    assert app.composer.completion == ()
    app.composer.clear()
    _type(app, "\u65e5\u672c\u8a9e")
    assert app.composer.completion == ()
    assert app.composer.value == "\u65e5\u672c\u8a9e"


def test_live_catalog_refresh_updates_open_menu_and_submit_history_intact() -> None:
    app, _ = _app()
    _type(app, "/sh")
    assert app.composer.completion == ("/shout", "/show")
    cache_catalog(app, (CommandDescriptor(name="show", owner="core", description="show"),), "rev-2")
    assert app.composer.completion == ("/show",)
    app.composer.clear()
    prompts: list[str] = []
    app._dispatch_user_prompt = lambda prompt, *, images=(): prompts.append(prompt)
    _type(app, "hello")
    app._handle_composer_key(Key("enter"))
    assert prompts == ["hello"]
    app._handle_composer_key(Key("up"))
    assert app.composer.value == "hello"


def test_composer_popup_keys_use_arrows_and_unicode_mark() -> None:
    composer = Composer(styles=Styles(None), width=40)
    composer.set_text("/sh")
    composer.set_completion(("/shout", "/show"))
    composer.handle_key(Key("down"))
    assert composer.completion_index == 1
    composer.handle_key(Key("tab"))
    assert composer.value == "/show"
    assert composer.completion == ()
    composer.set_completion(("/shout", "/show"))
    rows = composer.completion_rows()
    assert rows[0].startswith(f"{symbol('rail')} {symbol('nav.cursor')} /shout")
    assert composer.handle_key(Key("escape")).action == ComposerAction.NONE
    assert composer.completion == ()


def test_root_groups_and_tab_enter_children_without_dispatch() -> None:
    app, _ = _app()
    _type(app, "/")
    assert {"/model", "/session"} <= set(app.composer.completion)
    assert "/tui" not in app.composer.completion
    assert "/show more" not in app.composer.completion
    app.composer.set_text("/show")
    app._sync_input_completion()
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "/show "
    assert app.composer.completion == ("/show more",)


def test_namespace_root_summary_and_subcommand_hint_come_from_catalog_paths() -> None:
    app, terminal = _app()
    cache_catalog(
        app,
        (
            CommandDescriptor(name="workflow.run", owner="workflows", description="Run", entry=SlashEntry(path=("workflow", "run"))),
            CommandDescriptor(name="workflow.status", owner="workflows", description="Status"),
        ),
        "rev-1",
    )
    _type(app, "/work")
    assert app.composer.completion == ("/workflow",)
    assert app.composer.completion_descriptions["/workflow"] == "Subcommands: run, status"
    assert "/workflow" in app.composer.completion_groups

    calls: list[tuple[str, Any, str]] = []
    app._invoke_async = lambda name, arguments, revision, **kwargs: calls.append((name, arguments, revision))
    terminal.committed.clear()
    app._dispatch_slash_command("/workflow")
    assert calls == []
    assert any("Unknown command: /workflow" in row for row in terminal.committed), terminal.committed
    assert any("/workflow subcommands: run, status" in row for row in terminal.committed), terminal.committed

    app.composer.set_text("/workflow")
    app._sync_input_completion()
    app._handle_composer_key(Key("enter"))
    assert app.composer.completion == ("/workflow run", "/workflow status")
    assert calls == []


def test_spaced_core_path_dispatches_canonical_id_without_dotted_alias(monkeypatch) -> None:
    app, terminal = _app()
    cache_catalog(
        app,
        (
            CommandDescriptor(name="reload", owner="core", description="Reload"),
            CommandDescriptor(name="plugin.reload", owner="plugin", description="Plugin Reload"),
        ),
        "rev-1",
    )
    calls: list[tuple[str, Any, str]] = []
    app._invoke_async = lambda name, arguments, revision, **kwargs: calls.append((name, arguments, revision))

    def invoke_reload(session_id, name, arguments=None, expected_revision=""):
        calls.append((name, arguments, expected_revision))
        return CommandResult(status="ok", data={"to_revision_id": expected_revision})

    monkeypatch.setattr(app.client, "invoke_command", invoke_reload)
    monkeypatch.setattr(app._streams, "refresh_health_async", lambda: None)
    app._dispatch_slash_command("/reload")
    _settle(app)
    assert calls == [("reload", {}, "rev-1")]

    app._dispatch_slash_command("/plugin   reload")
    assert calls == [("reload", {}, "rev-1"), ("plugin.reload", {}, "rev-1")]

    terminal.committed.clear()
    app._dispatch_slash_command("/plugin.reload")
    assert calls == [("reload", {}, "rev-1"), ("plugin.reload", {}, "rev-1")]
    assert any("Unknown command" in row for row in terminal.committed), terminal.committed


def test_required_arguments_open_revision_bound_form_without_invocation() -> None:
    from voidcode.tui.views import InteractiveForm

    app, _ = _app()
    descriptor = CommandDescriptor(
        name="goal.set",
        owner="goal",
        description="Create a goal",
        argument_schema={
            "type": "object",
            "properties": {"objective": {"type": "string"}, "token_budget": {"type": "integer"}},
            "required": ["objective"],
            "additionalProperties": False,
        },
    )
    cache_catalog(app, (descriptor,), "shown-revision")
    app._dispatch_catalog_command(descriptor, "")
    assert isinstance(app.active_overlay, InteractiveForm)
    assert app.active_overlay.revision_id == "shown-revision"
    assert app.active_overlay.action == "goal.set"
    assert [(field.name, field.required) for field in app.active_overlay.view.fields] == [("objective", True), ("token_budget", False)]
    assert app.active_overlay.values == {}
    assert app.active_overlay.handle_key(Key("ctrl+s")) is None
    assert app.active_overlay.validation_error
    app.active_overlay.handle_key(Key("paste", text="Ship the feature"))
    assert app.active_overlay.handle_key(Key("ctrl+s")) == OverlayActionSelected(action="goal.set", arguments={"objective": "Ship the feature"})
    app.active_overlay.handle_key(Key("tab"))
    app.active_overlay.handle_key(Key("paste", text="2000"))
    assert app.active_overlay.handle_key(Key("ctrl+s")) == OverlayActionSelected(
        action="goal.set",
        arguments={"objective": "Ship the feature", "token_budget": 2000},
    )


def test_completion_rows_distinguish_catalog_and_local_descriptions() -> None:
    app, _ = _app()
    _type(app, "/shou")
    assert any("/shout" in row and "shout" in row and "—" not in row for row in app.composer.completion_rows())
    app.composer.clear()
    _type(app, "/eff")
    assert any("/effort" in row and "[level|off] — Show or set the reasoning effort." in row for row in app.composer.completion_rows())


def test_live_command_presentation_mounts_under_its_revision_only() -> None:
    from voidcode.sdk.views import PluginViewDescriptor
    from voidcode.tui.views import InteractiveChoices

    app, _ = _app()
    view = PluginViewDescriptor(
        owner="subagents",
        name="test_view",
        title="Profiles",
        view_type="choices",
        data={"options": [{"id": "explore", "label": "Explore"}], "action": "test.show", "argument_name": "name"},
    )
    token = app._follower.begin_interaction()
    app.event_queue.put(CommandPresentationEvent(view=view, revision_id="rev-old", token=token))
    app._drain_events()
    assert app.active_overlay is None
    app.event_queue.put(CommandPresentationEvent(view=view, revision_id="rev-1", token=token))
    app._drain_events()
    assert isinstance(app.active_overlay, InteractiveChoices)
    assert app.active_overlay.revision_id == "rev-1"
    assert app.active_overlay.handle_key(Key("enter")) == OverlayActionSelected(action="test.show", arguments={"name": "explore"})


def test_history_receipt_renders_passive_presentation_without_opening_interaction() -> None:
    from voidcode.sdk.commands import CommandPresentation, CommandResult
    from voidcode.tui.formatting import command_result_rows as _command_result_rows

    result = CommandResult(
        status="ok",
        output="fallback",
        presentation=CommandPresentation(title="Profile", view_type="markdown", data={"content": "**Explore**\n\nRead the workspace."}),
    )
    text = "\n".join(_command_result_rows("test.show", result, Styles(None), 40))
    assert "Explore" in text and "Read the workspace." in text
    assert "**" not in text and "fallback" not in text


def test_prepared_input_uses_dynamic_options_without_invoking_until_submit() -> None:
    from threading import Event

    from voidcode.sdk.commands import CommandInputSnapshot, CommandPresentation, CommandResult
    from voidcode.tui.views import InteractiveForm

    called = Event()

    class Client(_StubClient):
        def __init__(self) -> None:
            super().__init__()
            self.invoked: list[tuple[str, Mapping[str, object], str]] = []

        def command_input(
            self,
            session_id: str,
            name: str,
            expected_revision: str,
            *,
            arguments: Mapping[str, object] | None = None,
        ) -> CommandInputSnapshot:
            assert (session_id, name, expected_revision) == ("s1", "test.input", "rev-1")
            return CommandInputSnapshot(
                revision_id="rev-1",
                presentation=CommandPresentation(
                    title="Select agent",
                    view_type="form",
                    data={
                        "action": "test.input",
                        "fields": [
                            {
                                "name": "name",
                                "label": "Agent",
                                "options": [{"id": "explore", "label": "Explore"}, {"id": "review", "label": "Review"}],
                            }
                        ],
                    },
                ),
            )

        def invoke_command(
            self,
            session_id: str,
            name: str,
            arguments: Mapping[str, object] | None = None,
            expected_revision: str = "",
        ) -> CommandResult:
            self.invoked.append((name, arguments or {}, expected_revision))
            called.set()
            return CommandResult(status="ok")

    app, _ = _app()
    app.client = client = Client()
    descriptor = CommandDescriptor(name="test.input", owner="subagents", description="Inspect", has_input=True)
    app._dispatch_catalog_command(descriptor, "")
    frame = app.event_queue.get(timeout=2)
    assert client.invoked == []
    app.event_queue.put(frame)
    app._drain_events()
    assert isinstance(app.active_overlay, InteractiveForm)
    app._handle_overlay_key(Key("right"))
    app._handle_overlay_key(Key("right"))
    app._handle_overlay_key(Key("ctrl+s"))
    assert called.wait(timeout=2)
    assert client.invoked == [("test.input", {"name": "review"}, "rev-1")]


def test_natural_multi_field_arguments_preserve_text_and_explicit_json() -> None:
    app, terminal = _app()
    calls = []
    app._invoke_async = lambda name, arguments, revision, **kwargs: calls.append((name, arguments))
    descriptor = CommandDescriptor(
        name="goal.set",
        owner="goal",
        description="Set",
        entry=SlashEntry(argument="objective"),
        argument_schema={
            "type": "object",
            "properties": {"objective": {"type": "string"}, "token_budget": {"type": "integer"}},
            "required": ["objective"],
        },
    )
    app._dispatch_catalog_command(descriptor, "Ship it")
    app._dispatch_catalog_command(descriptor, '{"objective":"With budget","token_budget":2000}')
    assert calls == [("goal.set", {"objective": "Ship it"}), ("goal.set", {"objective": "With budget", "token_budget": 2000})]

    unbound = CommandDescriptor(
        name="goal.raw",
        owner="goal",
        description="Raw",
        argument_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    )
    app._dispatch_catalog_command(unbound, "Do not guess")
    assert len(calls) == 2
    assert any("valid JSON" in row for row in terminal.committed)


def test_invalid_natural_integer_and_json_arguments_do_not_consume_draft() -> None:
    app, terminal = _app()
    descriptor = CommandDescriptor(
        name="count",
        owner="example",
        description="Set a count",
        entry=SlashEntry(path=("count",), argument="number"),
        argument_schema={"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]},
    )
    cache_catalog(app, (descriptor,), "rev-1")
    calls = []
    app._invoke_async = lambda name, arguments, revision, **kwargs: calls.append((name, arguments))
    rejected_drafts = (
        "/count ²",
        "/count " + "9" * 4301,
        '/count {"number":' + "9" * 4301 + "}",
        '/count {"number":NaN}',
        '/count {"number":1e309}',
        '/count {"number":' + "[" * 2000 + "0" + "]" * 2000 + "}",
    )
    for draft in rejected_drafts:
        app.composer.set_text(draft)
        app._handle_input_bytes(b"\r")
        assert app.composer.value == draft
        assert not calls
    assert sum("draft kept" in row for row in terminal.committed) == len(rejected_drafts)
    app.composer.set_text("/count 12")
    app._handle_input_bytes(b"\r")
    assert calls == [("count", {"number": 12})]
    assert not app.composer.value


def test_commands_without_slash_entry_are_not_discoverable_or_routable() -> None:
    app, terminal = _app()
    cache_catalog(
        app,
        (CommandDescriptor(name="internal.only", owner="plugin", description="Helper", entry=None),),
        "rev-1",
    )
    _type(app, "/")
    assert "/internal" not in app.composer.completion
    calls = []
    app._invoke_async = lambda name, arguments, revision, **kwargs: calls.append(name)
    app._dispatch_slash_command("/internal only")
    assert calls == []
    assert any("Unknown command" in row for row in terminal.committed)


def test_typing_at_opens_workspace_path_suggestions() -> None:
    app, _ = _app()
    _type_path(app, "@")
    assert app.composer.completion
    assert "src/" in app.composer.completion
    assert "README.md" in app.composer.completion
    assert app.composer.completion_descriptions.get("src/") == "directory"
    assert app.composer.completion_descriptions.get("README.md") == "file"

    app.composer.set_text("")
    _type_path(app, "@sr")
    assert app.composer.completion == ("src/",)


def test_tab_file_completes_with_trailing_space_no_dispatch() -> None:
    app, _ = _app()
    dispatched: list[str] = []
    app._dispatch_user_prompt = lambda prompt, *, images=(): dispatched.append(prompt)
    _type_path(app, "@README.md")
    assert app.composer.completion == ("README.md",)
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "README.md "
    assert dispatched == []


def test_midsentence_at_path_replacement_preserves_surrounding_text() -> None:
    app, _ = _app()
    _type(app, "check @sr now")
    for _ in range(len(" now")):
        app._handle_composer_key(Key("left"))
    _settle(app)
    assert app.composer.completion == ("src/",)
    app._handle_composer_key(Key("tab"))
    assert app.composer.value == "check src/ now"


def test_accepting_path_with_enter_or_tab_does_not_submit_prompt() -> None:
    app, _ = _app()
    dispatched: list[str] = []
    app._dispatch_user_prompt = lambda prompt, *, images=(): dispatched.append(prompt)
    _type_path(app, "@sr")
    app._handle_composer_key(Key("enter"))
    _settle(app)
    assert app.composer.value == "src/"
    assert dispatched == []
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert "src/voidcode/" in app.composer.value
    assert dispatched == []


def test_recursive_glob_segment_completes_nested_paths(tmp_path: Path) -> None:
    (tmp_path / "src" / "deep").mkdir(parents=True)
    (tmp_path / "src" / "deep" / "main.py").write_text("x", encoding="utf-8")
    (tmp_path / "src" / "utils.py").write_text("x", encoding="utf-8")
    (tmp_path / "src" / ".secret").write_text("x", encoding="utf-8")
    (tmp_path / "src" / "node_modules").mkdir()
    (tmp_path / "src" / "node_modules" / "pkg.js").write_text("x", encoding="utf-8")
    (tmp_path / "src" / "ignored.py").write_text("x", encoding="utf-8")
    (tmp_path / "src" / "generated").mkdir()
    (tmp_path / "src" / "generated" / "out.py").write_text("x", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("src/ignored.py\nsrc/generated/\n", encoding="utf-8")
    (tmp_path / "src" / "Ärger.md").write_text("x", encoding="utf-8")

    app, _ = _app(tmp_path)
    _type_path(app, "@src/**")
    assert app.composer.completion == ("src/deep/", "src/deep/main.py", "src/utils.py", "src/Ärger.md")
    assert not any(".secret" in candidate or "node_modules" in candidate for candidate in app.composer.completion)
    assert not any("ignored.py" in candidate or "generated" in candidate for candidate in app.composer.completion)

    app.composer.set_text("")
    _type_path(app, "@src/**/ma")
    assert app.composer.completion == ("src/deep/main.py",)

    app.composer.set_text("")
    _type_path(app, "@src/**/är")
    assert app.composer.completion == ("src/Ärger.md",)


def test_recursive_glob_acceptance_replaces_the_whole_token(tmp_path: Path) -> None:
    (tmp_path / "src" / "deep").mkdir(parents=True)
    (tmp_path / "src" / "deep" / "main.py").write_text("x", encoding="utf-8")
    app, _ = _app(tmp_path)
    dispatched: list[str] = []
    app._dispatch_user_prompt = lambda prompt, *, images=(): dispatched.append(prompt)
    _type(app, "check @src/**/ma now")
    for _ in range(len(" now")):
        app._handle_composer_key(Key("left"))
    _settle(app)
    assert app.composer.completion == ("src/deep/main.py",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "check src/deep/main.py  now"
    assert dispatched == []


def test_fuzzy_fallback_only_runs_when_prefix_has_no_match(tmp_path: Path) -> None:
    (tmp_path / "rm.md").write_text("x", encoding="utf-8")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    app, _ = _app(tmp_path)

    _type_path(app, "@rm")
    assert app.composer.completion == ("rm.md",)

    app.composer.set_text("")
    _type_path(app, "@rMe")
    assert app.composer.completion == ("README.md",)


def test_recursive_completion_respects_the_result_limit(tmp_path: Path) -> None:
    (tmp_path / "many").mkdir()
    for index in range(60):
        (tmp_path / "many" / f"file-{index:02d}.txt").write_text("x", encoding="utf-8")
    app, _ = _app(tmp_path)
    _type_path(app, "@many/**")
    assert len(app.composer.completion) == 50


def test_inspectors_visible_in_slash_completion_and_palette(tmp_path: Path) -> None:
    from voidcode.tui.palette_editor import open_palette
    from voidcode.tui.views import InteractivePalette

    app, _ = _app(tmp_path)
    _type(app, "/")
    for inspector in ("/hotkeys", "/permissions", "/views"):
        assert inspector in app.composer.completion
    assert "/state-gc" not in app.composer.completion

    open_palette(app)
    assert isinstance(app.active_overlay, InteractivePalette)
    palette_labels = {entry.label for entry in app.active_overlay.entries}
    for inspector in ("/hotkeys", "/permissions", "/views"):
        assert inspector in palette_labels
    assert "/state-gc" not in palette_labels


def test_multi_argument_completion_for_export_edit_thinking_and_sessions(tmp_path: Path) -> None:
    from voidcode.sdk._session_row import SessionRow

    (tmp_path / "notes.md").write_text("hi", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "out.jsonl").write_text("{}", encoding="utf-8")

    class _SessionStubClient(_StubClient):
        def list_sessions(self, limit: int = 100, *, include_archived: bool = False) -> list[SessionRow]:
            del limit
            rows = [
                SessionRow(
                    session_id="active-alpha",
                    workspace=str(self.workspace_path),
                    status="completed",
                    active_revision_id="rev-1",
                    run_id=None,
                    turn=2,
                    last_event_sequence=4,
                    summary="fix login bug",
                ),
            ]
            if include_archived:
                rows.append(
                    SessionRow(
                        session_id="archived-beta",
                        workspace=str(self.workspace_path),
                        status="completed",
                        active_revision_id="rev-1",
                        run_id=None,
                        turn=1,
                        last_event_sequence=2,
                        summary="old draft",
                        archived_at=123456,
                    )
                )
            return rows

    terminal = _StubTerminal()
    client = _SessionStubClient(tmp_path)
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    shown = client.command_catalog()
    cache_catalog(app, shown.commands, shown.revision_id)

    # /export md <path> completes workspace paths (directories first) and replaces only the 2nd argument.
    _type_path(app, "/export md ")
    assert app.composer.completion == ("sub/", "notes.md")
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "/export md sub/"

    # /export md sub/<prefix> keeps the prefix and drills into sub/.
    app.composer.set_text("")
    _type_path(app, "/export md sub/o")
    assert app.composer.completion == ("sub/out.jsonl",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "/export md sub/out.jsonl "

    # /edit <path> completes workspace paths at argument position 1.
    app.composer.set_text("")
    _type_path(app, "/edit no")
    assert app.composer.completion == ("notes.md",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "/edit notes.md "

    # /session archive <id> offers only active root sessions.
    app.composer.set_text("")
    _type_path(app, "/session archive ")
    assert app.composer.completion == ("active-alpha",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "/session archive active-alpha "

    # /session unarchive <id> and prune-plan <id> offer only archived sessions.
    app.composer.set_text("")
    _type_path(app, "/session unarchive ")
    assert app.composer.completion == ("archived-beta",)
    app.composer.set_text("")
    _type_path(app, "/session prune-plan ar")
    assert app.composer.completion == ("archived-beta",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "/session prune-plan archived-beta "

    # /thinking offers on/off/toggle.
    app.composer.set_text("")
    _type(app, "/thinking ")
    assert app.composer.completion == ("on", "off", "toggle")


def test_plugin_slash_command_json_key_completion() -> None:
    terminal = _StubTerminal()
    client = _StubClient()
    descriptor = CommandDescriptor(
        name="demo.run",
        owner="demo",
        description="Run demo command.",
        effects=("read",),
        argument_schema={
            "type": "object",
            "required": ["target"],
            "properties": {
                "notes": {"type": "string", "description": "Optional notes"},
                "target": {"type": "string", "description": "Target name"},
                "retries": {"type": ["integer", "null"], "description": "Retry count"},
            },
            "additionalProperties": False,
        },
        entry=SlashEntry(("demo", "run")),
    )
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    cache_catalog(app, (descriptor,), "rev-json")

    _type(app, "/demo run {")
    assert app.composer.completion == ("target", "notes", "retries")
    assert app.composer.completion_descriptions["target"] == "required, string — Target name"
    assert app.composer.completion_descriptions["notes"] == "optional, string — Optional notes"
    assert app.composer.completion_descriptions["retries"] == "optional, integer | null — Retry count"
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == '/demo run {"target": '
    assert app.composer.completion == ()

    # After finishing the first field value, used keys are excluded and prefix filtering works.
    app.composer.set_text("")
    _type(app, '/demo run {"target": "a{b}", "n')
    assert app.composer.completion == ("notes",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == '/demo run {"target": "a{b}", "notes": '

    # Nested arrays/objects do not break top-level key tracking; closed objects clear popup.
    app.composer.set_text("")
    _type(app, '/demo run {"target": "x", "retries": [1, 2], ')
    assert app.composer.completion == ("notes",)
    app.composer.set_text("")
    _type(app, '/demo run {"target": "x"}')
    assert app.composer.completion == ()

    # Value position never offers key names.
    app.composer.set_text("")
    _type(app, '/demo run {"target": ')
    assert app.composer.completion == ()

    # Bare unquoted prefix replaces cleanly with a quoted JSON key.
    app.composer.set_text("")
    _type(app, "/demo run {re")
    assert app.composer.completion == ("retries",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == '/demo run {"retries": '


def test_quoted_workspace_reference_and_edit_argument_keep_exact_path(tmp_path: Path) -> None:
    directory = tmp_path / "space folder"
    directory.mkdir()
    (directory / 'leaf "quoted".txt').write_text("fixture", encoding="utf-8")
    app, _ = _app(tmp_path)
    _type_path(app, '@"space folder/leaf')
    assert app.composer.completion == ('space folder/leaf "quoted".txt',)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    expected = r'"space folder/leaf \"quoted\".txt" '
    assert app.composer.value == expected

    opened: list[str] = []
    app._sessions.edit_in_external_editor = lambda target="": opened.append(target)
    app.composer.set_text("")
    _type_path(app, "/edit space")
    assert app.composer.completion == ("space folder/",)
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == '/edit "space folder/"'
    assert app.composer.cursor == len(app.composer.value) - 1
    _type_path(app, "leaf")
    app._handle_composer_key(Key("tab"))
    _settle(app)
    assert app.composer.value == "/edit " + expected
    assert app._dispatch_slash_command(app.composer.value)
    assert opened == ['space folder/leaf "quoted".txt']
    assert app._dispatch_slash_command("/edit space folder/leaf.txt")
    assert opened[-1] == "space folder/leaf.txt"


def test_path_label_elision_is_display_only_and_does_not_affect_other_candidates() -> None:
    composer = Composer(styles=Styles(None), width=30)
    prefix = "long_directory_" * 3
    first = prefix + "/A👩‍💻.py"
    second = prefix + "/B你好.py"
    unrelated = prefix + "/unrelated"
    composer.set_completion((first, second, unrelated), path_candidates=(first, second))
    rows = composer.completion_rows()
    assert all(visible_width(row) <= 30 for row in rows)
    assert "…" in rows[0] and "A👩‍💻.py" in rows[0]
    assert "…" in rows[1] and "B你好.py" in rows[1]
    assert "…" not in rows[2]
    composer.handle_key(Key("down"))
    composer.handle_key(Key("tab"))
    assert composer.value == second
    composer.set_completion((first,))
    assert "…" not in composer.completion_rows()[0]  # stale path classification is cleared
