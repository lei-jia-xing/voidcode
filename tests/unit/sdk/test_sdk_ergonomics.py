"""Tests for plugin-author SDK ergonomics: AbortSignal, UTF-8 output bounds, paging, config & PydanticTool."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from concurrent.futures import CancelledError
from typing import ClassVar

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tests.fixtures.fake_services import FakeServices
from voidcode.core.cancellation import Cancellation
from voidcode.sdk import (
    AbortSignal,
    Arguments,
    PluginServices,
    ProviderAbortSignal,
    PydanticTool,
    ResourceEnumEntry,
    ResourceEnumRequest,
    ResourceReader,
    ResourceReadRequest,
    ResourceSchemeCaps,
    ResourceSearchMatch,
    ResourceSearchRequest,
    ResourceUnsupported,
    TextOutput,
    ToolCall,
    ToolContext,
    ToolDefinition,
    ToolEffect,
    ToolResult,
    ToolSuccess,
    bounded_text_output,
    clip_utf8_bytes,
    enumeration_page,
    own_json_object,
    parse_plugin_config,
    raise_if_cancelled,
    render_text_resource_page,
    render_text_window_page,
    search_page,
    subscribe_abort,
    wait_for_abort,
)
from voidcode.sdk._text import fuzzy_rank, truncate_utf8
from voidcode.sdk.testing import (
    MemoryArtifactStore,
    MemoryResourceReaderServices,
    make_resource_caller,
    make_tool_context,
)


def test_abort_signal_wait_callbacks_and_protocol_helpers() -> None:
    sig = AbortSignal()
    assert isinstance(sig, ProviderAbortSignal)
    assert sig.cancelled is False
    assert sig.reason is None
    assert wait_for_abort(sig, 0.01) is False

    events: list[str] = []
    unsub_dropped = subscribe_abort(sig, lambda: events.append("dropped"))
    unsub_dropped()
    unsub_kept = subscribe_abort(sig, lambda: events.append("kept"))
    assert callable(unsub_kept)

    def _cancel_soon() -> None:
        sig.set_cancelled(True, reason="user_stop")

    timer = threading.Timer(0.02, _cancel_soon)
    timer.start()
    try:
        assert wait_for_abort(sig, 1.0) is True
    finally:
        timer.cancel()

    assert sig.cancelled is True
    assert sig.reason == "user_stop"
    assert events == ["kept"]

    # Subscribing to an already-cancelled signal fires immediately once.
    subscribe_abort(sig, lambda: events.append("immediate"))
    assert events == ["kept", "immediate"]

    # Minimal custom ProviderAbortSignal without wait/on_cancel still works through helpers.
    class _MinimalSignal:
        def __init__(self) -> None:
            self._flag = False

        @property
        def cancelled(self) -> bool:
            return self._flag

        @property
        def reason(self) -> str | None:
            return None

        def set_cancelled(self, value: bool, *, reason: str | None = None) -> None:
            del reason
            self._flag = value

    minimal = _MinimalSignal()
    assert wait_for_abort(minimal, 0.01) is False
    minimal.set_cancelled(True)
    assert wait_for_abort(minimal, 0.01) is True


def test_core_cancellation_supports_wait_for_abort() -> None:
    cancel = Cancellation()
    assert wait_for_abort(cancel, 0.01) is False
    timer = threading.Timer(0.02, lambda: cancel.set_cancelled(True, reason="stop"))
    timer.start()
    try:
        assert wait_for_abort(cancel, 1.0) is True
    finally:
        timer.cancel()
    assert cancel.cancelled is True


def test_clip_utf8_bytes_and_bounded_text_output_spill() -> None:
    clipped, truncated = clip_utf8_bytes("hello", 10)
    assert (clipped, truncated) == ("hello", False)

    # Multi-byte CJK (3 bytes/char) and 4-byte emoji never split mid-codepoint.
    cjk = "中文测试🎉"
    out, was_cut = clip_utf8_bytes(cjk, 7)
    assert was_cut is True
    assert out == "中文"
    assert len(out.encode("utf-8")) <= 7

    store = MemoryArtifactStore()
    small, ref = bounded_text_output("short output", services=store, max_bytes=256)
    assert small.text == "short output"
    assert small.bounds.truncated is False
    assert ref is None

    large_text = "中文日志行\n" * 200
    bounded, artifact_ref = bounded_text_output(large_text, services=store, max_bytes=256, source="demo://log")
    assert artifact_ref is not None
    assert bounded.bounds.truncated is True
    assert bounded.bounds.partial is True
    assert bounded.bounds.reference == artifact_ref
    assert bounded.bounds.source == "demo://log"
    assert artifact_ref.uri in bounded.text
    assert len(bounded.text.encode("utf-8")) <= 256
    stored = store.read_artifact(artifact_ref.sha256, offset=0, limit=100_000)
    assert stored.text == large_text


def test_resource_page_window_and_enum_pattern_helpers() -> None:
    # Window renderer supports pre-sliced remote pages without holding the full document.
    page = render_text_window_page(
        uri="demo://host/file.log",
        text="line-20\nline-21\n",
        resource_type="demo_file",
        offset=20,
        limit=2,
        has_more_remote=True,
        extra_body={"host": "alpha"},
    )
    assert page.body["offset"] == 20
    assert page.body["next_offset"] == 22
    assert page.body["truncated"] is True
    assert page.body["partial"] is True
    assert page.body["host"] == "alpha"
    assert isinstance(page.output, TextOutput)
    assert "Next offset: 22" in page.output.text

    full_page = render_text_resource_page(
        uri="demo://doc",
        text="a\nb\nc\n",
        resource_type="demo_doc",
        offset=2,
        limit=1,
    )
    assert full_page.body["raw_content"] == "b\n"
    assert full_page.body["line_count"] == 3
    assert full_page.body["next_offset"] == 3

    # Pattern pushdown via enumeration_page(apply_pattern=True) + optional unknown total_count=None.
    entries = (
        ResourceEnumEntry("demo://a.txt"),
        ResourceEnumEntry("demo://b.log"),
        ResourceEnumEntry("demo://sub/c.log"),
    )
    req = ResourceEnumRequest(uri="demo://", pattern="*.log", limit=10)
    filtered = enumeration_page(req, entries, apply_pattern=True)
    assert [e.uri for e in filtered.entries] == ["demo://b.log", "demo://sub/c.log"]
    assert filtered.total_count == 2

    capped = enumeration_page(req, entries, total_count=None, apply_pattern=True)
    assert capped.total_count is None

    # search_page force_truncated honors upstream truncation even when page fits under limit.
    sp = search_page(
        ResourceSearchRequest("demo://", pattern="x"),
        (ResourceSearchMatch("demo://b.log", "hit x", line=4),),
        force_truncated=True,
    )
    assert sp.truncated is True
    assert sp.next_offset is None

    # ResourceSchemeCaps validates pattern_filter requires enumerable=True.
    with pytest.raises(ValueError, match="pattern_filter requires enumerable=True"):
        ResourceSchemeCaps(
            scheme="demo",
            enumerable=False,
            searchable=False,
            line_paging=False,
            byte_paging=False,
            detail="invalid",
            pattern_filter=True,
        )

    # raise_if_cancelled honors AbortSignal.
    cancelled_caller = make_resource_caller(abort_signal=AbortSignal(cancelled=True))
    with pytest.raises(CancelledError):
        raise_if_cancelled(cancelled_caller)


def test_strict_plugin_config_accepts_frozen_json_containers() -> None:
    class Config(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        rules: list[dict[str, list[int]]]

    rules = [{"limits": [1, 2]}]
    assert parse_plugin_config(own_json_object({"rules": rules}), "demo", Config).rules == rules
    assert parse_plugin_config({"rules": [own_json_object(rules[0])]}, "demo", Config).rules == rules
    with pytest.raises(ValidationError):
        parse_plugin_config({"rules": [{"limits": ["1"]}]}, "demo", Config)


def test_parse_plugin_config_and_pydantic_tool_auto_schema() -> None:
    class _Cfg(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        timeout: int = Field(default=10, ge=1)

    parsed = parse_plugin_config({"providers": {"openai": {"api_key": "secret"}}, "timeout": 25}, "demo", _Cfg)
    assert parsed.timeout == 25

    with pytest.raises(ValueError, match="unsupported keys"):
        parse_plugin_config({"bogus": 1}, "demo", _Cfg)

    with pytest.raises(ValidationError):
        parse_plugin_config({"timeout": 0}, "demo", _Cfg)

    class _EchoArgs(Arguments):
        message: str = Field(min_length=1)

    class _EchoTool(PydanticTool[_EchoArgs]):
        args_model = _EchoArgs
        definition: ClassVar[ToolDefinition] = ToolDefinition(
            name="echo_demo",
            description="Echo a message.",
            effects=frozenset({ToolEffect.READ}),
        )

        def invoke_args(self, args: _EchoArgs, *, context: ToolContext, services: PluginServices) -> ToolResult:
            del context, services
            return ToolSuccess(self.definition.name, TextOutput(args.message))

    assert _EchoTool.definition.input_schema["type"] == "object"
    properties = _EchoTool.definition.input_schema["properties"]
    assert isinstance(properties, Mapping) and "message" in properties
    tool = _EchoTool()
    res = tool.invoke(ToolCall("echo_demo", {"message": "hi"}), context=make_tool_context(), services=FakeServices())
    assert isinstance(res, ToolSuccess)
    assert isinstance(res.output, TextOutput)
    assert res.output.text == "hi"


def test_fake_services_exposes_only_registered_visible_tools() -> None:
    visible = ToolDefinition("visible", "Visible tool")
    hidden = ToolDefinition("hidden", "Hidden tool")
    services = FakeServices(tool_definitions={"visible": visible, "hidden": hidden}, unavailable_tools={"hidden"})
    assert services.list_tools() == (visible,)
    assert services.tool_definition("visible") is visible
    assert services.tool_definition_status("visible") == "visible"
    assert services.tool_owner("visible") == services.owner
    assert services.tool_definition_status("hidden") == "invisible"
    assert services.tool_definition_status("absent") == "unknown"
    for name in ("hidden", "absent"):
        assert services.tool_definition(name) is services.tool_owner(name) is None


def test_sdk_testing_memory_doubles_dispatch_reader_without_core() -> None:
    reader = ResourceReader(
        scheme="demo",
        handler=lambda req, caller, services: render_text_resource_page(
            uri=req.uri,
            text=f"owner={services.owner}\n",
            resource_type="demo",
            offset=req.offset,
            limit=req.limit,
        ),
        enumerate=lambda req, caller, services: enumeration_page(
            req,
            (ResourceEnumEntry("demo://one"), ResourceEnumEntry("demo://two.log")),
            apply_pattern=True,
        ),
        line_paging=True,
        pattern_filter=True,
        detail="Demo reader",
    )
    store = MemoryArtifactStore(readers=(reader,), owner="demo-plugin")
    page = store.read_resource(ResourceReadRequest("demo://one"))
    assert page is not None
    assert isinstance(page.output, TextOutput)
    assert "owner=demo-plugin" in page.output.text

    enum_page = store.enumerate_resource(ResourceEnumRequest("demo://", pattern="*.log"))
    assert enum_page is not None
    assert [e.uri for e in enum_page.entries] == ["demo://two.log"]

    reader_services = MemoryResourceReaderServices(owner="demo-plugin", read_only=True)
    assert reader_services.session_read_only() is True
    assert reader_services.get_state() == (None, 0)


def test_lazy_enumeration_filters_before_paging_and_only_reads_one_match_ahead() -> None:
    def entries():
        yield ResourceEnumEntry("demo://skip")
        yield ResourceEnumEntry("demo://1.py")
        yield ResourceEnumEntry("demo://2.py")
        yield ResourceEnumEntry("demo://3.py")
        pytest.fail("enumeration drained later pages")

    page = enumeration_page(ResourceEnumRequest("demo://", pattern="*.py", offset=2, limit=1), entries(), apply_pattern=True)
    assert page.entries == (ResourceEnumEntry("demo://2.py"),)
    assert page.next_offset == 3
    assert page.total_count is None


def test_search_matches_addressed_lines_and_checks_cancellation_between_matches() -> None:
    signal = AbortSignal()
    caller = make_resource_caller(abort_signal=signal)
    request = ResourceSearchRequest("demo://", "a.b", ignore_case=True)
    matches = request.matching_lines("axb\r\nA.B\na.b", caller, uri="demo://sample")
    assert next(matches) == ResourceSearchMatch("demo://sample", "A.B", line=2)
    signal.set_cancelled(True)
    with pytest.raises(CancelledError):
        next(matches)
    assert ResourceSearchRequest("demo://", "a.b", regex=True).compile_pattern().search("axb")
    with pytest.raises(ValueError, match="invalid resource search pattern"):
        ResourceSearchRequest("demo://", "[", regex=True).compile_pattern()


@pytest.mark.parametrize("text", ["", "only captured line\n"])
def test_partial_resource_page_has_a_reason_without_fabricating_a_cursor(text: str) -> None:
    reason = "Remote capture reached its byte limit."
    page = render_text_resource_page(uri="demo://logs", resource_type="logs", text=text, partial_reason=reason)
    assert isinstance(page.output, TextOutput)
    assert page.output.bounds.partial and page.output.bounds.truncated
    assert page.body["partial_reason"] == reason and reason in page.output.text
    assert page.body["raw_content"] == text and page.body["next_offset"] is None


def test_matching_lines_streams_a_window_and_rejects_oversized_matches() -> None:
    caller = make_resource_caller()
    request = ResourceSearchRequest("demo://doc", "x")
    lines = iter(("other", "x", "x" * 50000))
    matches = request.matching_lines(lines, caller, start=8)
    assert next(matches) == ResourceSearchMatch("demo://doc", "x", line=9)
    with pytest.raises(ResourceUnsupported, match="line 10"):
        next(matches)


def test_utf8_budget_includes_marker_and_never_splits_a_character() -> None:
    assert clip_utf8_bytes("é" * 10, 5) == ("éé", True)
    assert truncate_utf8("中文", 6, suffix="…") == "中文"
    assert truncate_utf8("中文!", 6, suffix="…") == "中…"
    assert truncate_utf8("中文", 4, suffix="省略") == "省"
    assert truncate_utf8("中文", 2, suffix="…") == ""
    assert truncate_utf8("中文", 0) == ""


def test_fuzzy_rank_counts_start_and_skipped_characters_after_casefolding() -> None:
    assert fuzzy_rank("A_B-c", "BC") == (2, 1, 5)
    assert fuzzy_rank("Straße", "Se") == (0, 5, 7)
    assert fuzzy_rank("ß", "ss") == (0, 0, 2)
    assert fuzzy_rank("ABC", "") == (0, 0, 3)
    assert fuzzy_rank("ABC", "ba") is None
