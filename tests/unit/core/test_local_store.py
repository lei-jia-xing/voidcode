"""Unit tests for session-local storage (``local://``), governance, fork, and GC."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixtures.core_factory import governance_host, open_core_for_test, tool_snapshot
from voidcode.core.engine.governance import ToolGovernance
from voidcode.core.local_store import (
    LOCAL_DIRECTORY,
    collect_orphaned_local_dirs,
    copy_session_local_dir,
    delete_session_local_dir,
    session_local_dir,
)
from voidcode.core.plugins import EffectiveTool, PluginRuntime
from voidcode.core.storage._values import SessionOverlayRecord
from voidcode.core.storage.store import SessionRecord, SessionStatus
from voidcode.maintenance.state_gc import collect_state_garbage
from voidcode.sdk.codec import decode_tool_definition, encode_tool_definition
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.tools import ToolCall, ToolDefinition, ToolEffect, all_targets_are_local_uris, is_local_uri


def test_local_uri_helpers_and_codec_round_trip() -> None:
    assert is_local_uri("local://plan.md") is True
    assert is_local_uri("local://sub/a.md") is True
    assert is_local_uri("local://") is False
    assert is_local_uri("local://   ") is False
    assert is_local_uri("local://bad\x00name") is False
    assert is_local_uri("src/plan.md") is False

    plain = ToolDefinition(name="plain", description="Plain.")
    assert "supports_local_uris" not in encode_tool_definition(plain)
    assert decode_tool_definition(encode_tool_definition(plain)).supports_local_uris is False

    local_edit = ToolDefinition(
        name="local_edit",
        description="Edit.",
        effects=frozenset({ToolEffect.WRITE}),
        path_argument_keys=("path",),
        supports_local_uris=True,
    )
    assert encode_tool_definition(local_edit)["supports_local_uris"] is True
    assert decode_tool_definition(encode_tool_definition(local_edit)).supports_local_uris is True

    assert all_targets_are_local_uris(local_edit, {"path": "local://plan.md"}) is True
    assert all_targets_are_local_uris(local_edit, {"path": "src/app.py"}) is False
    assert all_targets_are_local_uris(local_edit, {}) is False

    batch = ToolDefinition(
        name="local_range",
        description="Range edit.",
        effects=frozenset({ToolEffect.WRITE}),
        path_argument_keys=("edits[].path",),
        supports_local_uris=True,
    )
    assert all_targets_are_local_uris(batch, {"edits": [{"path": "local://a.md"}, {"path": "local://b.md"}]}) is True
    assert all_targets_are_local_uris(batch, {"edits": [{"path": "local://a.md"}, {"path": "src/b.py"}]}) is False
    assert all_targets_are_local_uris(batch, {"edits": []}) is False


def test_local_store_containment_copy_delete_and_gc(tmp_path: Path) -> None:
    local_root = tmp_path / LOCAL_DIRECTORY
    with pytest.raises(ValueError):
        session_local_dir(local_root, "../escape", create=True)

    src_dir = session_local_dir(local_root, "sess-1", create=True)
    assert (src_dir.stat().st_mode & 0o777) == 0o700
    (src_dir / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (src_dir / "web").mkdir()
    (src_dir / "web" / "page.md").write_text("hello", encoding="utf-8")

    copy_session_local_dir(local_root, "sess-1", "sess-2")
    dst_dir = session_local_dir(local_root, "sess-2", create=False)
    assert (dst_dir / "plan.md").read_text(encoding="utf-8") == "# Plan\n"
    assert (dst_dir / "web" / "page.md").read_text(encoding="utf-8") == "hello"

    assert collect_orphaned_local_dirs(local_root, live_session_ids={"sess-1"}, apply=False) == ("sess-2",)
    assert dst_dir.is_dir()
    assert collect_orphaned_local_dirs(local_root, live_session_ids={"sess-1"}, apply=True) == ("sess-2",)
    assert not dst_dir.exists()

    delete_session_local_dir(local_root, "sess-1")
    assert not src_dir.exists()


class _Runtime(PluginRuntime):
    def __init__(self) -> None:
        self._resource_readers = {}

    def contribute_tools(self, context: ToolContext) -> dict[str, EffectiveTool]:
        _ = context
        return {}


def test_governance_allows_local_uris_under_plugin_overlay_only() -> None:
    host = governance_host()
    host.approval_mode = "ask"
    governance = ToolGovernance(host)

    local_tool = EffectiveTool(
        ToolDefinition(
            name="write",
            description="Write.",
            effects=frozenset({ToolEffect.WRITE}),
            path_argument_keys=("path",),
            supports_local_uris=True,
        ),
        None,
        "files",
        "write",
    )
    workspace_only_tool = EffectiveTool(
        ToolDefinition(name="shell_exec", description="Run.", effects=frozenset({ToolEffect.EXECUTE})),
        None,
        "exec",
        "shell_exec",
    )
    snapshot = tool_snapshot(_Runtime(), local_tool, workspace_only_tool)
    session = SessionRecord("sess-ov", ".", SessionStatus.IDLE, "rev", None, 0, 0)

    # Normal approval_mode="ask": local:// needs no approval, workspace files do.
    assert governance.needs_approval(local_tool.definition, {"path": "local://plan.md"}) is False
    assert governance.needs_approval(local_tool.definition, {"path": "README.md"}) is True

    # Plugin overlay (e.g. plan): local_tool stays visible, shell_exec hides, non-local targets denied.
    host.store.session_overlays.return_value = ("read-only",)
    host.store.session_overlay_records.return_value = (SessionOverlayRecord("plan", "read-only", None, None, 1),)
    scoped = governance._scope(snapshot, session, snapshot.catalog.bindings, None, None)
    assert set(scoped.visible) == {"write"}
    assert governance.allows_local_uri_in_overlay("sess-ov", None) is True
    assert governance.denial(ToolCall("write", {"path": "local://plan.md"}), local_tool, read_only=True, allow_local_uris=True) is None
    assert (
        governance.denial(ToolCall("write", {"path": "README.md"}), local_tool, read_only=True, allow_local_uris=True)
        == "read-only overlay allows local:// targets only"
    )

    # Core overlay or origin_readonly or policy_read_only: strictly denies everything including local://.
    host.store.session_overlay_records.return_value = (SessionOverlayRecord("core", "read-only", None, None, 1),)
    strict_scoped = governance._scope(snapshot, session, snapshot.catalog.bindings, None, None)
    assert set(strict_scoped.visible) == set()
    assert governance.allows_local_uri_in_overlay("sess-ov", None) is False
    assert governance.denial(ToolCall("write", {"path": "local://plan.md"}), local_tool, read_only=True, allow_local_uris=False) is not None

    host.store.session_overlay_records.return_value = (SessionOverlayRecord("plan", "read-only", None, None, 1),)
    assert governance.allows_local_uri_in_overlay("sess-ov", True) is False
    host.policy_read_only = True
    assert governance.allows_local_uri_in_overlay("sess-ov", None) is False


def test_core_state_gc_reclaims_orphaned_local_directories(tmp_path: Path) -> None:
    core = open_core_for_test(tmp_path)
    sid = core.create_session("live-sess").session_id
    live_dir = session_local_dir(core.state_dir / LOCAL_DIRECTORY, sid, create=True)
    (live_dir / "plan.md").write_text("keep", encoding="utf-8")
    orphan_dir = session_local_dir(core.state_dir / LOCAL_DIRECTORY, "deleted-sess", create=True)
    (orphan_dir / "plan.md").write_text("drop", encoding="utf-8")
    core.close()

    collect_state_garbage(tmp_path / "state", apply=True)
    assert live_dir.is_dir()
    assert not orphan_dir.exists()
