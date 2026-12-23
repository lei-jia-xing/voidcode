"""Unit tests for the files workspace plugin."""

from __future__ import annotations

import hashlib
import inspect
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from tests.fixtures.fake_services import FakeServices
from tests.fixtures.narrowing import as_mapping
from tests.fixtures.png import rgb_png
from voidcode.capabilities.files.edit_tool import EditResultBody
from voidcode.capabilities.files.range_edit import RangeEditResultBody
from voidcode.capabilities.files.read_tool import ReadResultBody
from voidcode.capabilities.files.write_tool import WriteResultBody
from voidcode.capabilities.resource_pages import MAX_RESOURCE_PAGE_BYTES
from voidcode.plugins.files import create_plugin as _orig_create_plugin
from voidcode.sdk.commands import CommandDescriptor
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.resources import (
    ResourcePage,
    ResourceProcessStatus,
    ResourceReadCaller,
    ResourceReadRequest,
    ResourceSchemeCaps,
)
from voidcode.sdk.services import (
    PAGE_BYTES,
    ArtifactPage,
    ArtifactReference,
    ChildSessionSnapshot,
    ConfigPluginEntry,
    ConfigSummary,
    EventView,
    EvictedJob,
    HistoryPageView,
    ProcessOutput,
)
from voidcode.sdk.tools import (
    TOOL_OUTPUT_BYTES,
    ConfirmedStop,
    ReadObservation,
    TextOutput,
    ToolCall,
    ToolDefinition,
    ToolFailure,
    ToolResult,
    ToolSuccess,
)


class _DummyServices(FakeServices):
    def spill_artifact(self, data: bytes | str, *, media_type: str = "text/plain; charset=utf-8") -> ArtifactReference:
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        return ArtifactReference(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw), media_type=media_type)

    def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = "application/octet-stream") -> ArtifactReference:
        return self.spill_artifact(b"".join(chunks), media_type=media_type)


_SERVICES = _DummyServices()


def create_plugin(config):
    p = _orig_create_plugin(config)

    class WrappedTool:
        def __init__(self, inner):
            self._inner = inner
            self.definition = inner.definition

        def invoke(self, call, *, context, services=_SERVICES):
            # ponytail: read/write take the SDK services param; edit/glob/grep
            # predate it (P4PluginTypes is adding it). Probe, don't guess.
            if "services" in inspect.signature(self._inner.invoke).parameters:
                return self._inner.invoke(call, context=context, services=services)
            if services is not _SERVICES:
                raise TypeError(f"{type(self._inner).__name__}.invoke() takes no services argument")
            return self._inner.invoke(call, context=context)

    return Plugin(
        tools=tuple(WrappedTool(t) for t in p.tools),
        commands=p.commands,
        providers=p.providers,
        views=p.views,
        context=p.context,
        observer=p.observer,
        close=p.close,
    )


class DummyAbortSignal:
    def __init__(self, cancelled: bool = False, reason: str | None = None) -> None:
        self._cancelled = cancelled
        self._reason = reason

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def reason(self) -> str | None:
        return self._reason

    def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
        self._cancelled = value
        self._reason = reason


def _context(
    workspace: Path,
    *,
    abort_signal: ProviderAbortSignal | None = None,
) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="session-test",
        run_id="run-test",
        invocation_id="inv-test",
        revision_id="rev-test",
        actor="model",
        abort_signal=abort_signal,
    )


def _text(result: ToolResult) -> str:
    output = result.output
    assert isinstance(output, TextOutput), output
    return output.text


def test_files_tools_declare_their_effect_tiers(tmp_path: Path) -> None:
    plugin = create_plugin({})
    definitions = {tool.definition.name: tool.definition for tool in plugin.tools}

    assert set(definitions) == {"read", "write", "edit", "range_edit", "glob", "grep"}
    assert {effect.value for effect in definitions["read"].effects} == {"read"}
    assert {effect.value for effect in definitions["write"].effects} == {"write"}
    assert {effect.value for effect in definitions["edit"].effects} == {"write"}
    assert definitions["edit"].path_argument_keys == ("path",)
    assert {effect.value for effect in definitions["range_edit"].effects} == {"write"}
    assert definitions["range_edit"].deferred is True
    assert definitions["range_edit"].path_argument_keys == ("edits[].path",)
    assert {effect.value for effect in definitions["glob"].effects} == {"read"}
    assert {effect.value for effect in definitions["grep"].effects} == {"read"}

    assert plugin.context is not None
    contribution = plugin.context(_context(tmp_path), _SERVICES)
    assert contribution is not None and contribution.cache_scope == "static"
    assert "info://" in contribution.content and "tool://" in contribution.content


def test_read_tool_reads_utf8_single_pass_with_offset_and_limit(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    content = "line1\nline2\nline3\nline4\n"
    (tmp_path / "test.txt").write_text(content, encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "test.txt", "offset": 2, "limit": 2}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert "line2\nline3\n" in result.output.text  # type: ignore[union-attr]
    assert "line1\n" not in result.output.text  # type: ignore[union-attr]
    assert "SHA-256" not in result.output.text  # type: ignore[union-attr]
    body = result.body
    assert isinstance(body, ReadResultBody)
    assert body.content_hash is None
    assert body.line_count is None
    assert body.next_offset == 4
    assert body.whole_file is False
    assert result.coverage == ()


def test_read_tool_offset_page_reaching_eof_has_no_whole_file_hash(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "tail.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "tail.txt", "offset": 2, "limit": 10}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert result.body.next_offset is None
    assert result.body.content_hash is None
    assert result.body.line_count == 3
    assert result.body.whole_file is False
    assert result.coverage == ()
    assert "SHA-256" not in result.output.text  # type: ignore[union-attr]


def test_read_tool_whole_file_observation_and_empty_file(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    # Full read
    content = "first\nsecond\n"
    (tmp_path / "full.txt").write_text(content, encoding="utf-8")
    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "full.txt", "offset": 1, "limit": 100}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert result.body.whole_file is True
    assert len(result.coverage) == 1
    (observation,) = result.coverage
    assert isinstance(observation, ReadObservation)
    assert observation.path == "full.txt"
    assert observation.content_hash == result.body.content_hash
    assert observation.whole_file is True
    assert observation.line_count == len(content.splitlines())

    # Empty file
    (tmp_path / "empty.txt").write_text("", encoding="utf-8")
    empty_result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "empty.txt"}),
        context=_context(tmp_path),
    )
    assert isinstance(empty_result, ToolSuccess)
    assert isinstance(empty_result.body, ReadResultBody)
    assert empty_result.body.whole_file is True
    assert empty_result.body.content_hash == hashlib.sha256(b"").hexdigest()
    assert len(empty_result.coverage) == 1
    (empty_observation,) = empty_result.coverage
    assert empty_observation.whole_file is True
    assert empty_observation.line_count == 0


def test_read_tool_bounds_contiguous_prefix_and_truncation(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    # Generate file with 3000 lines and ask for 1000 of them
    lines = [f"data-row-{i:05d}\n" for i in range(3000)]
    (tmp_path / "big.txt").write_text("".join(lines), encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "big.txt", "offset": 1, "limit": 1000}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert result.output.bounds.truncated is True  # type: ignore[union-attr]
    assert isinstance(result.body, ReadResultBody)
    assert result.body.whole_file is False
    assert result.body.next_offset == 1001
    assert result.body.content_hash is None
    assert result.body.line_count is None
    assert result.coverage == ()
    # Ensure the page content stays inside the model projection budget.
    assert len(result.output.text.encode("utf-8")) <= TOOL_OUTPUT_BYTES  # type: ignore[union-attr]
    # Check lines are contiguous starting from data-row-00000
    assert "data-row-00000" in result.output.text  # type: ignore[union-attr]


def test_read_tool_near_budget_whole_file_is_not_projection_clipped(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    line = "x" * 1170 + "\n"
    content = line * 40
    assert len(content.encode("utf-8")) <= MAX_RESOURCE_PAGE_BYTES
    (tmp_path / "near-budget.txt").write_text(content, encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "near-budget.txt"}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert result.body.whole_file is True
    assert result.body.content_hash == hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert len(result.output.text.encode("utf-8")) <= TOOL_OUTPUT_BYTES  # type: ignore[union-attr]
    assert "SHA-256" in result.output.text  # type: ignore[union-attr]

    over_budget = line * 41
    assert len(over_budget.encode("utf-8")) > MAX_RESOURCE_PAGE_BYTES
    (tmp_path / "over-budget.txt").write_text(over_budget, encoding="utf-8")
    partial = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "over-budget.txt"}),
        context=_context(tmp_path),
    )
    assert isinstance(partial, ToolSuccess)
    assert isinstance(partial.body, ReadResultBody)
    assert partial.body.whole_file is False
    assert partial.body.content_hash is None
    assert partial.body.next_offset == 41
    assert len(partial.output.text.encode("utf-8")) <= TOOL_OUTPUT_BYTES  # type: ignore[union-attr]


def test_read_tool_rejects_removed_hash_only_argument(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "hash.txt").write_text("alpha\nbeta\n", encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "hash.txt", "hash_only": True}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.kind == "tool_input_validation"


def test_read_tool_invalid_path_is_typed(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "bad\x00path"}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "invalid_path"


def test_read_tool_partial_page_skips_unseen_invalid_utf8(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "mixed.txt").write_bytes(b"valid first line\n\xff\xfe invalid later line\n")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "mixed.txt", "limit": 1}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert "valid first line" in result.output.text  # type: ignore[union-attr]
    assert "invalid later" not in result.output.text  # type: ignore[union-attr]
    assert isinstance(result.body, ReadResultBody)
    assert result.body.content_hash is None
    assert result.body.line_count is None
    assert result.body.next_offset == 2
    assert result.coverage == ()
    assert "SHA-256" not in result.output.text  # type: ignore[union-attr]


def test_read_tool_whole_file_page_still_rejects_invalid_utf8(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "invalid.txt").write_bytes(b"valid first line\n\xff\xfe invalid later line\n")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "invalid.txt"}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "unsupported_encoding"
    assert "only supports UTF-8" in result.error


def test_read_tool_skips_overlong_line_before_offset_without_artifact(tmp_path: Path) -> None:
    class CountingServices(_DummyServices):
        def __init__(self) -> None:
            super().__init__()
            self.spills = 0

        def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = "application/octet-stream") -> ArtifactReference:
            self.spills += 1
            return super().spill_artifact_stream(chunks, media_type=media_type)

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "skipped-huge.txt").write_text("x" * (200_000) + "\nvisible\n", encoding="utf-8")
    services = CountingServices()

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "skipped-huge.txt", "offset": 2, "limit": 1}),
        context=_context(tmp_path),
        services=services,
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert "visible" in result.output.text  # type: ignore[union-attr]
    assert "line truncated" not in result.output.text  # type: ignore[union-attr]
    assert result.body.content_hash is None
    assert result.body.line_count == 2
    assert result.coverage == ()
    assert result.output.bounds.reference is None  # type: ignore[union-attr]
    # The full pass is not a reason to store anything: no page shows a clipped
    # line, so no artifact may be spilled and left unreferenced.
    assert services.spills == 0


def test_read_tool_detects_file_change_between_page_and_artifact_pass(tmp_path: Path) -> None:
    target = tmp_path / "changed.txt"
    original = b"x" * (200_000) + b"\n"

    class MutatingServices(_DummyServices):
        def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = "application/octet-stream") -> ArtifactReference:
            target.write_bytes(b"y" + b"x" * (len(original) - 2) + b"\n")
            return super().spill_artifact_stream(chunks, media_type=media_type)

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    target.write_bytes(original)
    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "changed.txt"}),
        context=_context(tmp_path),
        services=MutatingServices(),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "file_changed_during_recovery"
    assert "file changed while preparing long-line recovery" in result.error


def test_read_tool_rejects_recovery_artifact_that_does_not_match_the_read(tmp_path: Path) -> None:
    class CorruptServices(_DummyServices):
        def spill_artifact_stream(self, chunks: Iterable[bytes], *, media_type: str = "application/octet-stream") -> ArtifactReference:
            reference = super().spill_artifact_stream(chunks, media_type=media_type)
            return ArtifactReference(sha256="0" * 64, bytes=reference.bytes, media_type=reference.media_type)

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "huge.txt").write_text("x" * (3 * 1024 * 1024) + "\n", encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "huge.txt"}),
        context=_context(tmp_path),
        services=CorruptServices(),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "file_changed_during_recovery"
    assert "file changed while preparing long-line recovery" in result.error


def test_read_tool_handles_huge_lines_without_unbounded_allocation(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    huge_line = "x" * (3 * 1024 * 1024) + "\nsecond line\n"
    (tmp_path / "huge.txt").write_text(huge_line, encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "huge.txt", "offset": 1, "limit": 10}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert len(result.output.text.encode("utf-8")) <= TOOL_OUTPUT_BYTES
    assert result.output.bounds.truncated is True
    assert result.body.whole_file is False
    assert result.body.content_hash is None
    assert result.body.line_count == 2
    assert result.coverage == ()
    assert "line truncated" in result.output.text  # type: ignore[union-attr]
    assert "second line" in result.output.text  # type: ignore[union-attr]
    assert "artifact://" in result.output.text  # type: ignore[union-attr]
    reference = result.output.bounds.reference  # type: ignore[union-attr]
    assert isinstance(reference, ArtifactReference)
    assert reference.bytes == len(huge_line.encode("utf-8"))


def test_read_tool_clipped_page_with_more_lines_reports_known_line_count(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    content = ("x" * (3 * 1024 * 1024) + "\n") + "".join(f"line-{index:04d}\n" for index in range(3000))
    (tmp_path / "huge-many.txt").write_text(content, encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "huge-many.txt", "limit": 1000}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert result.body.content_hash is None
    assert result.body.line_count == 3001
    assert result.body.next_offset == 1001
    assert result.body.truncated is True
    assert result.coverage == ()
    assert result.output.bounds.reference is not None  # type: ignore[union-attr]


def test_read_tool_page_boundary_probe_reports_next_offset(tmp_path: Path) -> None:
    from voidcode.capabilities.files.read_tool import _READ_CHUNK_BYTES

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    prefix = "".join("a" * 80 + "\n" for _ in range(99))
    boundary_line = "b" * (_READ_CHUNK_BYTES - len(prefix) - 1) + "\n"
    content = prefix + boundary_line + "next\n"
    assert len((prefix + boundary_line).encode("utf-8")) == _READ_CHUNK_BYTES
    (tmp_path / "boundary.txt").write_text(content, encoding="utf-8")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "boundary.txt", "limit": 100}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert result.body.content_hash is None
    assert result.body.line_count is None
    assert result.body.next_offset == 101
    assert result.body.truncated is True
    assert len(result.body.lines) == 100


def test_read_tool_honors_cancellation_before_reading(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "cancelled.txt"}),
        context=_context(tmp_path, abort_signal=DummyAbortSignal(cancelled=True)),
    )
    assert isinstance(result, ToolFailure)
    assert "cancelled" in result.error
    assert result.execution == ConfirmedStop(cancellation_signalled=True)


def test_read_tool_renders_binary_file_as_attachment(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "binary.bin").write_bytes(b"\x80\xff\x00\x01\x02\x03\xfe")

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "binary.bin"}),
        context=_context(tmp_path),
    )

    assert isinstance(result, ToolSuccess)
    assert "Binary file binary.bin" in result.output.text  # type: ignore[union-attr]
    assert 'read(path="artifact://' not in result.output.text  # type: ignore[union-attr]
    assert result.coverage == ()


def test_read_tool_raster_attachment_grants_no_coverage(tmp_path: Path) -> None:
    """A reference-backed raster read shows pixels, not file lines: no coverage."""
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "pixel.png").write_bytes(rgb_png(1, 1))

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "pixel.png"}),
        context=_context(tmp_path),
    )

    assert isinstance(result, ToolSuccess)
    assert result.coverage == ()


def test_read_tool_allows_external_paths_with_absolute_display(tmp_path: Path) -> None:
    """External reads stay allowed (the runtime's permission tier governs them)."""
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")

    traversal = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "../outside.txt"}),
        context=_context(workspace),
    )
    assert isinstance(traversal, ToolSuccess)
    assert "secret" in traversal.output.text  # type: ignore[union-attr]
    assert str(outside.resolve()) in traversal.output.text  # type: ignore[union-attr]

    absolute = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": str(outside.resolve())}),
        context=_context(workspace),
    )
    assert isinstance(absolute, ToolSuccess)
    assert "secret" in absolute.output.text  # type: ignore[union-attr]

    symlink = workspace / "escaped_link.txt"
    os.symlink(outside, symlink)
    through_link = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "escaped_link.txt"}),
        context=_context(workspace),
    )
    assert isinstance(through_link, ToolSuccess)
    assert "secret" in through_link.output.text  # type: ignore[union-attr]


def test_read_tool_reports_directory_and_unreadable_file_typed(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    (tmp_path / "dir").mkdir()

    directory = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "dir"}),
        context=_context(tmp_path),
    )
    assert isinstance(directory, ToolFailure)
    assert directory.diagnostics is not None
    assert directory.diagnostics.details["reason"] == "not_a_regular_file"

    if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("chmod(0o000) unreadability needs a POSIX filesystem enforced for non-root users")
    target = tmp_path / "secret.txt"
    target.write_text("secret\n", encoding="utf-8")
    target.chmod(0o000)
    try:
        unreadable = read_tool.invoke(ToolCall(tool_name="read", arguments={"path": "secret.txt"}), context=_context(tmp_path))
    finally:
        target.chmod(0o600)
    assert isinstance(unreadable, ToolFailure)
    assert unreadable.diagnostics is not None
    assert unreadable.diagnostics.kind == "tool_environment_error"
    assert unreadable.diagnostics.details["reason"] == "resource_read_failed"


def test_read_tool_treats_ansi_escapes_as_text(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    # A quarter of the sample is ESC: the byte remains text, unlike NUL and other controls.
    log = ("\x1b[31mERROR\x1b[0m bad\n" * 400).encode("utf-8")
    (tmp_path / "app.log").write_bytes(log)

    result = read_tool.invoke(ToolCall(tool_name="read", arguments={"path": "app.log"}), context=_context(tmp_path))
    assert isinstance(result, ToolSuccess)
    assert isinstance(result.body, ReadResultBody)
    assert "ERROR" in result.output.text  # type: ignore[union-attr]
    assert result.body.content_hash == hashlib.sha256(log).hexdigest()


def test_read_tool_uri_read_grants_no_coverage(tmp_path: Path) -> None:
    """A lineage-free artifact read's lines are not workspace file versions."""
    from voidcode.sdk.resources import ResourcePage
    from voidcode.sdk.tools import TextOutput

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    def read_resource(request):  # type: ignore[no-untyped-def]
        assert request.uri.startswith("artifact://")
        return ResourcePage(output=TextOutput("uri line one\nuri line two"), body={"path": request.uri, "type": "artifact"})

    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "artifact://" + "a" * 64}),
        context=_context(tmp_path),
        services=SimpleNamespace(read_resource=read_resource),
    )
    assert isinstance(result, ToolSuccess)
    assert "uri line one" in result.output.text  # type: ignore[union-attr]
    assert result.coverage == ()


def test_single_edit_applies_successive_edits_without_read_history_or_hash(tmp_path: Path) -> None:
    plugin = create_plugin({})
    edit_tool = next(t for t in plugin.tools if t.definition.name == "edit")
    target = tmp_path / "single.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")

    first = edit_tool.invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "single.txt", "oldString": "beta", "newString": "BETA"},
        ),
        context=_context(tmp_path),
    )
    assert isinstance(first, ToolSuccess)

    second = edit_tool.invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "single.txt", "oldString": "BETA", "newString": "beta2"},
        ),
        context=_context(tmp_path),
    )
    assert isinstance(second, ToolSuccess)
    assert target.read_text(encoding="utf-8") == "alpha\nbeta2\n"


def test_write_tool_creates_new_file_without_expected_hash(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")
    content = "brand new content"

    result = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "sub/dir/new.txt", "content": content}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    created = tmp_path / "sub" / "dir" / "new.txt"
    assert created.exists()
    assert created.read_text(encoding="utf-8") == content
    expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    body = result.body
    assert isinstance(body, WriteResultBody)
    assert body.path == "sub/dir/new.txt"
    assert body.sha256 == expected_hash
    assert body.bytes == len(content.encode("utf-8"))


def test_write_tool_overwrites_existing_preserving_mode_and_rejects_hash_arg(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")
    target = tmp_path / "exist.txt"
    original = "original content"
    target.write_text(original, encoding="utf-8")
    os.chmod(target, 0o600)

    rejected = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "exist.txt", "content": "update", "expectedHash": "000000"}),
        context=_context(tmp_path),
    )
    assert isinstance(rejected, ToolFailure)
    assert rejected.diagnostics is not None
    assert rejected.diagnostics.kind == "tool_input_validation"
    assert target.read_text(encoding="utf-8") == original

    new_content = "updated content"
    overwritten = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "exist.txt", "content": new_content}),
        context=_context(tmp_path),
    )
    assert isinstance(overwritten, ToolSuccess)
    assert target.read_text(encoding="utf-8") == new_content
    assert (target.stat().st_mode & 0o777) == 0o600


def test_write_tool_rejects_oversized_content(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")
    oversized = "a" * (65 * 1024)

    result = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "toolarge.txt", "content": oversized}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.kind == "tool_input_mismatch"
    assert result.diagnostics.details["reason"] == "input_too_large"
    assert result.diagnostics.details["max_bytes"] == 64 * 1024
    assert "exceeding the 65536-byte limit" in result.error
    assert "64 KiB" in (result.diagnostics.guidance or "")
    assert not (tmp_path / "toolarge.txt").exists()


def test_write_tool_rejects_multibyte_content_over_the_byte_cap(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")
    # 20_000 four-byte characters are 80_000 bytes: under the old character-based
    # schema limit, over the byte cap.
    oversized = "😀" * 20_000
    assert len(oversized) < 65536 < len(oversized.encode("utf-8"))

    result = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "emoji.txt", "content": oversized}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "input_too_large"
    assert not (tmp_path / "emoji.txt").exists()


def test_write_tool_rejects_symlink_and_directory(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")

    # Directory write
    dir_target = tmp_path / "mydir"
    dir_target.mkdir()
    res1 = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "mydir", "content": "data"}),
        context=_context(tmp_path),
    )
    assert isinstance(res1, ToolFailure)
    assert res1.diagnostics is not None and res1.diagnostics.details["reason"] == "not_a_regular_file"
    assert "refuses to overwrite a directory" in res1.error

    # Symlink write
    real_file = tmp_path / "real.txt"
    real_file.write_text("real", encoding="utf-8")
    link = tmp_path / "link.txt"
    os.symlink(real_file, link)
    res2 = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "link.txt", "content": "data"}),
        context=_context(tmp_path),
    )
    assert isinstance(res2, ToolFailure)
    assert res2.diagnostics is not None and res2.diagnostics.details["reason"] == "symlink_target"
    assert "refuses to modify a symlink" in res2.error
    assert real_file.read_text(encoding="utf-8") == "real"


def test_write_tool_honors_cancellation_before_side_effects(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")
    abort = DummyAbortSignal(cancelled=True, reason="User cancelled")

    target = tmp_path / "will_not_exist.txt"
    result = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "will_not_exist.txt", "content": "nope"}),
        context=_context(tmp_path, abort_signal=abort),
    )
    assert isinstance(result, ToolFailure)
    assert "cancelled before committing the file" in result.error
    assert isinstance(result.execution, ConfirmedStop)
    assert not target.exists()


def test_write_tool_returns_diff_on_overwrite_and_omits_on_create(tmp_path: Path) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")

    created = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "notes.txt", "content": "one\ntwo\n"}),
        context=_context(tmp_path),
    )
    assert isinstance(created, ToolSuccess)
    assert isinstance(created.body, WriteResultBody)
    assert created.body.diff is None
    assert "diff" not in created.body.as_payload()

    overwritten = write_tool.invoke(
        ToolCall(
            tool_name="write",
            arguments={
                "path": "notes.txt",
                "content": "one\nthree\n",
            },
        ),
        context=_context(tmp_path),
    )
    assert isinstance(overwritten, ToolSuccess)
    assert isinstance(overwritten.body, WriteResultBody)
    payload = overwritten.body.as_payload()
    assert payload["additions"] == 1
    assert payload["deletions"] == 1
    assert isinstance(payload["diff"], str)
    assert "-two\n" in payload["diff"]
    assert "+three\n" in payload["diff"]

    # A previous file over the mutation cap is re-checked by streamed hash and
    # reported by hash only: its diff is not materialized.
    large = tmp_path / "large.txt"
    large_content = "x" * (max(65 * 1024, MAX_RESOURCE_PAGE_BYTES)) + "\n"
    large.write_text(large_content, encoding="utf-8")
    replaced = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "large.txt", "content": "short\n"}),
        context=_context(tmp_path),
    )
    assert isinstance(replaced, ToolSuccess)
    assert isinstance(replaced.body, WriteResultBody)
    assert replaced.body.diff is None
    assert "diff" not in replaced.body.as_payload()
    assert large.read_text(encoding="utf-8") == "short\n"


def test_write_create_race_is_typed_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = create_plugin({})
    write_tool = next(t for t in plugin.tools if t.definition.name == "write")

    def fail_link(*args: object, **kwargs: object) -> None:
        raise FileExistsError("target appeared")

    monkeypatch.setattr(os, "link", fail_link)
    result = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "race.txt", "content": "data"}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.kind == "stale_edit"
    assert result.diagnostics.details["reason"] == "commit_race"
    assert "created concurrently" in result.error
    assert not (tmp_path / "race.txt").exists()
    assert list(tmp_path.glob(".voidcode_edit_*")) == []


def test_edit_refuses_leaf_symlink_in_both_modes(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    real = tmp_path / "real.txt"
    real.write_text("alpha\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    os.symlink(real, link)
    from voidcode.capabilities.files.range_edit import RangeEditTool

    digest = hashlib.sha256(real.read_bytes()).hexdigest()
    tool = EditTool()
    range_tool = RangeEditTool()

    text = tool.invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "link.txt", "oldString": "alpha", "newString": "beta"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    range_edit = range_tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "link.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "beta",
                        "expectedHash": digest,
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    for result in (text, range_edit):
        assert isinstance(result, ToolFailure)
        assert result.diagnostics is not None
        assert result.diagnostics.details["reason"] == "symlink_target"
    assert real.read_text(encoding="utf-8") == "alpha\n"


def test_mutations_report_committed_hash_in_changes(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool
    from voidcode.capabilities.files.range_edit import RangeEditTool

    write_tool = next(t for t in create_plugin({}).tools if t.definition.name == "write")
    created = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "notes.txt", "content": "alpha\n"}),
        context=_context(tmp_path),
    )
    assert isinstance(created, ToolSuccess)
    assert isinstance(created.body, WriteResultBody)
    assert created.changes[0].operation == "create"
    assert created.changes[0].content_hash == created.body.sha256

    updated = write_tool.invoke(
        ToolCall(tool_name="write", arguments={"path": "notes.txt", "content": "beta\n"}),
        context=_context(tmp_path),
    )
    assert isinstance(updated, ToolSuccess)
    assert isinstance(updated.body, WriteResultBody)
    assert updated.changes[0].operation == "update"
    assert updated.changes[0].content_hash == updated.body.sha256

    edited = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={
                "path": "notes.txt",
                "oldString": "beta",
                "newString": "gamma",
            },
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(edited, ToolSuccess)
    edited_body = edited.body
    assert isinstance(edited_body, EditResultBody)
    assert edited.changes[0].content_hash == edited_body.content_hash == hashlib.sha256(b"gamma\n").hexdigest()

    ranged = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "notes.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "delta",
                        "expectedHash": edited_body.content_hash,
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(ranged, ToolSuccess)
    assert ranged.changes[0].content_hash == hashlib.sha256(b"delta\n").hexdigest()


def test_mutation_content_cap_covers_edit_and_range(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "target.txt"
    target.write_text("alpha\n", encoding="utf-8")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    oversized = "x" * (65 * 1024)
    tool = EditTool()
    range_tool = RangeEditTool()

    text = tool.invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "target.txt", "oldString": "alpha", "newString": oversized},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    ranged = range_tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "target.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": oversized,
                        "expectedHash": digest,
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    for result in (text, ranged):
        assert isinstance(result, ToolFailure)
        assert result.diagnostics is not None
        assert result.diagnostics.details["reason"] == "input_too_large"
        assert result.diagnostics.details["max_bytes"] == 64 * 1024
    assert target.read_text(encoding="utf-8") == "alpha\n"


class _UriServices:
    """Scripted ``read_resource`` dispatcher backed by the real default readers.

    Also carries the narrow ``ResourceReaderServices`` surface those readers
    may use while dispatching.
    """

    owner = "files"

    def __init__(
        self,
        *,
        definitions: dict[str, ToolDefinition] | None = None,
        events: tuple[EventView, ...] = (),
        child_events: tuple[EventView, ...] = (),
        refuse_child: Exception | None = None,
        owners: dict[str, str] | None = None,
        commands: tuple[CommandDescriptor, ...] = (),
        scheme_caps: tuple[ResourceSchemeCaps, ...] = (),
        summary: ConfigSummary | None = None,
        local_dir: Path | None = None,
    ) -> None:
        from voidcode.capabilities.files.resource_readers import create_resource_readers

        self._definitions = definitions or {}
        self._owners = owners or {}
        self._commands = commands
        self._scheme_caps = scheme_caps
        self._summary = summary or ConfigSummary(
            model=None, reasoning_effort=None, approval_mode="ask", read_only=False, max_root_children=4, plugins=()
        )
        self._events = events
        self._child_events = child_events
        self._refuse_child = refuse_child
        self._local_dir = local_dir
        self.child_session_ids: list[str] = []
        self._readers = {reader.scheme: reader.handler for reader in create_resource_readers()}

    def get_state(self, scope: Literal["session", "workspace"] = "session") -> tuple[Mapping[str, object] | None, int]:
        _ = scope
        return None, 0

    def session_local_dir(self) -> Path | None:
        return self._local_dir

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        _ = (offset, limit)
        raise FileNotFoundError(sha256)

    def tool_definition(self, name: str) -> ToolDefinition | None:
        return self._definitions.get(name)

    def list_tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._definitions.values())

    def tool_owner(self, name: str) -> str | None:
        return self._owners.get(name)

    def list_commands(self) -> tuple[CommandDescriptor, ...]:
        return self._commands

    def list_providers(self) -> tuple[str, ...]:
        return ()

    def list_views(self) -> tuple[object, ...]:
        return ()

    def list_queries(self) -> tuple[str, ...]:
        return ()

    def list_observers(self) -> tuple[object, ...]:
        return ()

    def list_hooks(self) -> tuple[object, ...]:
        return ()

    def list_overlays(self) -> tuple[object, ...]:
        return ()

    def session_read_only(self) -> bool:
        return False

    def session_info(self) -> object:
        from voidcode.sdk.services import SessionInfo

        return SessionInfo(
            session_id="session-test",
            status="idle",
            run_id=None,
            turn=0,
            revision_id="rev-1",
            root_session_id="session-test",
            parent_session_id=None,
            depth=0,
            last_event_sequence=0,
        )

    def resource_capabilities(self) -> tuple[ResourceSchemeCaps, ...]:
        return self._scheme_caps

    def config_summary(self) -> ConfigSummary:
        return self._summary

    def read_session_history(
        self,
        session_id: str,
        *,
        after_sequence: int = 0,
        offset: int = 0,
        limit: int = 100,
        page_bytes: int = PAGE_BYTES,
    ) -> HistoryPageView:
        _ = limit
        self.child_session_ids.append(session_id)
        if self._refuse_child is not None:
            raise self._refuse_child
        from voidcode.core.history_renderer import render_history_page

        events = self._events if session_id == "session-test" else self._child_events
        return render_history_page(events, after_sequence=after_sequence, offset=offset, page_bytes=page_bytes)

    def read_child_snapshot(self, child_session_id: str) -> ChildSessionSnapshot | None:
        _ = child_session_id
        return None

    def list_processes(self) -> tuple[ResourceProcessStatus, ...]:
        return ()

    def list_evicted_processes(self) -> tuple[EvictedJob, ...]:
        return ()

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: Literal["stdout", "stderr"] = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        raise NotImplementedError(f"process output for {process_id!r} is not driven ({stream=}, {offset=}, {limit=})")

    def read_resource(self, request: ResourceReadRequest) -> ResourcePage | None:
        handler = self._readers.get(request.scheme)
        assert handler is not None
        caller = ResourceReadCaller(session_id="session-test", workspace=Path("."), revision_id="rev-test", run_id="run-test")
        return handler(request, caller, self)


def test_read_tool_documentation_renders_visible_definition_and_refuses_hidden(tmp_path: Path) -> None:
    from voidcode.sdk.tools import ToolDefinition, ToolEffect

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    definition = ToolDefinition(
        name="read",
        description="Read a file.",
        manual="Detailed help for read.",
        input_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        effects=frozenset({ToolEffect.READ}),
    )
    visible = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "tool://read"}),
        context=_context(tmp_path),
        services=_UriServices(definitions={"read": definition}, owners={"read": "files"}),
    )
    assert isinstance(visible, ToolSuccess)
    assert "Read a file." in visible.output.text  # type: ignore[union-attr]
    assert "Detailed help for read." in visible.output.text  # type: ignore[union-attr]
    assert "owner: files" in visible.output.text  # type: ignore[union-attr]
    assert visible.body.as_payload()["tool_name"] == "read"  # type: ignore[union-attr]
    assert visible.body.as_payload()["owner"] == "files"  # type: ignore[union-attr]
    assert visible.body.as_payload()["manual"] == "Detailed help for read."  # type: ignore[union-attr]

    hidden = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "tool://write"}),
        context=_context(tmp_path),
        services=_UriServices(definitions={"read": definition}),
    )
    assert isinstance(hidden, ToolFailure)
    assert "no such resource" in hidden.error
    assert hidden.output.text == hidden.error  # type: ignore[union-attr]


def test_read_transcript_returns_readable_pages_with_a_cursor_and_reports_core_refusal(tmp_path: Path) -> None:
    from voidcode.sdk.services import EventView

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    prompt = "PROMPT-START " + "x" * 50_000 + " PROMPT-END"
    views = (
        EventView(
            sequence=1,
            event_type="core.user_message",
            run_id="r",
            revision_id="v",
            source="user",
            actor="user",
            payload={"content": prompt},
        ),
        EventView(
            sequence=2,
            event_type="plugin.todo.changed",
            run_id="r",
            revision_id="v",
            source="plugin.todo",
            actor="plugin",
            payload={"op": "view", "note": "TOOL-PAYLOAD"},
        ),
    )
    own = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "transcript://session-test"}),
        context=_context(tmp_path),
        services=_UriServices(events=views),
    )
    assert isinstance(own, ToolSuccess)
    first = own.body.as_payload()  # type: ignore[union-attr]
    assert first["type"] == "transcript" and first["session_id"] == "session-test"
    assert first["truncated"] is True and first["next_offset"] > 0
    assert "PROMPT-START" in own.output.text  # type: ignore[union-attr]
    assert "PROMPT-END" not in own.output.text  # type: ignore[union-attr]
    assert "More history: read(path=" in own.output.text  # type: ignore[union-attr]

    assert first["offset_unit"] == "bytes"
    next_uri = f"transcript://session-test?after_sequence={first['next_after_sequence']}&offset={first['next_offset']}"
    rest = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": next_uri}),
        context=_context(tmp_path),
        services=_UriServices(events=views),
    )
    assert isinstance(rest, ToolSuccess)
    assert "PROMPT-END" in rest.output.text  # type: ignore[union-attr]
    assert "TOOL-PAYLOAD" in rest.output.text  # type: ignore[union-attr]
    assert rest.body.as_payload()["truncated"] is False  # type: ignore[union-attr]

    child_views = (
        EventView(
            sequence=1,
            event_type="core.user_message",
            run_id="r",
            revision_id="v",
            source="user",
            actor="user",
            payload={"content": "CHILD-PROMPT"},
        ),
    )
    child_services = _UriServices(child_events=child_views)
    child = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "transcript://child-test"}),
        context=_context(tmp_path),
        services=child_services,
    )
    assert isinstance(child, ToolSuccess)
    assert "CHILD-PROMPT" in child.output.text  # type: ignore[union-attr]
    assert child_services.child_session_ids == ["child-test"]

    denied = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "transcript://sibling"}),
        context=_context(tmp_path),
        services=_UriServices(refuse_child=PermissionError("child events are readable only for this session's own descendants")),
    )
    assert isinstance(denied, ToolFailure)
    assert denied.diagnostics is not None
    assert denied.diagnostics.kind == "tool_input_mismatch"
    assert denied.diagnostics.details["reason"] == "resource_access_denied"
    assert "own descendants" in denied.error


def _resource_caller() -> ResourceReadCaller:
    return ResourceReadCaller(session_id="session-test", workspace=Path("."), revision_id="rev-test", run_id="run-test")


def _tool_definitions() -> dict[str, ToolDefinition]:
    from voidcode.sdk.tools import ToolDefinition

    return {
        "read": ToolDefinition(name="read", description="Read a file or resource URI."),
        "write": ToolDefinition(name="write", description="Write a file.\nSecond line about files."),
        "grep": ToolDefinition(name="grep", description="Search files by pattern."),
    }


def test_tool_and_info_readers_declare_enumerable_searchable_caps() -> None:
    from voidcode.capabilities.files.resource_readers import create_resource_readers

    readers = {reader.scheme: reader for reader in create_resource_readers()}
    for scheme in ("tool", "info"):
        caps = readers[scheme].capabilities
        assert caps.enumerable and caps.searchable
        assert caps.line_paging and not caps.byte_paging
        assert caps.inventory_uri == f"{scheme}://"
        assert readers[scheme].enumerate is not None and readers[scheme].search is not None


def test_tool_resource_enumerate_and_search_scopes() -> None:
    from voidcode.capabilities.files.resource_readers import create_resource_readers
    from voidcode.sdk.resources import ResourceEnumRequest, ResourceSearchRequest

    readers = {reader.scheme: reader for reader in create_resource_readers()}
    services = _UriServices(definitions=_tool_definitions(), owners={"read": "files", "write": "files", "grep": "find"})
    caller = _resource_caller()
    enumerate_handler = readers["tool"].enumerate
    search_handler = readers["tool"].search
    assert enumerate_handler is not None and search_handler is not None

    page = enumerate_handler(ResourceEnumRequest("tool://", limit=2), caller, services)
    assert page is not None and page.total_count == 3 and page.next_offset == 3
    assert [entry.uri for entry in page.entries] == ["tool://read", "tool://write"]
    rest = enumerate_handler(ResourceEnumRequest("tool://", offset=3, limit=2), caller, services)
    assert rest is not None and rest.next_offset is None
    assert [entry.uri for entry in rest.entries] == ["tool://grep"]
    assert enumerate_handler(ResourceEnumRequest("tool://missing"), caller, services) is None

    by_description = search_handler(ResourceSearchRequest("tool://", pattern="Second line"), caller, services)
    assert by_description is not None
    assert {match.uri for match in by_description.matches} == {"tool://write"}
    by_owner = search_handler(ResourceSearchRequest("tool://", pattern="find"), caller, services)
    assert by_owner is not None
    assert {match.uri for match in by_owner.matches} == {"tool://grep"}
    by_name = search_handler(ResourceSearchRequest("tool://", pattern="WRITE", ignore_case=True), caller, services)
    assert by_name is not None and by_name.matches[0].uri == "tool://write"
    by_regex = search_handler(ResourceSearchRequest("tool://", pattern="wr.te", regex=True), caller, services)
    assert by_regex is not None and {match.uri for match in by_regex.matches} == {"tool://write"}

    manual_services = _UriServices(
        definitions={"custom": ToolDefinition(name="custom", description="Brief.", manual="Advanced help_topic.")},
        owners={"custom": "files"},
    )
    by_manual = search_handler(ResourceSearchRequest("tool://", pattern="help_topic"), caller, manual_services)
    assert by_manual is not None and [match.uri for match in by_manual.matches] == ["tool://custom"]

    named = search_handler(ResourceSearchRequest("tool://read", pattern="input_schema"), caller, services)
    assert named is not None and named.matches and named.matches[0].uri == "tool://read"
    assert named.matches[0].line is not None and named.matches[0].line >= 1
    named_owner = search_handler(ResourceSearchRequest("tool://read", pattern="owner: files"), caller, services)
    assert named_owner is not None and named_owner.matches and named_owner.matches[0].text == "owner: files"
    assert search_handler(ResourceSearchRequest("tool://missing", pattern="x"), caller, services) is None

    listing = readers["tool"].handler(ResourceReadRequest("tool://"), caller, services)
    assert listing is not None and listing.body["type"] == "tool_catalog"
    assert "tool://read (owner: files)" in str(listing.body["raw_content"])
    assert "tool://grep (owner: find)" in str(listing.body["raw_content"])
    tail = readers["tool"].handler(ResourceReadRequest("tool://read", offset=2), caller, services)
    assert tail is not None and tail.output.bounds.partial and not tail.output.bounds.truncated

    first = search_handler(ResourceSearchRequest("tool://", pattern="e", limit=2), caller, services)
    assert first is not None and first.truncated and first.next_offset == 3
    second = search_handler(ResourceSearchRequest("tool://", pattern="e", offset=3, limit=2), caller, services)
    assert second is not None and second.matches
    assert second.matches[0].text != first.matches[0].text or second.matches[0].uri != first.matches[0].uri


def test_discovery_pages_bound_utf8_bytes_and_resume_before_the_first_omitted_entry() -> None:
    from voidcode.capabilities.files.resource_readers import create_resource_readers
    from voidcode.sdk.resources import MAX_RESOURCE_PAGE_ITEMS, ResourceEnumRequest, ResourceSearchRequest
    from voidcode.sdk.tools import ToolDefinition

    tools = next(reader for reader in create_resource_readers() if reader.scheme == "tool")
    assert tools.enumerate and tools.search
    definitions = {f"x{i}": ToolDefinition(name=f"x{i}", description="工" * 100) for i in range(MAX_RESOURCE_PAGE_ITEMS)}
    services = _UriServices(definitions=definitions)
    caller = _resource_caller()
    first = tools.enumerate(ResourceEnumRequest("tool://"), caller, services)
    assert first is not None and first.next_offset is not None
    assert 1 < first.next_offset < MAX_RESOURCE_PAGE_ITEMS
    tail = tools.enumerate(ResourceEnumRequest("tool://", offset=first.next_offset), caller, services)
    assert tail is not None and tail.next_offset is None
    search = tools.search(ResourceSearchRequest("tool://", pattern="工"), caller, services)
    assert search is not None and search.next_offset == first.next_offset
    rest = tools.search(ResourceSearchRequest("tool://", pattern="工", offset=search.next_offset), caller, services)
    assert rest is not None and rest.next_offset is None
    uris = [f"tool://{name}" for name in definitions]
    assert [entry.uri for entry in first.entries + tail.entries] == uris
    assert [hit.uri for hit in search.matches + rest.matches] == uris


def test_manual_topics_are_readable_listed_and_searchable_without_aliases() -> None:
    from typing import get_protocol_members

    from voidcode.capabilities.files.resource_readers import create_resource_readers
    from voidcode.sdk.resources import ResourceEnumRequest, ResourceSearchRequest
    from voidcode.sdk.services import PluginServices

    readers = {reader.scheme: reader for reader in create_resource_readers()}
    assert "docs" not in readers
    services = _UriServices(scheme_caps=tuple(reader.capabilities for reader in readers.values()))
    caller = _resource_caller()
    info = readers["info"]
    assert info.enumerate and info.search
    home = info.handler(ResourceReadRequest("info://"), caller, services)
    assert home is not None and "tool://" in home.output.text
    assert "proc://" not in home.output.text
    page = info.enumerate(ResourceEnumRequest("info://"), caller, services)
    assert page is not None and page.next_offset is None
    assert {entry.uri for entry in page.entries} == {
        "info://plugin",
        "info://services",
        "info://commands",
        "info://resources",
        "info://config",
        "info://runtime",
        "info://session",
    }
    for entry in page.entries:
        assert entry.uri in home.output.text
        topic = info.handler(ResourceReadRequest(entry.uri), caller, services)
        assert topic is not None and topic.body["type"] == "info_page"
        assert topic.body["path"] == entry.uri
    for name in ("missing", "index", "tools", "eval", "plugin-authoring"):
        uri = f"info://{name}"
        assert info.handler(ResourceReadRequest(uri), caller, services) is None
        assert info.enumerate(ResourceEnumRequest(uri), caller, services) is None
        assert info.search(ResourceSearchRequest(uri, pattern="x"), caller, services) is None

    found = info.search(ResourceSearchRequest("info://", pattern="create_plugin"), caller, services)
    assert found is not None and {match.uri for match in found.matches} == {"info://plugin"}
    named = info.search(ResourceSearchRequest("info://services", pattern="read_resource("), caller, services)
    assert named is not None and named.matches and all(match.uri == "info://services" for match in named.matches)
    contracts = info.handler(ResourceReadRequest("info://services"), caller, services)
    assert contracts is not None
    for member in get_protocol_members(PluginServices):
        assert f"- {member}" in contracts.output.text
    assert "read_resource(request: ResourceReadRequest)" in contracts.output.text
    assert "self," not in contracts.output.text


def test_info_commands_and_resources_pages_render_live_catalogs() -> None:
    from voidcode.capabilities.files.resource_readers import create_resource_readers
    from voidcode.sdk.commands import CommandDescriptor, SlashEntry
    from voidcode.sdk.resources import ResourceReadRequest, ResourceSchemeCaps, ResourceSearchRequest

    readers = {reader.scheme: reader for reader in create_resource_readers()}
    services = _UriServices(
        summary=ConfigSummary(
            model="endpoint/test-model",
            reasoning_effort=None,
            approval_mode="ask",
            read_only=False,
            max_root_children=7,
            plugins=(
                ConfigPluginEntry(id="files", root="src/voidcode/plugins/files"),
                ConfigPluginEntry(id="hello-counter", root=".voidcode/plugins/hello-counter"),
            ),
        ),
        commands=(
            CommandDescriptor(
                name="goal.set",
                owner="goal",
                description="Set a goal.",
                argument_schema={
                    "type": "object",
                    "properties": {"objective": {"type": "string"}},
                    "required": ["objective"],
                },
                entry=SlashEntry(),
            ),
            CommandDescriptor(name="help", owner="core", description="Show commands.", entry=None),
        ),
        scheme_caps=(
            ResourceSchemeCaps(
                scheme="tool",
                enumerable=True,
                searchable=True,
                line_paging=False,
                byte_paging=False,
                inventory_uri="tool://",
                detail="Per-tool documentation pages.",
            ),
        ),
    )
    caller = _resource_caller()
    handler = readers["info"].handler

    commands_page = handler(ResourceReadRequest("info://commands"), caller, services)
    assert commands_page is not None
    commands_text = str(commands_page.body["raw_content"])
    assert "- goal.set (owner: goal) — /goal set <objective> — Set a goal." in commands_text
    assert "- help (owner: core) — (no slash entry) — Show commands." in commands_text

    resources_page = handler(ResourceReadRequest("info://resources"), caller, services)
    assert resources_page is not None
    resources_text = str(resources_page.body["raw_content"])
    assert "- tool:// — Per-tool documentation pages." in resources_text
    assert "[read, glob, grep] Inventory: tool://" in resources_text

    config_page = handler(ResourceReadRequest("info://config"), caller, services)
    assert config_page is not None
    config_text = str(config_page.body["raw_content"])
    assert "model: endpoint/test-model" in config_text
    assert "reasoning_effort: (default)" in config_text
    assert "approval_mode: ask" in config_text and "read_only: false" in config_text
    assert "max_root_children: 7" in config_text
    assert "- files (src/voidcode/plugins/files)" in config_text
    assert "- hello-counter (.voidcode/plugins/hello-counter)" in config_text
    assert "never rendered here" in config_text

    search_handler = readers["info"].search
    assert search_handler is not None
    found = search_handler(ResourceSearchRequest("info://", pattern="no slash entry"), caller, services)
    assert found is not None and {match.uri for match in found.matches} == {"info://commands"}
    found_config = search_handler(ResourceSearchRequest("info://", pattern="max_root_children"), caller, services)
    assert found_config is not None and {match.uri for match in found_config.matches} == {"info://config"}


class _VersionServices(FakeServices):
    """Scripted `workspace.document_version` answers for range edits."""

    def __init__(self, answer: Mapping[str, object] | None = None, *, unanswered: bool = False) -> None:
        super().__init__()
        from voidcode.sdk.services import QueryUnavailable

        self._answer = answer
        self._unanswered = unanswered
        self._missing = QueryUnavailable

    def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
        assert name == "workspace.document_version"
        if self._unanswered:
            raise self._missing(f"no admitted plugin answers the query {name!r}")
        return self._answer


def _apply_context(workspace: Path, target: Path, content_hash: str):  # type: ignore[no-untyped-def]
    return _context(
        workspace,
    )


def _range_tool():  # type: ignore[no-untyped-def]
    return next(t for t in create_plugin({}).tools if t.definition.name == "range_edit")


def test_range_explicit_utf8_coordinates_win_over_negotiated_utf16(tmp_path: Path) -> None:
    """A caller may address a non-BMP line in UTF-8 units while LSP negotiated UTF-16.

    "𝄞" is one UTF-32 char, two UTF-16 units, four UTF-8 bytes: replacing the note that
    follows it needs character 6 in UTF-8 coordinates but character 4 in UTF-16 ones.
    """
    tool = _range_tool()
    target = tmp_path / "music.txt"
    target.write_text("𝄞ab\ncd\n", encoding="utf-8")
    content_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    document = {
        "path": str(target.resolve()),
        "version": 3,
        "content_hash": content_hash,
        "position_encoding": "utf-16",
    }
    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "positionEncoding": "utf-8",
                "edits": [
                    {
                        "path": "music.txt",
                        "startLine": 1,
                        "startCharacter": 6,
                        "endLine": 1,
                        "endCharacter": 7,
                        "newText": "B",
                        "expectedHash": content_hash,
                        "version": 3,
                    }
                ],
            },
        ),
        context=_apply_context(tmp_path, target, content_hash),
        services=_VersionServices(document),
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_text(encoding="utf-8") == "𝄞aB\ncd\n"
    assert f"SHA-256 content hash (music.txt): {hashlib.sha256(target.read_bytes()).hexdigest()}" in result.output.text  # type: ignore[union-attr]


def test_range_omitted_encoding_uses_negotiated_default(tmp_path: Path) -> None:
    """Without `positionEncoding`, the opened document's negotiated encoding applies."""
    tool = _range_tool()
    target = tmp_path / "music.txt"
    target.write_text("𝄞ab\ncd\n", encoding="utf-8")
    content_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    document = {
        "path": str(target.resolve()),
        "version": 3,
        "content_hash": content_hash,
        "position_encoding": "utf-16",
    }
    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "music.txt",
                        "startLine": 1,
                        "startCharacter": 4,
                        "endLine": 1,
                        "endCharacter": 5,
                        "newText": "B",
                        "expectedHash": content_hash,
                        "version": 3,
                    }
                ],
            },
        ),
        context=_apply_context(tmp_path, target, content_hash),
        services=_VersionServices(document),
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_text(encoding="utf-8") == "𝄞aB\ncd\n"


def test_range_matched_version_and_hash_only_succeed_with_correct_bytes(tmp_path: Path) -> None:
    tool = _range_tool()
    target = tmp_path / "target.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    first_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    document = {
        "path": str(target.resolve()),
        "version": 1,
        "content_hash": first_hash,
        "position_encoding": "utf-16",
    }
    matched = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "target.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "omega",
                        "expectedHash": first_hash,
                        "version": 1,
                    }
                ],
            },
        ),
        context=_apply_context(tmp_path, target, first_hash),
        services=_VersionServices(document),
    )
    assert isinstance(matched, ToolSuccess), matched
    assert target.read_text(encoding="utf-8") == "omega\nbeta\n"

    second_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    hash_only = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "target.txt",
                        "startLine": 2,
                        "startCharacter": 1,
                        "endLine": 2,
                        "endCharacter": 5,
                        "newText": "BETA",
                        "expectedHash": second_hash,
                    }
                ],
            },
        ),
        context=_apply_context(tmp_path, target, second_hash),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(hash_only, ToolSuccess), hash_only
    assert target.read_text(encoding="utf-8") == "omega\nBETA\n"


def test_range_accepts_successive_content_hashes_without_read_history(tmp_path: Path) -> None:
    tool = _range_tool()
    target = tmp_path / "uni.py"
    target.write_text("VALUE = 1\n", encoding="utf-8")
    first_hash = hashlib.sha256(target.read_bytes()).hexdigest()

    first = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "uni.py",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 10,
                        "newText": "VALUE = 2\n",
                        "expectedHash": first_hash,
                    }
                ],
            },
        ),
        context=_apply_context(tmp_path, target, first_hash),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(first, ToolSuccess), first

    second_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    assert second_hash != first_hash
    both_versions = _context(tmp_path)
    second = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "uni.py",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 10,
                        "newText": "VALUE = 3\n",
                        "expectedHash": second_hash,
                    }
                ],
            },
        ),
        context=both_versions,
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(second, ToolSuccess), second
    assert target.read_text(encoding="utf-8") == "VALUE = 3\n\n\n"


def test_range_edits_multiple_files_and_reports_each_new_hash(tmp_path: Path) -> None:
    tool = _range_tool()
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("alpha\n", encoding="utf-8")
    second.write_text("beta\n", encoding="utf-8")
    first_hash = hashlib.sha256(first.read_bytes()).hexdigest()
    second_hash = hashlib.sha256(second.read_bytes()).hexdigest()

    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "first.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "ALPHA",
                        "expectedHash": first_hash,
                    },
                    {
                        "path": "second.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 5,
                        "newText": "BETA",
                        "expectedHash": second_hash,
                    },
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolSuccess), result
    assert first.read_text(encoding="utf-8") == "ALPHA\n"
    assert second.read_text(encoding="utf-8") == "BETA\n"
    assert hashlib.sha256(first.read_bytes()).hexdigest() in result.output.text  # type: ignore[union-attr]
    assert hashlib.sha256(second.read_bytes()).hexdigest() in result.output.text  # type: ignore[union-attr]


def test_range_applies_multiple_non_overlapping_edits_to_one_file(tmp_path: Path) -> None:
    tool = _range_tool()
    target = tmp_path / "multi.txt"
    target.write_text("alpha beta gamma\n", encoding="utf-8")
    original_hash = hashlib.sha256(target.read_bytes()).hexdigest()

    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "multi.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "ALPHA",
                        "expectedHash": original_hash,
                    },
                    {
                        "path": "multi.txt",
                        "startLine": 1,
                        "startCharacter": 12,
                        "endLine": 1,
                        "endCharacter": 17,
                        "newText": "GAMMA",
                        "expectedHash": original_hash,
                    },
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_text(encoding="utf-8") == "ALPHA beta GAMMA\n"


def test_range_rejects_overlapping_edits_before_writing(tmp_path: Path) -> None:
    tool = _range_tool()
    target = tmp_path / "overlap.txt"
    target.write_text("alpha beta\n", encoding="utf-8")
    original_hash = hashlib.sha256(target.read_bytes()).hexdigest()

    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "overlap.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 7,
                        "newText": "ALPHA ",
                        "expectedHash": original_hash,
                    },
                    {
                        "path": "overlap.txt",
                        "startLine": 1,
                        "startCharacter": 6,
                        "endLine": 1,
                        "endCharacter": 11,
                        "newText": "BETA",
                        "expectedHash": original_hash,
                    },
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "overlapping_edits"
    assert target.read_text(encoding="utf-8") == "alpha beta\n"


def test_range_preflight_refuses_external_path_before_any_commit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    internal = workspace / "keep.txt"
    internal.write_text("alpha\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    tool = _range_tool()
    result = tool.invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "keep.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "ALPHA",
                        "expectedHash": hashlib.sha256(internal.read_bytes()).hexdigest(),
                    },
                    {
                        "path": str(outside),
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": "S",
                        "expectedHash": hashlib.sha256(outside.read_bytes()).hexdigest(),
                    },
                ],
            },
        ),
        context=_context(workspace),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "outside_workspace"
    assert result.changes == ()
    assert internal.read_text(encoding="utf-8") == "alpha\n"
    assert outside.read_text(encoding="utf-8") == "secret\n"


@pytest.mark.parametrize("tool_name", ["glob", "grep"])
def test_searches_respect_gitignore_double_star_and_negation(tmp_path: Path, tool_name: str) -> None:
    (tmp_path / ".gitignore").write_text("a/**/b.txt\n*.log\n!keep.log\n", encoding="utf-8")
    for name in ("a/b.txt", "a/x/b.txt", "drop.log", "keep.log", "visible.txt"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("needle\n", encoding="utf-8")
    tool = next(t for t in create_plugin({}).tools if t.definition.name == tool_name)
    pattern = "**/*" if tool_name == "glob" else "needle"
    result = tool.invoke(
        ToolCall(tool_name=tool_name, arguments={"pattern": pattern, "path": ".", "respect_gitignore": True}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess)
    assert "keep.log" in result.output.text
    assert "visible.txt" in result.output.text
    assert "b.txt" not in result.output.text
    assert "drop.log" not in result.output.text


def test_edit_without_read_history_succeeds_and_rejects_hash_argument(tmp_path: Path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    tool = next(t for t in create_plugin({}).tools if t.definition.name == "edit")

    rejected = tool.invoke(
        ToolCall(tool_name="edit", arguments={"path": target.name, "oldString": "beta", "newString": "BETA", "expectedHash": "0" * 64}),
        context=_context(tmp_path),
    )
    assert isinstance(rejected, ToolFailure)
    assert rejected.diagnostics is not None
    assert rejected.diagnostics.kind == "tool_input_validation"
    assert target.read_text() == "alpha\nbeta\n"

    result = tool.invoke(
        ToolCall(tool_name="edit", arguments={"path": target.name, "oldString": "beta", "newString": "BETA"}),
        context=_context(tmp_path),
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_text() == "alpha\nBETA\n"


@pytest.mark.parametrize("failure", ["chmod", "replace", "interrupt"])
def test_write_failure_preserves_original_and_removes_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    from voidcode.capabilities.files import write_tool

    target = tmp_path / "script.sh"
    target.write_text("original\n", encoding="utf-8")
    target.chmod(0o755)

    def fail(*args: object, **kwargs: object) -> None:
        if failure == "interrupt":
            raise KeyboardInterrupt
        raise OSError("injected write failure")

    monkeypatch.setattr(write_tool.os, {"chmod": "chmod", "replace": "replace", "interrupt": "fsync"}[failure], fail)
    tool = next(t for t in create_plugin({}).tools if t.definition.name == "write")
    call = ToolCall(tool_name="write", arguments={"path": target.name, "content": "updated\n"})
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            tool.invoke(call, context=_context(tmp_path))
    else:
        result = tool.invoke(call, context=_context(tmp_path))
        assert isinstance(result, ToolFailure)
        assert "injected write failure" in result.error
    assert target.read_text() == "original\n"
    assert target.stat().st_mode & 0o777 == 0o755
    assert list(tmp_path.glob(".voidcode_write_*")) == []


@pytest.mark.parametrize(
    "invalid_fields",
    [{"startLine": True}, {"startCharacter": "1"}, {"version": False}, {"unexpected": "ignored-before"}],
)
def test_range_rejects_invalid_batch_before_writing(tmp_path: Path, invalid_fields: dict) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "target.txt"
    target.write_text("original", encoding="utf-8")
    edit = {
        "path": "target.txt",
        "startLine": 1,
        "startCharacter": 1,
        "endLine": 1,
        "endCharacter": 2,
        "newText": "X",
        "expectedHash": hashlib.sha256(target.read_bytes()).hexdigest(),
    }
    result = RangeEditTool().invoke(
        ToolCall(tool_name="range_edit", arguments={"edits": [edit, {**edit, **invalid_fields}]}),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"
    assert target.read_text(encoding="utf-8") == "original"


def test_range_edit_works_without_expected_hash_and_enforces_stale_hash_when_supplied(tmp_path: Path) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "target.txt"
    target.write_text("original", encoding="utf-8")
    stale = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "target.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": "X",
                        "expectedHash": "0" * 64,
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(stale, ToolFailure)
    assert stale.diagnostics is not None
    assert stale.diagnostics.details["reason"] == "content_hash_mismatch"
    assert target.read_text(encoding="utf-8") == "original"

    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [{"path": "target.txt", "startLine": 1, "startCharacter": 1, "endLine": 1, "endCharacter": 2, "newText": "X"}],
            },
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolSuccess)
    assert target.read_text(encoding="utf-8") == "Xriginal"


@pytest.mark.parametrize("failure", ["replace", "concurrent_change"])
def test_range_failed_commit_preserves_target_and_cleans_temporary_file(tmp_path: Path, monkeypatch, failure: str) -> None:
    from voidcode.capabilities.files import range_edit
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "target.txt"
    original = b"original\r\n"
    target.write_bytes(original)
    target.chmod(0o750)

    original_replace = range_edit.replace_file

    def fail_replace(path, content, *, expected_content):
        if failure == "concurrent_change":
            target.write_bytes(b"concurrent writer\r\n")
        else:
            raise OSError("injected replace failure")
        return original_replace(path, content, expected_content=expected_content)

    class Services(_VersionServices):
        def query(self, name: str, arguments: Mapping[str, object] | None = None) -> Mapping[str, object] | None:
            _ = name, arguments
            return None

    monkeypatch.setattr(range_edit, "replace_file", fail_replace)
    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "target.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": "X",
                        "expectedHash": hashlib.sha256(original).hexdigest(),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=Services(),
    )
    assert isinstance(result, ToolFailure)
    assert "uncommitted remaining" in result.error
    body = result.body
    assert isinstance(body, RangeEditResultBody)
    assert body.paths == ()
    assert result.changes == ()
    assert target.read_bytes() == (original if failure == "replace" else b"concurrent writer\r\n")
    assert target.stat().st_mode & 0o777 == 0o750
    assert sorted(p.name for p in tmp_path.iterdir()) == ["target.txt"]


def test_range_reports_applied_prefix_when_a_later_file_fails(tmp_path: Path, monkeypatch) -> None:
    from voidcode.capabilities.files import range_edit
    from voidcode.capabilities.files.range_edit import RangeEditTool

    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("alpha\n", encoding="utf-8")
    second.write_text("beta\n", encoding="utf-8")
    original_replace = range_edit.replace_file

    def fail_second(path, content, *, expected_content):
        if path == second:
            raise OSError("injected second-file failure")
        return original_replace(path, content, expected_content=expected_content)

    monkeypatch.setattr(range_edit, "replace_file", fail_second)
    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "first.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 6,
                        "newText": "ALPHA",
                        "expectedHash": hashlib.sha256(first.read_bytes()).hexdigest(),
                    },
                    {
                        "path": "second.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 5,
                        "newText": "BETA",
                        "expectedHash": hashlib.sha256(second.read_bytes()).hexdigest(),
                    },
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolFailure)
    body = result.body
    assert isinstance(body, RangeEditResultBody)
    assert body.paths == ("first.txt",)
    assert [change.path for change in result.changes] == ["first.txt"]
    assert first.read_text(encoding="utf-8") == "ALPHA\n"
    assert second.read_text(encoding="utf-8") == "beta\n"
    assert "Applied prefix: ['first.txt SHA-256 " in result.error
    assert hashlib.sha256(first.read_bytes()).hexdigest() in result.error


def test_range_preserves_executable_mode_and_crlf(tmp_path: Path) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "target.txt"
    target.write_bytes(b"original\r\n")
    target.chmod(0o750)
    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "target.txt",
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": "X\n",
                        "expectedHash": hashlib.sha256(target.read_bytes()).hexdigest(),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolSuccess)
    assert target.read_bytes() == b"X\r\nriginal\r\n"
    assert target.stat().st_mode & 0o777 == 0o750
    assert sorted(p.name for p in tmp_path.iterdir()) == ["target.txt"]
    assert f"SHA-256 content hash (target.txt): {hashlib.sha256(b'X\r\nriginal\r\n').hexdigest()}" in _text(result)


def test_range_preserves_lone_cr_and_reencodes_new_text(tmp_path: Path) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "cr.txt"
    original = b"one\rtwo\rthree\r"
    target.write_bytes(original)
    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "cr.txt",
                        "startLine": 2,
                        "startCharacter": 1,
                        "endLine": 2,
                        "endCharacter": 4,
                        "newText": "TWO\nX",
                        "expectedHash": hashlib.sha256(original).hexdigest(),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_bytes() == b"one\rTWO\rX\rthree\r"


def test_range_preserves_missing_final_newline(tmp_path: Path) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "no-final.txt"
    original = b"one\ntwo"
    target.write_bytes(original)
    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "no-final.txt",
                        "startLine": 2,
                        "startCharacter": 1,
                        "endLine": 2,
                        "endCharacter": 4,
                        "newText": "TWO",
                        "expectedHash": hashlib.sha256(original).hexdigest(),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_bytes() == b"one\nTWO"


def test_range_rejects_mixed_line_endings_without_writing(tmp_path: Path) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool

    target = tmp_path / "mixed.txt"
    original = b"one\r\ntwo\n"
    target.write_bytes(original)
    result = RangeEditTool().invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "mixed.txt",
                        "startLine": 2,
                        "startCharacter": 1,
                        "endLine": 2,
                        "endCharacter": 4,
                        "newText": "TWO",
                        "expectedHash": hashlib.sha256(original).hexdigest(),
                    }
                ],
            },
        ),
        context=_context(tmp_path),
        services=_VersionServices(unanswered=True),
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "mixed_line_endings"
    assert target.read_bytes() == original


@pytest.mark.parametrize("failure", [None, "replace", "concurrent_change"])
def test_edit_commit_preserves_bytes_permissions_and_concurrent_changes(tmp_path: Path, monkeypatch, failure: str | None) -> None:
    from voidcode.capabilities.files import edit_tool

    target = tmp_path / "target.txt"
    original = b"original\r\n"
    target.write_bytes(original)
    target.chmod(0o750)
    arguments = {
        "path": "target.txt",
        "oldString": "original",
        "newString": "changed",
    }
    original_replace = edit_tool.replace_file

    def fail_replace(path, content, *, expected_content):
        if failure == "concurrent_change":
            target.write_bytes(b"concurrent writer\r\n")
        else:
            raise OSError("injected replace failure")
        return original_replace(path, content, expected_content=expected_content)

    if failure is not None:
        monkeypatch.setattr(edit_tool, "replace_file", fail_replace)

    tool = edit_tool.EditTool()
    changed_hash = hashlib.sha256(b"changed\r\n").hexdigest()
    if failure is None:
        result = tool.invoke(ToolCall(tool_name="edit", arguments=arguments), context=_context(tmp_path), services=_SERVICES)
        assert isinstance(result, ToolSuccess)
        body = result.body
        assert isinstance(body, EditResultBody)
        assert body.content_hash == changed_hash
        assert f"SHA-256 content hash: {changed_hash}" in _text(result)
    else:
        with pytest.raises(OSError):
            tool.invoke(ToolCall(tool_name="edit", arguments=arguments), context=_context(tmp_path), services=_SERVICES)

    expected = b"changed\r\n" if failure is None else original if failure == "replace" else b"concurrent writer\r\n"
    assert target.read_bytes() == expected
    assert target.stat().st_mode & 0o777 == 0o750
    assert sorted(p.name for p in tmp_path.iterdir()) == ["target.txt"]


def test_edit_replace_all_preserves_result_count(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    target = tmp_path / "target.txt"
    target.write_text("old old old\n", encoding="utf-8")
    arguments = {
        "path": "target.txt",
        "oldString": "old",
        "newString": "new",
        "replaceAll": True,
    }
    result = EditTool().invoke(ToolCall(tool_name="edit", arguments=arguments), context=_context(tmp_path), services=_SERVICES)
    assert isinstance(result, ToolSuccess)
    assert target.read_text(encoding="utf-8") == "new new new\n"
    body = result.body
    assert isinstance(body, EditResultBody)
    assert body.match_count == 3


def test_edit_matches_lf_old_string_in_crlf_file_and_preserves_crlf(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    target = tmp_path / "crlf.txt"
    original = b"one\r\ntwo\r\n"
    target.write_bytes(original)
    result = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "crlf.txt", "oldString": "two", "newString": "TWO"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_bytes() == b"one\r\nTWO\r\n"
    assert hashlib.sha256(target.read_bytes()).hexdigest() in _text(result)


def test_edit_new_text_uses_the_files_crlf_ending(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    target = tmp_path / "crlf.txt"
    original = b"one\r\ntwo\r\n"
    target.write_bytes(original)
    result = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "crlf.txt", "oldString": "two\n", "newString": "new\nline\n"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_bytes() == b"one\r\nnew\r\nline\r\n"


def test_edit_preserves_lone_cr_line_endings(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    target = tmp_path / "cr.txt"
    original = b"one\rtwo\rthree\r"
    target.write_bytes(original)
    result = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "cr.txt", "oldString": "two\n", "newString": "TWO\n"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_bytes() == b"one\rTWO\rthree\r"


def test_edit_preserves_pure_lf_bytes(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    target = tmp_path / "lf.txt"
    original = b"one\ntwo\n"
    target.write_bytes(original)
    result = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "lf.txt", "oldString": "two", "newString": "TWO"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolSuccess), result
    assert target.read_bytes() == b"one\nTWO\n"


def test_edit_rejects_mixed_line_endings_without_writing(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    target = tmp_path / "mixed.txt"
    original = b"one\r\ntwo\n"
    target.write_bytes(original)
    result = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "mixed.txt", "oldString": "two", "newString": "TWO"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "mixed_line_endings"
    assert target.read_bytes() == original


def test_write_rejects_external_target_with_typed_failure(tmp_path: Path) -> None:
    from voidcode.capabilities.files.write_tool import WriteTool

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    result = WriteTool().invoke(
        ToolCall(tool_name="write", arguments={"path": str(outside), "content": "nope"}),
        context=_context(workspace),
        services=_SERVICES,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "outside_workspace"
    assert not outside.exists()


def test_write_distinguishes_invalid_path_from_outside_workspace(tmp_path: Path) -> None:
    from voidcode.capabilities.files.write_tool import WriteTool

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = WriteTool().invoke(
        ToolCall(tool_name="write", arguments={"path": "bad\x00name", "content": "x"}),
        context=_context(workspace),
        services=_SERVICES,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None
    assert result.diagnostics.details["reason"] == "invalid_path"


def test_edit_rejects_external_target_with_typed_failure(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    result = EditTool().invoke(
        ToolCall(
            tool_name="edit",
            arguments={
                "path": str(outside),
                "oldString": "secret",
                "newString": "changed",
            },
        ),
        context=_context(workspace),
        services=_SERVICES,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.details["reason"] == "outside_workspace"
    assert outside.read_text(encoding="utf-8") == "secret\n"


def test_edit_schema_requires_replacements_and_rejects_unknown_arguments(tmp_path: Path) -> None:
    from voidcode.capabilities.files.edit_tool import EditTool

    tool = EditTool()
    schema = tool.definition.input_schema
    assert schema.get("additionalProperties") is False
    assert set(as_mapping(schema.get("properties"), what="properties")) == {
        "path",
        "oldString",
        "newString",
        "replaceAll",
    }

    result = tool.invoke(
        ToolCall(
            tool_name="edit",
            arguments={"path": "target.txt", "oldString": "a", "newString": "b", "patch": "*** Begin Patch"},
        ),
        context=_context(tmp_path),
        services=_SERVICES,
    )
    assert isinstance(result, ToolFailure)
    assert result.diagnostics is not None and result.diagnostics.kind == "tool_input_validation"


def test_shared_primitives_path_and_diff(tmp_path: Path) -> None:
    from voidcode.capabilities.files.paths import (
        encode_line_endings,
        line_ending_kinds,
        normalize_line_endings,
        resolve_workspace_path,
        summarize_diff,
        to_display_path,
    )
    from voidcode.sdk.tools import Change

    sub = tmp_path / "sub"
    sub.mkdir()
    target = sub / "file.txt"
    resolved, display = resolve_workspace_path(tmp_path, "sub/file.txt")
    assert resolved == target
    assert display == "sub/file.txt"
    assert to_display_path(target, tmp_path) == "sub/file.txt"

    outside = tmp_path.parent / "outside.txt"
    resolved_out, display_out = resolve_workspace_path(tmp_path, outside)
    assert resolved_out == outside.resolve()
    assert display_out == outside.resolve().as_posix()
    assert to_display_path(outside, tmp_path) == outside.resolve().as_posix()

    with pytest.raises(ValueError, match="Path escapes workspace"):
        resolve_workspace_path(tmp_path, outside, allow_outside_workspace=False)

    diff, additions, deletions = summarize_diff(
        path="test.py",
        before="def foo():\n    return 1\n",
        after="def foo():\n    return 2\n",
    )
    assert additions == 1
    assert deletions == 1
    assert "-    return 1" in diff
    assert "+    return 2" in diff

    sample_hash = "a" * 64
    change = Change(path="sub/file.txt", operation="update", content_hash=sample_hash)
    assert change.path == "sub/file.txt"
    assert change.operation == "update"
    assert change.content_hash == sample_hash

    assert line_ending_kinds("line1\r\nline2") == frozenset({"\r\n"})
    assert line_ending_kinds("line1\nline2") == frozenset({"\n"})
    assert line_ending_kinds("line1\rline2") == frozenset({"\r"})
    assert line_ending_kinds("line1\r\nline2\n") == frozenset({"\r\n", "\n"})
    assert normalize_line_endings("a\r\nb\rc\n") == "a\nb\nc\n"
    assert encode_line_endings("a\nb\n", "\r\n") == "a\r\nb\r\n"
    assert encode_line_endings("a\nb\n", "\r") == "a\rb\r"
    assert encode_line_endings("a\nb\n", None) == "a\nb\n"


def test_read_tool_tail_reads_last_lines_and_rejects_conflicting_args(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    target = tmp_path / "log.txt"
    target.write_text("".join(f"line-{i}\n" for i in range(1, 11)), encoding="utf-8")

    tailed = read_tool.invoke(ToolCall(tool_name="read", arguments={"path": "log.txt", "tail": 3}), context=_context(tmp_path))
    assert isinstance(tailed, ToolSuccess)
    payload = tailed.body.as_payload()
    assert payload["offset"] == 8
    assert payload["line_count"] == 10
    assert [line["line"] for line in payload["lines"]] == [8, 9, 10]
    assert payload["raw_content"] == "line-8\nline-9\nline-10\n"
    assert tailed.coverage == ()

    # When tail covers the entire file from line 1, whole-file coverage and hash are preserved.
    full_tail = read_tool.invoke(ToolCall(tool_name="read", arguments={"path": "log.txt", "tail": 20}), context=_context(tmp_path))
    assert isinstance(full_tail, ToolSuccess)
    full_payload = full_tail.body.as_payload()
    assert full_payload["offset"] == 1
    assert full_payload["content_hash"] is not None
    assert len(full_tail.coverage) == 1 and full_tail.coverage[0].whole_file is True

    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    empty_tail = read_tool.invoke(ToolCall(tool_name="read", arguments={"path": "empty.txt", "tail": 5}), context=_context(tmp_path))
    assert isinstance(empty_tail, ToolSuccess)
    assert empty_tail.body.as_payload()["line_count"] == 0

    for bad_args in (
        {"path": "log.txt", "tail": 2, "offset": 1},
        {"path": "log.txt", "tail": 2, "limit": 2},
        {"path": "artifact://deadbeef", "tail": 2},
    ):
        bad = read_tool.invoke(ToolCall(tool_name="read", arguments=bad_args), context=_context(tmp_path))
        assert isinstance(bad, ToolFailure)


def test_local_uri_write_read_edit_range_edit_glob_grep(tmp_path: Path) -> None:
    plugin = create_plugin({})
    tools = {t.definition.name: t for t in plugin.tools}
    assert tools["write"].definition.supports_local_uris is True
    assert tools["edit"].definition.supports_local_uris is True
    assert tools["range_edit"].definition.supports_local_uris is True

    services = _DummyServices(local_root=tmp_path / "local-root")
    ctx = _context(tmp_path)

    # Empty local:// glob/grep succeed cleanly before the scratch directory exists.
    empty_glob = tools["glob"].invoke(ToolCall(tool_name="glob", arguments={"pattern": "*.md", "path": "local://"}), context=ctx, services=services)
    assert isinstance(empty_glob, ToolSuccess)
    assert empty_glob.body.as_payload()["matches"] == []

    empty_grep = tools["grep"].invoke(
        ToolCall(tool_name="grep", arguments={"pattern": "needle", "path": "local://"}),
        context=ctx,
        services=services,
    )
    assert isinstance(empty_grep, ToolSuccess)
    assert empty_grep.body.as_payload()["match_count"] == 0

    wrote = tools["write"].invoke(
        ToolCall(tool_name="write", arguments={"path": "local://notes/plan.md", "content": "# Draft\nneedle one\n"}),
        context=ctx,
        services=services,
    )
    assert isinstance(wrote, ToolSuccess)
    assert wrote.changes[0].scratch is True
    assert wrote.changes[0].path == "local://notes/plan.md"

    disk_file = services.session_local_dir(create=False) / "notes" / "plan.md"
    assert disk_file.read_text(encoding="utf-8") == "# Draft\nneedle one\n"

    read_full = tools["read"].invoke(ToolCall(tool_name="read", arguments={"path": "local://notes/plan.md"}), context=ctx, services=services)
    assert isinstance(read_full, ToolSuccess)
    assert read_full.body.as_payload()["content_hash"] is not None

    read_tail = tools["read"].invoke(
        ToolCall(tool_name="read", arguments={"path": "local://notes/plan.md", "tail": 1}),
        context=ctx,
        services=services,
    )
    assert isinstance(read_tail, ToolSuccess)
    assert read_tail.body.as_payload()["raw_content"] == "needle one\n"

    edited = tools["edit"].invoke(
        ToolCall(
            tool_name="edit",
            arguments={
                "path": "local://notes/plan.md",
                "oldString": "needle one",
                "newString": "needle two",
            },
        ),
        context=ctx,
        services=services,
    )
    assert isinstance(edited, ToolSuccess)
    assert edited.changes[0].scratch is True
    edited_hash = str(edited.body.as_payload()["content_hash"])

    ranged = tools["range_edit"].invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "local://notes/plan.md",
                        "expectedHash": edited_hash,
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 8,
                        "newText": "# Plan",
                    }
                ]
            },
        ),
        context=ctx,
        services=services,
    )
    assert isinstance(ranged, ToolSuccess)
    assert ranged.changes[0].scratch is True
    assert disk_file.read_text(encoding="utf-8") == "# Plan\nneedle two\n"

    mixed = tools["range_edit"].invoke(
        ToolCall(
            tool_name="range_edit",
            arguments={
                "edits": [
                    {
                        "path": "local://notes/plan.md",
                        "expectedHash": "0" * 64,
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": "X",
                    },
                    {
                        "path": "a.txt",
                        "expectedHash": "0" * 64,
                        "startLine": 1,
                        "startCharacter": 1,
                        "endLine": 1,
                        "endCharacter": 2,
                        "newText": "Y",
                    },
                ]
            },
        ),
        context=ctx,
        services=services,
    )
    assert isinstance(mixed, ToolFailure)
    assert mixed.diagnostics is not None and mixed.diagnostics.details["reason"] == "mixed_edit_scopes"

    globbed = tools["glob"].invoke(ToolCall(tool_name="glob", arguments={"pattern": "**/*.md", "path": "local://"}), context=ctx, services=services)
    assert isinstance(globbed, ToolSuccess)
    assert globbed.body.as_payload()["matches"] == ["local://notes/plan.md"]

    grepped = tools["grep"].invoke(
        ToolCall(tool_name="grep", arguments={"pattern": "needle", "path": "local://"}),
        context=ctx,
        services=services,
    )
    assert isinstance(grepped, ToolSuccess)
    assert grepped.body.as_payload()["matches"][0]["file"] == "local://notes/plan.md"

    escaped = tools["write"].invoke(
        ToolCall(tool_name="write", arguments={"path": "local://../escape.txt", "content": "bad"}),
        context=ctx,
        services=services,
    )
    assert isinstance(escaped, ToolFailure)


def test_local_resource_reader_read_enumerate_search(tmp_path: Path) -> None:
    from voidcode.capabilities.files.resource_readers import (
        enumerate_local_resources,
        read_local_resource,
        search_local_resource,
    )
    from voidcode.sdk.resources import ResourceEnumRequest, ResourceSearchRequest, ResourceUnavailable

    caller = ResourceReadCaller(
        session_id="session-test",
        workspace=tmp_path,
        revision_id="rev-test",
        run_id="run-test",
    )
    unavailable = _UriServices(local_dir=None)
    with pytest.raises(ResourceUnavailable):
        read_local_resource(ResourceReadRequest("local://"), caller, unavailable)

    local_dir = tmp_path / "local"
    services = _UriServices(local_dir=local_dir)
    empty_page = read_local_resource(ResourceReadRequest("local://"), caller, services)
    assert empty_page is not None
    assert empty_page.output.text == "No local scratch files in this session yet."

    local_dir.mkdir()
    empty_subdir = local_dir / "empty"
    empty_subdir.mkdir()
    empty_subdir_page = read_local_resource(ResourceReadRequest("local://empty"), caller, services)
    assert empty_subdir_page is not None
    assert empty_subdir_page.output.text == "No local scratch files in this session yet."
    (local_dir / "plan.md").write_text("# Plan\nstep alpha\n", encoding="utf-8")

    listed = read_local_resource(ResourceReadRequest("local://"), caller, services)
    assert listed is not None and "local://plan.md" in listed.output.text

    file_page = read_local_resource(ResourceReadRequest("local://plan.md"), caller, services)
    assert file_page is not None and "step alpha" in file_page.output.text

    enum_page = enumerate_local_resources(ResourceEnumRequest("local://"), caller, services)
    assert enum_page is not None and [entry.uri for entry in enum_page.entries] == ["local://plan.md"]

    search_matches = search_local_resource(ResourceSearchRequest("local://", "alpha"), caller, services)
    assert search_matches is not None and [(m.uri, m.text) for m in search_matches.matches] == [("local://plan.md", "step alpha")]

    with pytest.raises(ValueError, match="escapes"):
        read_local_resource(ResourceReadRequest("local://../secret"), caller, services)


def test_read_tool_routes_local_subdirectory_to_resource_reader(tmp_path: Path) -> None:
    local_dir = tmp_path / "local"
    plans_dir = local_dir / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "01-auth.md").write_text("# Auth\n", encoding="utf-8")
    seen_uris: list[str] = []

    class _LocalServices:
        def session_local_dir(self, *, create: bool = False) -> Path:
            _ = create
            return local_dir

        def read_resource(self, request: object) -> object:
            from voidcode.capabilities.files.resource_readers import read_local_resource
            from voidcode.sdk.resources import ResourceReadCaller
            from voidcode.sdk.resources import ResourceReadRequest as Req

            assert isinstance(request, Req)
            seen_uris.append(request.uri)
            return read_local_resource(
                request,
                ResourceReadCaller(session_id="s", workspace=tmp_path, revision_id="rev", run_id="run"),
                _LocalReadServices(local_dir),
            )

    class _LocalReadServices:
        def __init__(self, root: Path) -> None:
            self._root = root

        def session_local_dir(self) -> Path:
            return self._root

    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")
    result = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "local://plans"}),
        context=_context(tmp_path),
        services=_LocalServices(),  # type: ignore[arg-type]
    )
    assert seen_uris == ["local://plans"]
    assert isinstance(result, ToolSuccess)
    assert "local://plans/01-auth.md" in result.output.text  # type: ignore[union-attr]

    missing = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "local://missing.txt"}),
        context=_context(tmp_path),
        services=_LocalServices(),  # type: ignore[arg-type]
    )
    assert isinstance(missing, ToolFailure)
    assert missing.diagnostics is not None
    assert missing.diagnostics.details["reason"] == "target_not_found"
    assert "local://" in (missing.diagnostics.guidance or "")


def test_read_tool_line_numbers_opt_in_keeps_raw_content_and_respects_budget(tmp_path: Path) -> None:
    plugin = create_plugin({})
    read_tool = next(t for t in plugin.tools if t.definition.name == "read")

    target = tmp_path / "numbered.py"
    target.write_bytes(b"first = 1\r\nsecond = 2\r\nthird = 3")
    numbered = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "numbered.py", "line_numbers": True}),
        context=_context(tmp_path),
    )
    assert isinstance(numbered, ToolSuccess)
    assert isinstance(numbered.body, ReadResultBody)
    assert numbered.body.whole_file is True
    assert numbered.body.raw_content == "first = 1\r\nsecond = 2\r\nthird = 3"
    assert len(numbered.coverage) == 1 and numbered.coverage[0].whole_file is True
    assert "1: first = 1\r\n2: second = 2\r\n3: third = 3" in _text(numbered)

    # Default line_numbers=False stays un-numbered.
    plain = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "numbered.py"}),
        context=_context(tmp_path),
    )
    assert isinstance(plain, ToolSuccess)
    assert "1: first = 1" not in _text(plain)

    # tail + line_numbers preserves aligned real 1-based line numbers.
    log = tmp_path / "log.txt"
    log.write_text("".join(f"row-{i}\n" for i in range(1, 12)), encoding="utf-8")
    tailed = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "log.txt", "tail": 3, "line_numbers": True}),
        context=_context(tmp_path),
    )
    assert isinstance(tailed, ToolSuccess)
    assert isinstance(tailed.body, ReadResultBody)
    assert tailed.body.raw_content == "row-9\nrow-10\nrow-11\n"
    assert " 9: row-9\n10: row-10\n11: row-11\n" in _text(tailed)

    # Near-budget whole file clipped by line-number prefixes drops whole_file coverage honestly.
    line = "x" * 100 + "\n"
    count = MAX_RESOURCE_PAGE_BYTES // len(line)
    near = tmp_path / "near.txt"
    near.write_text(line * count, encoding="utf-8")
    clipped = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "near.txt", "line_numbers": True}),
        context=_context(tmp_path),
    )
    assert isinstance(clipped, ToolSuccess)
    assert isinstance(clipped.body, ReadResultBody)
    assert clipped.body.truncated is True
    assert clipped.body.whole_file is False
    assert clipped.body.content_hash is None
    assert clipped.body.next_offset is not None
    assert clipped.coverage == ()
    assert len(_text(clipped).encode("utf-8")) <= TOOL_OUTPUT_BYTES

    # Non-local resource URI rejects line_numbers=True visibly.
    uri_err = read_tool.invoke(
        ToolCall(tool_name="read", arguments={"path": "info://help", "line_numbers": True}),
        context=_context(tmp_path),
    )
    assert isinstance(uri_err, ToolFailure)
    assert uri_err.diagnostics is not None
    assert uri_err.diagnostics.details["reason"] == "line_numbers_uri"


def test_batch_tool_uri_and_range_edit_approval_preview(tmp_path: Path) -> None:
    from voidcode.capabilities.files.range_edit import RangeEditTool
    from voidcode.capabilities.files.resource_readers import read_tool_documentation
    from voidcode.sdk.resources import ResourceReadCaller, ResourceReadRequest

    plugin = create_plugin({})
    tools_by_name = {t.definition.name: t.definition for t in plugin.tools}

    class _DocsServices:
        def list_tools(self) -> tuple[ToolDefinition, ...]:
            return tuple(tools_by_name.values())

        def tool_definition(self, name: str) -> ToolDefinition | None:
            return tools_by_name.get(name)

        def tool_owner(self, name: str) -> str | None:
            return "files" if name in tools_by_name else None

    caller = ResourceReadCaller(session_id="s1", workspace=tmp_path, revision_id="rev-test", run_id="run-test")
    batch = read_tool_documentation(ResourceReadRequest("tool://read,write"), caller, _DocsServices())
    assert batch is not None
    assert tuple(batch.body["tool_names"]) == ("read", "write")
    raw = str(batch.body["raw_content"])
    assert "# Tool: read" in raw
    assert "\n\n---\n\n" in raw
    assert "# Tool: write" in raw

    with pytest.raises(ValueError, match="empty tool name segment"):
        read_tool_documentation(ResourceReadRequest("tool://read,"), caller, _DocsServices())
    with pytest.raises(ValueError, match="unknown or hidden tool"):
        read_tool_documentation(ResourceReadRequest("tool://read,missing"), caller, _DocsServices())

    target = tmp_path / "sample.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")
    range_tool = RangeEditTool()
    preview = range_tool.preview_approval(
        {"edits": [{"path": "sample.py", "startLine": 2, "endLine": 2, "newText": "b = 99"}]},
        tmp_path,
    )
    assert preview is not None
    assert preview.path == "sample.py"
    assert preview.before == "a = 1\nb = 2\n"
    assert preview.after == "a = 1\nb = 99\n"
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\n"
    assert range_tool.preview_approval({"edits": "invalid"}, tmp_path) is None
