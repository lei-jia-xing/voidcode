"""Composer image ingress: path, clipboard, queue, rendering, and limits."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.tui_stubs import StubClient, StubTerminal
from voidcode.config import parse_config
from voidcode.sdk import QueuedAdmission
from voidcode.sdk._client_protocol import ClientCapabilities
from voidcode.sdk._client_run_models import (
    FollowupWithdrawReceipt,
    QueuedFollowup,
    RunResult,
    RunSpec,
)
from voidcode.sdk.commands import CommandCatalog
from voidcode.sdk.provider import ImageAttachment, ProviderMessage
from voidcode.tui import events, rendering
from voidcode.tui.attachments import (
    MAX_IMAGE_BYTES,
    MAX_PENDING_IMAGES,
    AttachmentError,
    PendingAttachments,
    PendingImage,
)
from voidcode.tui.clipboard_image import ClipboardImageUnavailable, _Backend, read_clipboard_image
from voidcode.tui.keys import Key
from voidcode.tui.styles import Styles
from voidcode.tui.terminal_app import CoreTuiApp

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII=")
_JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body"


def _Terminal() -> StubTerminal:
    return StubTerminal(record_objects=True)


class _Client(StubClient):
    capabilities = ClientCapabilities()

    def __init__(self, *, run_result: RunResult | None = None) -> None:
        super().__init__()
        self.runs: list[RunSpec] = []
        self.run_result = run_result

    def command_catalog(self) -> CommandCatalog:
        return CommandCatalog(revision_id="rev-1", commands=())

    def run(self, session_id: str, spec: RunSpec) -> RunResult:
        self.runs.append(spec)
        return self.run_result or RunResult(session_id=session_id, run_id="r1", revision_id="rev-1", status="completed")


def _app() -> tuple[CoreTuiApp, StubTerminal, _Client]:
    terminal = _Terminal()
    client = _Client()
    app = CoreTuiApp(client, session_id="s1", terminal=terminal)
    app.status_line = ""
    return app, terminal, client


def _image(path: Path, raw: bytes = _PNG) -> Path:
    path.write_bytes(raw)
    return path


def _settle(app: CoreTuiApp, *, timeout: float = 5.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app._drain_events()
        if app._work.pending == 0 and app.event_queue.empty():
            return
        time.sleep(0.005)
    raise AssertionError("app background work never settled")


def _frame_text(terminal: StubTerminal) -> str:
    return "\n".join(terminal.frames[-1].rows)


def test_path_prompt_attaches_multiple_without_touching_draft_or_caret(tmp_path: Path) -> None:
    app, terminal, _ = _app()
    one = _image(tmp_path / "one.png")
    two = _image(tmp_path / "two.png", _PNG + b"two")
    app.composer.set_text("describe these")
    app.composer.handle_key(Key("left"))
    draft = app.composer.value
    caret = app.composer.cursor

    app._handle_composer_key(Key("alt+i"))
    assert app.state.attachment_path == ""
    app._handle_composer_key(Key("paste", text=f'"{one}" "{two}"'))
    app._handle_composer_key(Key("enter"))

    assert [item.label for item in app.state.pending_images.items] == ["one.png", "two.png"]
    assert app.composer.value == draft
    assert app.composer.cursor == caret

    app._render_frame()
    rendered = _frame_text(terminal)
    assert "one.png" in rendered and "two.png" in rendered
    assert "Alt+R remove last" in rendered

    app._handle_composer_key(Key("alt+r"))
    assert [item.label for item in app.state.pending_images.items] == ["one.png"]
    assert app.composer.value == draft and app.composer.cursor == caret

    app._handle_composer_key(Key("alt+r"))
    assert app.state.pending_images.items == ()
    assert app.composer.value == draft and app.composer.cursor == caret


def test_path_prompt_render_includes_typed_path_and_keeps_draft() -> None:
    app, terminal, _ = _app()
    app.composer.set_text("keep")
    app._begin_attachment_path()
    app._handle_composer_key(Key("paste", text="chart.png"))
    app._render_frame()
    rendered = _frame_text(terminal)
    assert "Image path:" in rendered
    assert "chart.png" in rendered
    assert "draft kept" in rendered
    assert app.composer.value == "keep"
    assert terminal.frames[-1].cursor is not None


def test_invalid_and_oversize_paths_fail_visibly(tmp_path: Path) -> None:
    app, terminal, _ = _app()
    text_file = tmp_path / "note.txt"
    text_file.write_text("hello", encoding="utf-8")
    wrong_magic = _image(tmp_path / "fake.png", _JPEG)
    oversize = tmp_path / "large.png"
    oversize.write_bytes(_PNG + b"\0" * (MAX_IMAGE_BYTES - len(_PNG) + 1))

    app._attach_image_paths((str(tmp_path / "missing.png"), str(text_file), str(wrong_magic), str(oversize)))

    committed = "\n".join(terminal.committed)
    assert "cannot open" in committed
    assert "unsupported image extension" in committed
    assert "declared image/png but contents are image/jpeg" in committed
    assert "per-image limit" in committed
    assert app.state.pending_images.items == ()


def test_count_and_duplicate_limits_are_visible(tmp_path: Path) -> None:
    app, terminal, _ = _app()
    paths = [_image(tmp_path / f"image-{index}.png", _PNG + bytes([index])) for index in range(MAX_PENDING_IMAGES + 1)]
    app._attach_image_paths(tuple(str(path) for path in paths[:MAX_PENDING_IMAGES]))
    assert len(app.state.pending_images) == MAX_PENDING_IMAGES
    app._attach_image_paths((str(paths[MAX_PENDING_IMAGES]),))
    assert "at most" in "\n".join(terminal.committed)
    assert len(app.state.pending_images) == MAX_PENDING_IMAGES
    app._attach_image_paths((str(paths[0]),))
    assert "already attached" in "\n".join(terminal.committed)


def test_total_limit_is_enforced_before_the_attachment_enters_the_prompt() -> None:
    pending = PendingAttachments()
    pending.add(PendingImage(ImageAttachment("image/png", "YQ=="), "one", 1_500_000))
    with pytest.raises(AttachmentError, match="per-prompt limit"):
        pending.add(PendingImage(ImageAttachment("image/png", "Yg=="), "two", 1_500_000))
    with pytest.raises(AttachmentError, match="per-image limit"):
        pending.add(PendingImage(ImageAttachment("image/png", "Yw=="), "three", MAX_IMAGE_BYTES + 1))


def test_send_carries_images_and_glyph_badge_renders(tmp_path: Path) -> None:
    app, _, client = _app()
    path = _image(tmp_path / "chart.png")
    app._attach_image_paths((str(path),))
    app.composer.set_text("what is this?")
    app._handle_composer_key(Key("enter"))
    _settle(app)

    assert len(client.runs) == 1
    spec = client.runs[0]
    assert spec.prompt == "what is this?"
    assert len(spec.images) == 1
    assert spec.images[0].media_type == "image/png"
    assert base64.b64decode(spec.images[0].data) == _PNG
    assert app.state.pending_images.items == ()
    assert app.composer.value == ""

    rows = rendering.content_rows(ProviderMessage("user", spec.prompt, images=spec.images), 80, Styles(None))
    assert any("[Image: image/png]" in row for row in rows)


def test_image_only_prompt_is_refused_with_attachments_kept(tmp_path: Path) -> None:
    app, _, client = _app()
    app._attach_image_paths((str(_image(tmp_path / "chart.png")),))
    app._handle_composer_key(Key("enter"))
    assert client.runs == []
    assert len(app.state.pending_images) == 1
    assert "not sent alone" in app.status_line


def test_clipboard_unavailable_is_visible_and_draft_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.input_actions as input_actions_module

    app, terminal, client = _app()
    app.composer.set_text("keep drafting")
    caret = app.composer.cursor

    def unavailable() -> PendingImage:
        raise ClipboardImageUnavailable("no supported clipboard reader found (wl-paste or xclip)")

    monkeypatch.setattr(input_actions_module, "read_clipboard_image", unavailable)
    app._handle_composer_key(Key("alt+v"))
    _settle(app)

    assert "Clipboard image unavailable" in "\n".join(terminal.committed)
    assert app.state.pending_images.items == ()
    assert client.runs == []
    assert app.composer.value == "keep drafting"
    assert app.composer.cursor == caret


def test_clipboard_image_success_attaches_and_announces(monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.input_actions as input_actions_module

    app, _, _ = _app()
    image = PendingImage(ImageAttachment("image/png", base64.b64encode(_PNG).decode("ascii")), "clipboard image", len(_PNG))
    monkeypatch.setattr(input_actions_module, "read_clipboard_image", lambda: image)
    app._handle_composer_key(Key("alt+v"))
    _settle(app)

    assert [item.label for item in app.state.pending_images.items] == ["clipboard image"]
    assert "Attached clipboard image" in app.status_line


def test_queued_followup_carries_images_and_edit_refuses_before_withdrawal() -> None:
    queued_terminal = _Terminal()
    queued_client = _Client(
        run_result=RunResult(session_id="s1", run_id=None, revision_id="rev-1", status="queued", admission=QueuedAdmission("s1", "cid-1", "rev-1", 1))
    )
    app = CoreTuiApp(queued_client, session_id="s1", terminal=queued_terminal)
    app.status_line = ""
    app.state.working.run_active = True
    image = PendingImage(ImageAttachment("image/png", base64.b64encode(_PNG).decode("ascii")), "chart.png", len(_PNG))
    assert app._accept_pending_image(image)
    app.composer.set_text("follow up with this")
    app._handle_composer_key(Key("enter"))
    _settle(app)

    assert len(queued_client.runs) == 1
    assert len(queued_client.runs[0].images) == 1
    assert app.state.pending_images.items == ()

    queued = QueuedFollowup("cid-1", "follow up with this", "rev-1", 0, image_count=1)
    app.state.working.queued_followups = (queued,)
    app._render_frame()
    assert "Alt+Up edit" not in _frame_text(queued_terminal)
    assert "images; left queued" in _frame_text(queued_terminal)
    app._handle_input_bytes(b"\x1b[1;3A")
    assert "left queued" in app.status_line
    assert app._work.pending == 0
    assert app.state.working.queued_followups == (queued,)
    assert not app.composer.value


def test_withdraw_receipt_keeps_new_draft_and_recalled_text_editable() -> None:
    app, _, client = _app()
    app._handle_input_bytes(b"newer draft")
    receipt = FollowupWithdrawReceipt("s1", "cid-1", "rev-1", "earlier follow-up")
    app.event_queue.put(events.FollowupWithdrawnEvent(receipt=receipt))
    app._drain_events()
    assert app.composer.value == "newer draft"
    assert "Up-arrow" in app.status_line
    app._handle_input_bytes(b"\x1b[A")
    assert app.composer.value == receipt.prompt
    app._handle_input_bytes(b"\x1b[B")
    assert app.composer.value == "newer draft"
    assert not client.runs


@pytest.mark.parametrize("remapped", [False, True])
def test_effective_keys_for_pending_images_and_queued_followups(remapped: bool) -> None:
    keys: dict[str, str | bool] = {"alt+up": False, "alt+r": False}
    if remapped:
        keys.update({"alt+j": "followup.withdraw", "alt+m": "image.remove_last"})
    config = parse_config({"tui": {"keys": keys}})
    terminal = _Terminal()
    app = CoreTuiApp(_Client(), session_id="s1", terminal=terminal, tui_config=config.tui)
    app.state.working.queued_followups = (QueuedFollowup("cid", "later", "rev-1", 0),)
    image = PendingImage(ImageAttachment("image/png", base64.b64encode(_PNG).decode("ascii")), "chart.png", len(_PNG))
    assert app._accept_pending_image(image)
    app._announce_pending_images("Attached chart.png")
    app._render_frame()
    frame = _frame_text(terminal)
    for display in (frame, app.status_line):
        assert "Alt+R" not in display
        assert ("Alt+M remove" in display) == remapped
    assert "Alt+Up" not in frame
    assert ("Alt+J edit" in frame) == remapped
    app._handle_input_bytes(b"\x1br")
    assert len(app.state.pending_images) == 1
    if remapped:
        app._handle_input_bytes(b"\x1bm")
        assert not len(app.state.pending_images)


def test_failed_queued_followup_restores_prompt_and_images() -> None:
    terminal = _Terminal()
    failed_client = _Client(run_result=RunResult(session_id="s1", run_id="r1", revision_id="rev-1", status="failed", error="queue exploded"))
    app = CoreTuiApp(failed_client, session_id="s1", terminal=terminal)
    app.status_line = ""
    app.state.working.run_active = True
    image = PendingImage(ImageAttachment("image/png", base64.b64encode(_PNG).decode("ascii")), "chart.png", len(_PNG))
    assert app._accept_pending_image(image)
    app.composer.set_text("retry me")
    app._handle_composer_key(Key("enter"))
    _settle(app)

    assert app.composer.value == "retry me"
    assert [item.label for item in app.state.pending_images.items] == ["restored image"]
    assert app.status_line == "Error: queue exploded"


def test_clipboard_reader_never_reads_plain_text_as_a_path(monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.clipboard_image as clipboard

    calls: list[tuple[str, ...]] = []

    def command(argv: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(tuple(argv))
        return subprocess.CompletedProcess(argv, 0, stdout=b"text/plain\nUTF8_STRING\n", stderr=b"")

    monkeypatch.setattr(clipboard, "_backends", lambda: (_Backend("fake", wayland=False),))
    monkeypatch.setattr(clipboard, "_command", command)
    with pytest.raises(ClipboardImageUnavailable, match="no image target"):
        read_clipboard_image()
    assert all("text/plain" not in argv for argv in calls[1:])


def test_clipboard_reader_accepts_one_uri_list_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.clipboard_image as clipboard

    path = _image(tmp_path / "from-files.png")

    def command(argv: Any) -> subprocess.CompletedProcess[bytes]:
        if "TARGETS" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=b"text/uri-list\n", stderr=b"")
        return subprocess.CompletedProcess(argv, 0, stdout=path.as_uri().encode("utf-8"), stderr=b"")

    monkeypatch.setattr(clipboard, "_backends", lambda: (_Backend("fake", wayland=False),))
    monkeypatch.setattr(clipboard, "_command", command)
    image = read_clipboard_image()
    assert image.label == "from-files.png"
    assert base64.b64decode(image.attachment.data) == _PNG


def test_clipboard_reader_reports_missing_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.clipboard_image as clipboard

    monkeypatch.setattr(clipboard, "_backends", lambda: ())
    with pytest.raises(ClipboardImageUnavailable, match="no supported clipboard reader"):
        read_clipboard_image()


def test_clipboard_reader_macos_osascript_fallback_and_plain_text_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.clipboard_image as clipboard

    monkeypatch.setattr(clipboard.sys, "platform", "darwin")
    monkeypatch.setattr(clipboard.os, "environ", {})
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: "/usr/bin/osascript" if name == "osascript" else None)

    backends = clipboard._backends()
    assert len(backends) == 1 and backends[0].kind == "osascript"

    def write_png(argv: Any) -> subprocess.CompletedProcess[bytes]:
        Path(argv[-1]).write_bytes(_PNG)
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(clipboard, "_command", write_png)
    image = read_clipboard_image()
    assert image.label == "clipboard image"
    assert base64.b64decode(image.attachment.data) == _PNG

    # Plain text on macOS clipboard fails AppleScript PNGf conversion and is never read as a path.
    monkeypatch.setattr(
        clipboard,
        "_command",
        lambda argv: subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=b"clipboard holds no PNG image"),
    )
    with pytest.raises(ClipboardImageUnavailable, match="osascript exposes no PNG image target"):
        read_clipboard_image()


def test_clipboard_reader_windows_powershell_png_file_drop_and_plain_text_safety(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import voidcode.tui.clipboard_image as clipboard

    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard.os, "environ", {})
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: r"C:\Windows\System32\powershell.exe" if name == "powershell" else None)

    backends = clipboard._backends()
    assert len(backends) == 1 and backends[0].kind == "powershell"

    assert "GetText" not in clipboard._POWERSHELL_READ_IMAGE
    assert "ContainsText" not in clipboard._POWERSHELL_READ_IMAGE

    # 1) Direct clipboard bitmap exported as base64 PNG
    encoded_png = base64.b64encode(_PNG).decode("ascii")
    monkeypatch.setattr(
        clipboard,
        "_command",
        lambda argv: subprocess.CompletedProcess(argv, 0, stdout=f"PNG:{encoded_png}\r\n".encode(), stderr=b""),
    )
    png_img = read_clipboard_image()
    assert base64.b64decode(png_img.attachment.data) == _PNG

    # 2) Single Explorer file drop accepts valid image file
    dropped = _image(tmp_path / "shot.png")
    monkeypatch.setattr(
        clipboard,
        "_command",
        lambda argv: subprocess.CompletedProcess(argv, 0, stdout=f"FILE:{dropped}\r\n".encode(), stderr=b""),
    )
    file_img = read_clipboard_image()
    assert file_img.label == "shot.png"

    # 3) Plain text returns NONE cleanly without path lookup
    monkeypatch.setattr(
        clipboard,
        "_command",
        lambda argv: subprocess.CompletedProcess(argv, 0, stdout=b"NONE\r\n", stderr=b""),
    )
    with pytest.raises(ClipboardImageUnavailable, match="exposes no image target"):
        read_clipboard_image()

    # 4) Multiple dropped files explain the single-file rule
    monkeypatch.setattr(
        clipboard,
        "_command",
        lambda argv: subprocess.CompletedProcess(argv, 0, stdout=b"MULTI:3\r\n", stderr=b""),
    )
    with pytest.raises(ClipboardImageUnavailable, match="3 file entries"):
        read_clipboard_image()


def test_step_limited_queue_item_is_not_recalled_as_an_uncapped_draft() -> None:
    app, terminal, _ = _app()
    item = QueuedFollowup("cid", "limited", "rev-1", 0, max_steps=7)
    app.state.working.queued_followups = (item,)
    app._render_frame()
    assert "Alt+Up edit" not in _frame_text(terminal)
    app._handle_input_bytes(b"\x1b[1;3A")
    assert "step limit" in app.status_line
    assert app._work.pending == 0
    assert app.state.working.queued_followups == (item,)


def test_withdraw_receipt_does_not_erase_cleared_draft_recovery() -> None:
    app, _, _ = _app()
    app._handle_input_bytes(b"important newer draft")
    app._handle_input_bytes(b"\x03")
    receipt = FollowupWithdrawReceipt("s1", "cid-1", "rev-1", "earlier queued prompt")
    app.event_queue.put(events.FollowupWithdrawnEvent(receipt=receipt))
    app._drain_events()
    assert not app.composer.value and app.composer.can_recall_cleared
    app._handle_input_bytes(b"\x1b[A")
    assert app.composer.value == "important newer draft"
    app._handle_input_bytes(b"\x1b[A")
    assert app.composer.value == receipt.prompt
    app._handle_input_bytes(b"\x1b[B")
    assert app.composer.value == "important newer draft"


def test_switch_keeps_cleared_draft_recovery_and_rejects_stale_clipboard(tmp_path: Path) -> None:
    app, _, _ = _app()
    path = _image(tmp_path / "source.png")
    app._attach_image_paths((str(path),))
    before = app.state.pending_images.items
    app.composer.set_text("recover me")
    app.composer.handle_key(Key("left"))
    caret = app.composer.cursor
    app.composer.clear_for_recall()
    assert app.composer.can_recall_cleared
    old_generation = app._generation
    app._switch_session("s2")
    assert app.composer.value == ""
    assert not app.composer.can_recall_cleared
    assert app.state.pending_images.items == ()
    app.event_queue.put(events.ClipboardImageEvent(image=before[0], session_id="s1", generation=old_generation))
    app._drain_events()
    assert app.state.pending_images.items == ()
    app.composer.set_text("other")
    app._switch_session("s1")
    assert app.composer.can_recall_cleared
    app.composer.handle_key(Key("up"))
    assert app.composer.value == "recover me"
    assert app.composer.cursor == caret
    assert app.state.pending_images.items == before
    app._switch_session("s2")
    assert app.composer.value == "other"
    assert app.state.pending_images.items == ()


def test_cancelled_recall_reply_keeps_new_draft_and_its_own_images() -> None:
    app, _, _ = _app()
    item = events.CancelledFollowup("cid", "cancelled prompt", 0, ())
    app.state.cancelled_followups["s1"] = (item,)
    app.composer.set_text("new draft")
    app.composer.handle_key(Key("left"))
    caret = app.composer.cursor
    app.event_queue.put(events.CancelledFollowupRecallEvent(followup=item))
    app._drain_events()
    assert app.composer.value == "new draft" and app.composer.cursor == caret
    assert not app.state.pending_images
    assert app.state.cancelled_followups["s1"] == (item,)
    assert "Current draft kept" in app.status_line


def test_cancelled_recall_validates_all_artifact_bytes_before_restoring_any(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    from voidcode.sdk.services import ArtifactPage, ArtifactReference
    from voidcode.tui.operations import recall_cancelled_followup

    _, _, client = _app()
    first = ArtifactReference(hashlib.sha256(_PNG).hexdigest(), len(_PNG), "image/png")
    second = ArtifactReference(hashlib.sha256(_PNG + b"expected").hexdigest(), len(_PNG) + len(b"expected"), "image/png")
    item = events.CancelledFollowup("cid", "cancelled prompt", 2, (first, second))
    calls = []

    def read(sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        calls.append(sha256)
        ref, data = (first, _PNG) if sha256 == first.sha256 else (second, _PNG + b"tampered")
        return ArtifactPage(ref, offset, data, True)

    monkeypatch.setattr(client, "read_artifact", read)
    result = recall_cancelled_followup(client, item, session_id="s1", generation=1)
    assert calls == [first.sha256, second.sha256]
    assert result.error and "do not match" in result.error
    assert result.images == ()


def test_cancelled_recall_refuses_to_drop_explicit_step_cap() -> None:
    from voidcode.tui.operations import recall_cancelled_followup

    app, _, client = _app()
    item = events.CancelledFollowup("cid", "uncapped would be wrong", 0, (), max_steps=7)
    app.state.cancelled_followups["s1"] = (item,)
    result = recall_cancelled_followup(client, item, session_id="s1", generation=1)
    assert result.error and "step cap" in result.error
    app._handle_input_bytes(b"\x1b[1;3A")
    assert not app.composer.value and app._work.pending == 0
