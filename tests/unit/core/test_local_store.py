"""Unit tests for session-local storage (``local://``), governance, fork, and GC."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.fixtures.core_factory import governance_host, open_core_for_test, tool_snapshot
from voidcode.core import local_store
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

    assert [
        (item.session_id, item.files, item.bytes) for item in collect_orphaned_local_dirs(local_root, live_session_ids={"sess-1"}, apply=False)
    ] == [("sess-2", 2, len("# Plan\nhello"))]
    assert dst_dir.is_dir()
    if local_store._local_gc_fd_supported():
        assert [
            (item.session_id, item.files, item.bytes) for item in collect_orphaned_local_dirs(local_root, live_session_ids={"sess-1"}, apply=True)
        ] == [("sess-2", 2, len("# Plan\nhello"))]
        assert not dst_dir.exists()
    else:
        with pytest.raises(OSError, match="Cannot safely remove"):
            collect_orphaned_local_dirs(local_root, live_session_ids={"sess-1"}, apply=True)
        assert dst_dir.is_dir()

    if local_store._local_gc_fd_supported():
        delete_session_local_dir(local_root, "sess-1")
        assert not src_dir.exists()
    else:
        with pytest.raises(OSError, match="Cannot safely remove"):
            delete_session_local_dir(local_root, "sess-1")
        assert src_dir.is_dir()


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

    if local_store._local_gc_fd_supported():
        collect_state_garbage(tmp_path / "state", apply=True)
        assert not orphan_dir.exists()
    else:
        with pytest.raises(OSError, match="Cannot safely remove"):
            collect_state_garbage(tmp_path / "state", apply=True)
        assert orphan_dir.is_dir()
    assert live_dir.is_dir()


def _linked_directory(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")


def test_gc_skips_child_links_and_requires_safe_recursive_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "local"
    root.mkdir()
    (root / "orphan").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("KEEP")
    _linked_directory(root / "linked", outside)
    assert [item.session_id for item in collect_orphaned_local_dirs(root, live_session_ids=set(), apply=False)] == ["orphan"]
    if local_store._local_gc_fd_supported():
        assert [item.session_id for item in collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)] == ["orphan"]
        assert not (root / "orphan").exists() and (root / "linked").is_symlink()
        (root / "orphan").mkdir()
    monkeypatch.setattr(local_store, "_local_gc_fd_supported", lambda: False)
    with pytest.raises(OSError, match="Cannot safely remove"):
        collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)
    assert (root / "orphan").is_dir() and (root / "linked").is_symlink()
    assert (outside / "keep.txt").read_text() == "KEEP"


@pytest.mark.skipif(not local_store._local_gc_fd_supported(), reason="requires fd-safe recursive removal")
@pytest.mark.parametrize("after_open", [False, True])
def test_gc_does_not_follow_replaced_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_open: bool) -> None:
    root = tmp_path / "local"
    (root / "orphan").mkdir(parents=True)
    original_root = tmp_path / "original-root"
    outside = tmp_path / "outside"
    (outside / "unmanaged").mkdir(parents=True)
    sentinel = outside / "unmanaged" / "keep"
    sentinel.write_text("KEEP")
    real_open = os.open

    def replace_root(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path != root.name or kwargs.get("dir_fd") is None:
            return real_open(path, flags, *args, **kwargs)
        if after_open:
            descriptor = real_open(path, flags, *args, **kwargs)
            root.rename(original_root)
            _linked_directory(root, outside)
            return descriptor
        root.rename(original_root)
        _linked_directory(root, outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(local_store, "_local_gc_fd_supported", lambda: True)
    monkeypatch.setattr(local_store.os, "open", replace_root)
    with pytest.raises(OSError):
        collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)
    assert sentinel.read_text() == "KEEP"
    assert (original_root / "orphan").is_dir()


@pytest.mark.skipif(not local_store._local_gc_fd_supported(), reason="requires fd-safe recursive removal")
@pytest.mark.parametrize("linked", [False, True])
def test_gc_does_not_open_replaced_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool) -> None:
    root = tmp_path / "local"
    (root / "orphan").mkdir(parents=True)
    original = tmp_path / "original-child"
    (root / "orphan" / "original.txt").write_text("ORPHAN")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("KEEP")
    real_open = os.open

    def replace_child(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == "orphan":
            (root / "orphan").rename(original)
            if linked:
                _linked_directory(root / "orphan", outside)
            else:
                outside.rename(root / "orphan")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(local_store, "_local_gc_fd_supported", lambda: True)
    monkeypatch.setattr(local_store.os, "open", replace_child)
    with pytest.raises(OSError):
        collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)
    assert (root / "orphan" / "keep").read_text() == "KEEP"
    assert (original / "original.txt").read_text() == "ORPHAN"


@pytest.mark.skipif(not local_store._local_gc_fd_supported(), reason="requires fd-safe recursive removal")
def test_gc_never_recursively_removes_directory_substituted_after_pinning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "local"
    (root / "orphan").mkdir(parents=True)
    (root / "orphan" / "managed.txt").write_text("ORPHAN")
    original = tmp_path / "original-child"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("KEEP")
    real_clear = local_store._clear_orphan_contents

    def replace_child(descriptor: int) -> None:
        (root / "orphan").rename(original)
        outside.rename(root / "orphan")
        real_clear(descriptor)

    monkeypatch.setattr(local_store, "_clear_orphan_contents", replace_child)
    with pytest.raises(OSError, match="orphan scratch directory changed"):
        collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)
    assert (root / "orphan" / "sentinel").read_text() == "KEEP"
    # The opened original is what was eligible for reclamation, even if a
    # non-cooperating process moves it after pinning. Never clear replacement.
    assert original.is_dir()


@pytest.mark.skipif(not local_store._local_gc_fd_supported(), reason="requires fd-safe recursive removal")
def test_gc_does_not_follow_replaced_state_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = tmp_path / "state"
    root = state / "local"
    (root / "orphan").mkdir(parents=True)
    original = tmp_path / "original-parent"
    outside = tmp_path / "outside"
    (outside / "local" / "unmanaged").mkdir(parents=True)
    sentinel = outside / "local" / "unmanaged" / "keep"
    sentinel.write_text("KEEP")
    real_open = os.open

    def replace_parent(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == state:
            state.rename(original)
            _linked_directory(state, outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(local_store, "_local_gc_fd_supported", lambda: True)
    monkeypatch.setattr(local_store.os, "open", replace_parent)
    with pytest.raises(OSError):
        collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)
    assert sentinel.read_text() == "KEEP"
    assert (original / "local" / "orphan").is_dir()


@pytest.mark.parametrize("linked_root", [False, True])
def test_session_local_dir_rejects_links_before_read_create_or_copy(tmp_path: Path, linked_root: bool) -> None:
    root = tmp_path / "local"
    if linked_root:
        target = tmp_path / "external"
        (target / "s1").mkdir(parents=True)
        sentinel = target / "s1" / "keep"
        link = root
    else:
        target = root / "s2"
        target.mkdir(parents=True)
        sentinel = target / "keep"
        link = root / "s1"
    sentinel.write_text("KEEP")
    _linked_directory(link, target)
    for create in (False, True):
        with pytest.raises(OSError, match="must be a regular directory"):
            session_local_dir(root, "s1", create=create)
    with pytest.raises(OSError, match="must be a regular directory"):
        copy_session_local_dir(root, "s1", "new")
    assert sentinel.read_text() == "KEEP"
    assert not (root / "new").exists()


@pytest.mark.parametrize("destination_kind", ["symlink", "dangling_symlink", "regular"])
def test_fork_refuses_nonempty_scratch_destination(tmp_path: Path, destination_kind: str) -> None:
    root = tmp_path / "local"
    source = session_local_dir(root, "source", create=True)
    (source / "plan.md").write_text("SOURCE")
    (source / "other.md").write_text("OTHER")
    target = session_local_dir(root, "target", create=True)
    outside = tmp_path / "outside"
    dest = target / "plan.md"
    if destination_kind == "regular":
        dest.write_text("KEEP")
    else:
        if destination_kind == "symlink":
            outside.write_text("KEEP")
        try:
            dest.symlink_to(outside)
        except OSError:
            pytest.skip("file symlink unavailable")
    with pytest.raises(FileExistsError, match="fork target scratch directory must be empty"):
        copy_session_local_dir(root, "source", "target")
    assert (source / "plan.md").read_text() == "SOURCE"
    assert not (target / "other.md").exists()
    if destination_kind == "regular":
        assert dest.read_text() == "KEEP"
    else:
        assert dest.is_symlink()
        if destination_kind == "symlink":
            assert outside.read_text() == "KEEP"
        else:
            assert not outside.exists()


def test_fork_leaf_created_after_empty_check_is_not_followed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "local"
    source = session_local_dir(root, "source", create=True)
    (source / "plan.md").write_text("SOURCE")
    target = session_local_dir(root, "target", create=True)
    outside = tmp_path / "outside"
    outside.write_text("KEEP")
    # Verify symlinks are supported before installing the race hook.
    probe = target / "probe"
    try:
        probe.symlink_to(outside)
    except OSError:
        pytest.skip("file symlink unavailable")
    probe.unlink()
    real_open = Path.open

    def install_link(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == source / "plan.md":
            (target / "plan.md").symlink_to(outside)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", install_link)
    with pytest.raises(FileExistsError):
        copy_session_local_dir(root, "source", "target")
    assert outside.read_text() == "KEEP"


def test_scratch_creation_rechecks_directory_after_mkdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "local"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_text("KEEP")
    original_mode = outside.stat().st_mode
    real_mkdir = Path.mkdir

    def replace_created(path: Path, *args: Any, **kwargs: Any) -> None:
        real_mkdir(path, *args, **kwargs)
        if path == root / "s1":
            path.rmdir()
            _linked_directory(path, outside)

    monkeypatch.setattr(Path, "mkdir", replace_created)
    with pytest.raises(OSError, match="session scratch directory must be a regular directory"):
        session_local_dir(root, "s1", create=True)
    assert sentinel.read_text() == "KEEP" and outside.stat().st_mode == original_mode


def test_scratch_missing_read_and_nondirectory_refusal(tmp_path: Path) -> None:
    root = tmp_path / "local"
    assert session_local_dir(root, "missing") == root / "missing"
    assert not root.exists()
    root.write_text("NOT DIRECTORY")
    with pytest.raises(OSError, match="local scratch root must be a regular directory"):
        session_local_dir(root, "missing", create=True)
    assert root.read_text() == "NOT DIRECTORY"
    root.unlink()
    root.mkdir()
    (root / "missing").write_text("NOT DIRECTORY")
    with pytest.raises(OSError, match="session scratch directory must be a regular directory"):
        session_local_dir(root, "missing", create=False)
    assert (root / "missing").read_text() == "NOT DIRECTORY"


@pytest.mark.parametrize("missing_flag", ["O_DIRECTORY", "O_NOFOLLOW"])
def test_gc_missing_platform_flag_refuses_destructive_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_flag: str) -> None:
    root = tmp_path / "local"
    (root / "orphan").mkdir(parents=True)
    sentinel = root / "orphan" / "keep"
    sentinel.write_text("KEEP")
    monkeypatch.delattr(local_store.os, missing_flag, raising=False)
    assert [item.session_id for item in collect_orphaned_local_dirs(root, live_session_ids=set(), apply=False)] == ["orphan"]
    with pytest.raises(OSError, match="Cannot safely remove"):
        collect_orphaned_local_dirs(root, live_session_ids=set(), apply=True)
    assert sentinel.read_text() == "KEEP"
