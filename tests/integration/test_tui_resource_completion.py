"""End-to-end ``@local://``, ``@artifact://``, and ``@skill://`` completion and async preview."""

from __future__ import annotations

import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import uvicorn

from tests.fixtures.tui_stubs import StubTerminal
from voidcode.bootstrap import bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.storage.store import EventDraft, SessionStatus
from voidcode.sdk.resources import ResourcePreview
from voidcode.transport.http import create_core_app
from voidcode.tui.client import CoreRpcClient
from voidcode.tui.completion import CompletionController
from voidcode.tui.composer import Composer
from voidcode.tui.events import AbortToken, ResourcePreviewEvent
from voidcode.tui.keys import Key
from voidcode.tui.local_client import CoreLocalClient
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp
from voidcode.tui.work import WorkGroup

if TYPE_CHECKING:
    from voidcode.core.engine import Core
    from voidcode.tui.region import TuiFrame

TOKEN = "resource-test-secret"


class _Terminal(StubTerminal):
    def __init__(self) -> None:
        super().__init__(width=120, height=30)

    def paint_frame(self, frame: TuiFrame) -> None:
        return None


def _plain(rows: list[str] | tuple[str, ...]) -> str:
    return "\n".join(re.sub(r"\x1b\[[0-9;]*m", "", row) for row in rows)


def _type(app: CoreTuiApp, text: str) -> None:
    for char in text:
        app._handle_composer_key(Key(char, text=char))


def _settle(app: CoreTuiApp, predicate: Callable[[], bool], *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(
        f"completion did not settle; draft={app.composer.value!r} completion={app.composer.completion!r} preview={app.composer.completion_preview!r}"
    )


def _write_config(workspace: Path, *, files: bool = True, skills: bool = True) -> None:
    plugins: dict[str, object] = {name: {"enabled": (name == "files" and files) or (name == "skills" and skills)} for name in bundled_sources()}
    if skills:
        plugins["skills"] = {"enabled": True, "config": {"enabled": True}}
    (workspace / "voidcode.toml").write_text(dumps_toml({"schema_version": 1, "plugins": plugins}), encoding="utf-8")


def _write_skill(workspace: Path, name: str, description: str, body: str) -> None:
    skill_dir = workspace / ".voidcode" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n", encoding="utf-8")


def _commit_artifact_ref(core: Core, session_id: str, data: bytes, media_type: str) -> str:
    spill_id, spill = core._artifacts.start_spill(media_type, owner="test")
    spill.append(data)
    digest, _size, _mt = core._artifacts.finish(spill_id)
    core.store.commit_staged(
        session_id,
        run_id="run-art",
        revision_id=core.revision_id,
        events=(EventDraft(EventType.TOOL_COMPLETED, "core", "core", {"result": {"uri": f"artifact://{digest}"}}),),
        status=SessionStatus.COMPLETED,
    )
    return digest


def _seed_local_file(core: Core, session_id: str, relative: str, content: str) -> None:
    local_root = core.state_dir / "local" / session_id
    path = local_root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_local_skill_and_artifact_completion_with_async_preview_and_session_isolation(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_config(workspace, files=True, skills=True)
    _write_skill(workspace, "deploy", "Deploy the service safely.", "Run smoke checks first.\x1b[31m")

    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session_a = core.create_session().session_id
        session_b = core.create_session().session_id
        _seed_local_file(core, session_a, "plans/01-auth.md", "# Auth Plan\nRotate tokens weekly.\n")
        _seed_local_file(core, session_a, "notes.txt", "scratch memo\n")
        text_sha = _commit_artifact_ref(core, session_a, b"first line\nsecond line\n", "text/plain")
        png_sha = _commit_artifact_ref(core, session_a, b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "image/png")
        other_sha = _commit_artifact_ref(core, session_b, b"secret from session b", "text/plain")

        client = CoreLocalClient(core, workspace=workspace)
        terminal = _Terminal()
        app = CoreTuiApp(client, session_id=session_a, terminal=terminal)

        # 1. Typing @local: offers scheme root, Tab expands to local:// and lists entries with lazy preview.
        _type(app, "@local:")
        assert app.composer.completion == ("local://",)
        app._handle_composer_key(Key("tab"))
        assert app.composer.value == "local://"
        _settle(app, lambda: app.composer.completion == ("local://notes.txt", "local://plans/01-auth.md"))
        _settle(app, lambda: "scratch memo" in app.composer.completion_preview)
        popup_rows = app.composer.completion_rows(max_rows=6)
        assert len(popup_rows) <= 6
        assert "scratch memo" in _plain(popup_rows)

        # Moving Down loads preview for the second candidate; moving Up reuses cached preview.
        app._handle_composer_key(Key("down"))
        _settle(app, lambda: "Rotate tokens weekly." in app.composer.completion_preview)
        app._handle_composer_key(Key("up"))
        assert "scratch memo" in app.composer.completion_preview

        # Accepting replaces the URI cleanly with a trailing space.
        app._handle_composer_key(Key("tab"))
        assert app.composer.value == "local://notes.txt "

        # 2. Skill fuzzy match + description label + sanitized preview (no raw ANSI).
        app.composer.set_text("")
        _type(app, "@skill://dpy")
        _settle(app, lambda: app.composer.completion == ("skill://deploy",))
        assert "Deploy the service safely." in app.composer.completion_descriptions["skill://deploy"]
        _settle(app, lambda: "Run smoke checks first." in app.composer.completion_preview)
        skill_popup = app.composer.completion_rows(max_rows=6)
        assert "\x1b[31m" not in skill_popup[-1]
        assert "Run smoke checks first." in _plain(skill_popup)

        # 3. Artifact completion is newest-first, session-isolated, and skips binary excerpts.
        app.composer.set_text("")
        _type(app, "@artifact://")
        _settle(app, lambda: app.composer.completion == (f"artifact://{png_sha}", f"artifact://{text_sha}"))
        assert f"artifact://{other_sha}" not in app.composer.completion
        _settle(app, lambda: "image/png" in app.composer.completion_preview and "Loading" not in app.composer.completion_preview)
        app._handle_composer_key(Key("down"))
        _settle(app, lambda: "first line second line" in app.composer.completion_preview)
        assert core.preview_resource(session_a, f"artifact://{other_sha}") is None


def test_disabled_files_plugin_reports_local_and_artifact_unavailable(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _write_config(workspace, files=False, skills=True)
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session_id = core.create_session().session_id
        _seed_local_file(core, session_id, "notes.txt", "should not leak\n")
        client = CoreLocalClient(core, workspace=workspace)
        terminal = _Terminal()
        app = CoreTuiApp(client, session_id=session_id, terminal=terminal)

        _type(app, "@local://")
        _settle(app, lambda: "@resource completion unavailable" in _plain(terminal.committed))
        assert app.composer.completion == ()
        assert "should not leak" not in _plain(terminal.committed)


@pytest.fixture
def remote_resources(tmp_path: Path) -> Iterator[tuple[str, Path, Path]]:
    workspace = tmp_path / "remote-workspace"
    state_dir = tmp_path / "remote-state"
    workspace.mkdir()
    _write_config(workspace, files=True, skills=True)
    _write_skill(workspace, "review-guide", "Remote review checklist.", "Verify invariants before merging.")
    app = create_core_app(workspace=workspace, state_dir=state_dir, bearer_token=TOKEN)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    worker = threading.Thread(target=server.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}", workspace, state_dir
    finally:
        server.should_exit = True
        worker.join(timeout=15)
        assert not worker.is_alive()


def test_remote_rpc_resource_completion_and_preview(remote_resources: tuple[str, Path, Path]) -> None:
    base, _workspace, state_dir = remote_resources
    with CoreRpcClient(base, token=TOKEN) as client:
        session_id = client.create_session().session_id
        local_file = state_dir / "local" / session_id / "draft.md"
        local_file.parent.mkdir(parents=True, exist_ok=True)
        local_file.write_text("remote draft body\n", encoding="utf-8")

        terminal = _Terminal()
        app = CoreTuiApp(client, session_id=session_id, terminal=terminal)

        _type(app, "@skill://rev")
        _settle(app, lambda: app.composer.completion == ("skill://review-guide",))
        _settle(app, lambda: "Verify invariants before merging." in app.composer.completion_preview)

        app.composer.set_text("")
        _type(app, "@local://dr")
        _settle(app, lambda: app.composer.completion == ("local://draft.md",))
        _settle(app, lambda: "remote draft body" in app.composer.completion_preview)


def test_stale_preview_reply_is_ignored() -> None:
    import queue

    from tests.fixtures.tui_stubs import StubClient

    class _NoopClient(StubClient):
        def preview_resource(self, session_id: str, uri: str) -> Mapping[str, object] | None:
            _ = (session_id, uri)
            return None

    composer = Composer(styles=Styles(None), width=80)
    work = WorkGroup()
    events_q: queue.Queue[object] = queue.Queue()
    controller = CompletionController(
        composer=composer,
        styles=Styles(None),
        work=work,
        event_queue=events_q,  # type: ignore[arg-type]
        client=_NoopClient(),
    )
    composer.set_completion(("local://a.txt", "local://b.txt"), index=0, target_range=(0, 8))
    controller.sync_preview(session_id="s1", generation=1)
    assert "local://a.txt" in composer.completion_preview
    stale_frame = ResourcePreviewEvent(
        token=AbortToken(),
        request_id=999,
        uri="local://a.txt",
        preview=ResourcePreview(uri="local://a.txt", summary="stale", excerpt="should not appear"),
        session_id="s1",
        generation=1,
    )
    controller.apply_preview(stale_frame, session_id="s1", generation=1)
    assert "should not appear" not in composer.completion_preview
    controller.cancel()
