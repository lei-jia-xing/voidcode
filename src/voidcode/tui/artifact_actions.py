"""Artifact viewer & external-open collaborator for ``CoreTuiApp``."""

from __future__ import annotations

import mimetypes
import os
import tempfile
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from voidcode.capabilities.images import prepare_kitty_image
from voidcode.sdk.transcript import TranscriptTool

from . import catalog, events
from .artifact_viewer import (
    ArtifactSource,
    InteractiveArtifactViewer,
    artifact_sources,
    read_artifact_bytes,
)
from .term import TerminalCapabilityError

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp


class _ArtifactContext(TypedDict):
    """Correlation fields every artifact worker frame carries."""

    viewer: str
    session_id: str
    generation: int


class ArtifactCoordinator:
    """Manage artifact history browsing, page loading, Kitty images, and external opening."""

    def __init__(self, app: CoreTuiApp) -> None:
        self._app = app

    def show_result_output(self, number: str) -> None:
        app = self._app
        if not number.isascii() or not number.isdecimal() or len(number) > 19 or not 0 < int(number) < 2**63:
            app.terminal.commit_rows([app.styles.fg("error", "Usage: /output <number shown on the tool result>")])
            return
        sequence = int(number)
        client, session, generation = app.client, app.state.session_id, app._generation

        def load() -> None:
            try:
                page = client.transcript(session, after_sequence=sequence - 1, limit=1)
                for entry in page.entries:
                    if entry.sequence == sequence and isinstance(entry.content, TranscriptTool):
                        sources = artifact_sources(entry.content.result, include_structured_result=False)
                        if sources:
                            nonempty = tuple(source for source in sources if source.total_bytes != 0)
                            app.event_queue.put(
                                events.ResultOutputLoadedEvent(
                                    title=f"{entry.content.call.tool_name} · #{sequence}",
                                    sources=nonempty or sources[:1],
                                    session_id=session,
                                    generation=generation,
                                )
                            )
                            return
                detail = f"No original tool output at #{sequence}."
            except Exception as exc:
                detail = f"Could not load output #{sequence}: {exc}"
            app.event_queue.put(events.NoticeEvent(text=detail, tone="error", session_id=session, generation=generation))

        app._work.submit("ResultOutput", load)

    def show_truncated_output(self) -> None:
        app = self._app
        entries = list(app.state.tool_artifact_history)
        if app.state.latest_tool_artifacts is not None and (not entries or entries[-1] != app.state.latest_tool_artifacts):
            entries.append(app.state.latest_tool_artifacts)
        if not entries:
            app.terminal.commit_rows(
                [
                    app.styles.fg(
                        "warning",
                        "No immutable tool artifact is available; inline content is not a full-source fallback.",
                    )
                ]
            )
            return
        newest_tool, newest_sources = entries[-1]
        if len(entries) == 1:
            merged_sources = newest_sources
            title = f"Tool artifacts: {newest_tool}"
        else:
            seen_digests: set[str] = set()
            collected: list[ArtifactSource] = []
            for tool_name, item_sources in reversed(entries):
                for src in item_sources:
                    if src.sha256 in seen_digests:
                        continue
                    seen_digests.add(src.sha256)
                    label = src.label if src.label.startswith(f"{tool_name}:") else f"{tool_name}: {src.label}"
                    collected.append(ArtifactSource(label, src.sha256, src.reference))
            merged_sources = tuple(collected)
            title = f"Tool artifacts ({len(merged_sources)} across session · latest: {newest_tool})"
        self.open_viewer(merged_sources, title)

    def open_viewer(self, sources: tuple[ArtifactSource, ...], title: str, *, focused: bool = False) -> None:
        app = self._app
        app._streams.close_live_input()
        viewer = InteractiveArtifactViewer(
            sources, revision_id=catalog.displayed_revision(app), session_id=app.state.session_id, title=title, focused=focused
        )
        app.state.overlays.show(viewer)
        self.load_page(viewer, 0)

    def _context(self, viewer: InteractiveArtifactViewer) -> _ArtifactContext:
        app = self._app
        return {"viewer": viewer.identity, "session_id": app.state.session_id, "generation": app._generation}

    def _cancelled(self, viewer: InteractiveArtifactViewer, sha256: str) -> bool:
        app = self._app
        return (
            app._stop_event.is_set()
            or app.state.overlays.active is not viewer
            or viewer.session_id != app.state.session_id
            or viewer.source.sha256 != sha256
        )

    def load_page(self, viewer: InteractiveArtifactViewer, offset: int) -> None:
        app = self._app
        request_id = viewer.begin_loading(offset)
        sha256 = viewer.source.sha256
        context = self._context(viewer)

        def worker() -> None:
            try:
                page = app.client.read_artifact(sha256, offset=offset)
                app.event_queue.put(events.ArtifactPageEvent(**context, request_id=request_id, page=page))
            except Exception as exc:
                app.event_queue.put(events.ArtifactErrorEvent(**context, request_id=request_id, error=str(exc)))

        app._work.submit("ArtifactPage", worker)

    def load_image(self, viewer: InteractiveArtifactViewer) -> None:
        app = self._app
        if not viewer.is_raster_image or viewer.image_status != "unavailable":
            return
        sha256 = viewer.source.sha256
        cached = app.terminal.cached_kitty_image(sha256)
        if cached is not None:
            viewer.mark_image_cached(sha256, cached)
            return
        with app._terminal_read_lock:
            graphics_supported = app.terminal.kitty_graphics_supported
        if not graphics_supported:
            viewer.fail_image(sha256, "Kitty Graphics probe not confirmed; O explicitly opens a fetched original copy.")
            return
        if app.terminal.cell_pixel_size is None:
            viewer.fail_image(sha256, "Terminal did not report pixel/cell geometry; O explicitly opens a fetched original copy.")
            return
        request_id = viewer.begin_image_load()
        context = self._context(viewer)

        def worker() -> None:
            try:
                data = read_artifact_bytes(
                    app.client,
                    sha256,
                    progress=lambda received: app.event_queue.put(
                        events.ArtifactImageProgressEvent(**context, request_id=request_id, sha256=sha256, received=received)
                    ),
                    cancelled=lambda: self._cancelled(viewer, sha256),
                )
                expected_bytes = viewer.total_bytes
                if expected_bytes is not None and len(data) != expected_bytes:
                    raise ValueError(f"Image page total changed: expected {expected_bytes} bytes, received {len(data)}")
                dimensions, kitty_png = prepare_kitty_image(data, media_type=viewer.media_type)
                app.event_queue.put(events.ArtifactImageEvent(**context, request_id=request_id, sha256=sha256, data=kitty_png))
                if self._cancelled(viewer, sha256):
                    return
                # Probe under the lock (it reads the reply); transmit outside it:
                # holding the lock across a bulk PTY write would starve input.
                with app._terminal_read_lock:
                    supported = app.terminal.kitty_graphics_supported
                if not supported:
                    raise TerminalCapabilityError("Kitty Graphics is not supported by the active terminal")
                app.terminal.upload_kitty_png(sha256, kitty_png, dimensions)
                app.event_queue.put(events.ArtifactTransmittedEvent(**context, request_id=request_id, sha256=sha256))
            except InterruptedError:
                return
            except Exception as exc:
                app.event_queue.put(events.ArtifactImageErrorEvent(**context, request_id=request_id, sha256=sha256, error=str(exc)))

        app._work.submit("ArtifactImage", worker)

    def open_external(self, viewer: InteractiveArtifactViewer) -> None:
        app = self._app
        request_id = viewer.begin_open()
        sha256 = viewer.source.sha256
        media_type = viewer.media_type.split(";", 1)[0]
        context = self._context(viewer)

        def worker() -> None:
            path: Path | None = None
            try:
                data = read_artifact_bytes(app.client, sha256, cancelled=lambda: self._cancelled(viewer, sha256))
                suffix = mimetypes.guess_extension(media_type) or ".bin"
                fd, filename = tempfile.mkstemp(prefix=f"{sha256}-", suffix=suffix, dir=app._artifact_exports.name)
                path = Path(filename)
                with os.fdopen(fd, "wb") as target:
                    target.write(data)
                if self._cancelled(viewer, sha256):
                    path.unlink(missing_ok=True)
                    return
                if not webbrowser.open_new_tab(path.as_uri()):
                    raise RuntimeError("No external viewer accepted the immutable temporary copy")
                message = f"Opened original copy: {path.as_uri()} (removed when this TUI closes)"
            except InterruptedError:
                return
            except Exception as exc:
                if path is not None:
                    path.unlink(missing_ok=True)
                message = f"External open failed: {exc}; source remains artifact://{sha256}"
            app.event_queue.put(events.ArtifactOpenEvent(**context, request_id=request_id, message=message))

        app._work.submit("ArtifactOpen", worker)
