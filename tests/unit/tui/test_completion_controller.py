"""Slash/path completion controller: narrow API, selection, staleness, replacements."""

from __future__ import annotations

import queue
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from tests.fixtures.tui_stubs import StubClient
from voidcode.capabilities.files.path_queries import PathCompletionEntry, PathCompletionResult
from voidcode.sdk.commands import CommandDescriptor
from voidcode.tui.completion import CompletionController
from voidcode.tui.composer import Composer, ComposerAction
from voidcode.tui.input_catalog import InputCatalog
from voidcode.tui.keys import Key
from voidcode.tui.path_text import CompletionReplacement
from voidcode.tui.shell_completion import shell_path_replacement, shell_path_token
from voidcode.tui.styles import Styles
from voidcode.tui.work import WorkGroup

COMMANDS = (
    CommandDescriptor(name="show", owner="core", description="Show data"),
    CommandDescriptor(name="show.more", owner="core", description="Show more"),
    CommandDescriptor(name="shout", owner="core", description="Shout"),
)
CATALOG = InputCatalog(COMMANDS, revision="rev-1")
EMPTY_CATALOG = InputCatalog()


class _Client(StubClient):
    def complete_paths(self, session_id: str, request: Mapping[str, object]) -> Mapping[str, Any]:
        return PathCompletionResult(
            query=str(request["query"]),
            entries=(PathCompletionEntry(path="src/a.py", kind="file"), PathCompletionEntry(path="src/dir/", kind="directory")),
            truncated=False,
        ).as_payload()


def _controller(monkeypatch: Any | None = None) -> tuple[CompletionController, Composer, queue.Queue[Any]]:
    composer = Composer(styles=Styles(None), width=100)
    work = WorkGroup()
    events: queue.Queue[Any] = queue.Queue()
    controller = CompletionController(composer=composer, styles=Styles(None), work=work, event_queue=events, client=_Client())
    if monkeypatch is not None:
        monkeypatch.setattr(work, "submit", lambda _name, target: target())
    return controller, composer, events


def _sync(controller: CompletionController, ensure: Any, *, dismissed: bool = False) -> None:
    controller.sync(
        dismissed=dismissed,
        catalog=CATALOG,
        ensure_catalog=ensure,
        session_id="s1",
        generation=0,
    )


def _catalog_present() -> InputCatalog:
    raise AssertionError("a present catalog must not be re-ensured")


def test_slash_completion_filters_hides_hidden_and_preserves_selection(monkeypatch: Any) -> None:
    controller, composer, _events = _controller(monkeypatch)
    composer.set_text("/sh")
    _sync(controller, _catalog_present)
    assert composer.completion == ("/shout", "/show")
    assert "/hidden" not in composer.completion

    composer.handle_key(Key("down"))
    assert composer.completion_index == 1
    _sync(controller, _catalog_present)
    assert composer.completion == ("/shout", "/show")
    assert composer.completion_index == 1

    composer.set_text("/show")
    _sync(controller, _catalog_present)
    assert composer.completion == ("/show",)
    composer.handle_key(Key("tab"))
    assert composer.value == "/show"
    composer.set_text("/show ")
    _sync(controller, _catalog_present)
    assert composer.completion == ("/show more",)


def test_builtin_tui_controls_complete_even_without_an_available_catalog(monkeypatch: Any) -> None:
    controller, composer, _events = _controller(monkeypatch)
    ensured: list[str] = []

    def ensure() -> InputCatalog:
        ensured.append("ensure")
        return EMPTY_CATALOG

    composer.set_text("/eff")
    controller.sync(
        catalog=EMPTY_CATALOG,
        ensure_catalog=ensure,
        session_id="s1",
        generation=0,
    )
    assert ensured == ["ensure"]
    assert composer.completion == ("/effort",)


def test_catalog_ensure_runs_only_when_a_slash_token_exists(monkeypatch: Any) -> None:
    controller, composer, _events = _controller(monkeypatch)
    ensured: list[str] = []

    def ensure() -> InputCatalog:
        ensured.append("ensure")
        return EMPTY_CATALOG

    composer.set_text("hello")
    controller.sync(catalog=EMPTY_CATALOG, ensure_catalog=ensure, session_id="s1", generation=0)
    assert ensured == []

    composer.set_text("/")
    controller.sync(catalog=EMPTY_CATALOG, ensure_catalog=ensure, session_id="s1", generation=0)
    assert ensured == ["ensure"]
    assert composer.completion == (
        "/copy",
        "/edit",
        "/effort",
        "/export",
        "/hotkeys",
        "/login",
        "/model",
        "/new",
        "/output",
        "/palette",
        "/permissions",
        "/quit",
        "/rewind",
        "/session",
        "/theme",
        "/thinking",
        "/trace",
        "/usage",
        "/views",
    )


def test_dismissed_popup_clears_without_touching_the_draft(monkeypatch: Any) -> None:
    controller, composer, _events = _controller(monkeypatch)
    composer.set_text("/eff")
    _sync(controller, _catalog_present)
    assert composer.completion

    _sync(controller, _catalog_present, dismissed=True)
    assert composer.completion == ()
    assert composer.value == "/eff"
    assert composer.completion_descriptions == {}


def test_path_reply_renders_candidates_and_replacements_only_for_the_live_draft(monkeypatch: Any) -> None:
    controller, composer, events = _controller(monkeypatch)
    composer.set_text("@s")
    _sync(controller, _catalog_present)
    frame = events.get_nowait()
    controller.apply(frame, [], catalog_revision="rev-1", session_id="s1", generation=0)

    assert composer.completion == ("src/a.py", "src/dir/")
    assert composer.completion_range == (0, 2)
    assert controller.path_replacement("src/a.py") == CompletionReplacement("src/a.py ")
    assert controller.path_replacement("src/dir/") == CompletionReplacement("src/dir/")

    _sync(controller, _catalog_present)
    controller.apply(frame, [], catalog_revision="rev-1", session_id="s1", generation=0)
    assert composer.completion == ()
    composer.set_text("@new")
    controller.apply(events.get_nowait(), [], catalog_revision="rev-1", session_id="s1", generation=0)
    assert composer.value == "@new"
    assert composer.completion == ()


def test_shell_completion_quotes_literal_relative_final_paths() -> None:
    draft = "!cat shell"
    token, reason = shell_path_token(draft, len(draft), "!", "posix")
    assert reason is None
    assert token is not None
    assert (token.start, token.end, token.query) == (5, len(draft), "shell")
    assert shell_path_replacement(token, "shell completion.txt", "file") == "'shell completion.txt' "

    quoted = "!cat 'shell'"
    token, reason = shell_path_token(quoted, len(quoted), "!", "posix")
    assert reason is None
    assert token is not None
    assert token.query == "shell"
    assert shell_path_replacement(token, "shell completion.txt", "file") == "'shell completion.txt' "

    explicit_relative = "!cat ./shell"
    token, reason = shell_path_token(explicit_relative, len(explicit_relative), "!", "posix")
    assert reason is None
    assert token is not None
    assert token.query == "shell"
    assert shell_path_replacement(token, "-option", "file") == "./-option "


def test_shell_completion_refuses_ambiguous_and_non_posix_contexts() -> None:
    unsafe = "!cat shell; echo not-a-completion"
    token, reason = shell_path_token(unsafe, len(unsafe), "!", "posix")
    assert token is None
    assert reason is not None

    draft = "!cat shell"
    token, reason = shell_path_token(draft, len(draft), "!", "cmd")
    assert token is None
    assert reason == "cmd path completion is unsupported"


def test_empty_and_truncated_path_feedback_is_ephemeral_and_epoch_bound(monkeypatch: Any) -> None:
    controller, composer, events = _controller(monkeypatch)
    committed: list[str] = []

    def apply(frame: Any) -> None:
        controller.apply(frame, committed, catalog_revision="rev-1", session_id="s1", generation=0)

    composer.set_text("@missing")
    _sync(controller, _catalog_present)
    missing = replace(events.get_nowait(), result=PathCompletionResult("missing", (), False))
    apply(missing)
    assert not composer.completion
    assert "@**/name" in composer.completion_notice
    assert "No paths" in "".join(composer.completion_rows())
    assert composer.handle_key(Key("escape")).action == ComposerAction.NONE
    assert composer.value == "@missing" and not composer.completion_notice
    _sync(controller, _catalog_present, dismissed=True)
    apply(missing)
    assert not composer.completion_notice

    composer.set_text("@many")
    _sync(controller, _catalog_present)
    truncated = replace(
        events.get_nowait(),
        result=PathCompletionResult("many", (PathCompletionEntry("many-a.txt", "file"), PathCompletionEntry("many-b.txt", "file")), True),
    )
    apply(truncated)
    assert composer.completion_notice == "2 paths returned · refine search"
    assert len(composer.completion_rows(max_rows=2)) == 2
    composer.handle_key(Key("down"))
    assert composer.completion_notice == "2 paths returned · refine search"

    _sync(controller, _catalog_present)
    stale = replace(events.get_nowait(), result=PathCompletionResult("many", (), True))
    composer.set_text("@new")
    _sync(controller, _catalog_present)
    apply(stale)
    assert not composer.completion_notice
    apply(events.get_nowait())
    assert not composer.completion_notice
    assert committed == []


def test_literal_absolute_path_does_not_issue_workspace_query(monkeypatch: Any) -> None:
    controller, composer, events = _controller(monkeypatch)
    for draft in (
        "/export md /report",
        '/export md "/space folder',
        "/export md ~/report",
        '/edit "/report',
        "/edit ~someone/path",
        "inspect /report_folder/le",
        'inspect "~/report_folder/le',
    ):
        composer.set_text(draft)
        _sync(controller, _catalog_present)
        assert events.empty() and composer.completion == ()
        assert composer.completion_notice == "Workspace paths only · type full path"
        composer.handle_key(Key("tab"))
        assert composer.value == draft
    # Explicit @ workspace roots still query, but a reply cannot replace a
    # newer absolute literal draft.
    composer.set_text("@/src")
    _sync(controller, _catalog_present)
    frame = events.get_nowait()
    composer.set_text("/export md /literal")
    _sync(controller, _catalog_present)
    controller.apply(frame, [], catalog_revision="rev-1", session_id="s1", generation=0)
    assert composer.completion == () and composer.completion_notice == "Workspace paths only · type full path"

    composer.set_text("/export md src")
    _sync(controller, _catalog_present)
    controller.apply(events.get_nowait(), [], catalog_revision="rev-1", session_id="s1", generation=0)
    assert composer.completion == ("src/a.py", "src/dir/")
