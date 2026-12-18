"""Resource-reader boundaries through a real runtime, store, and artifact bytes.

A throwaway third-party plugin registers its own scheme against the real
files plugin: no read edits, provider-owner leases, distinct absence vs
failure outcomes, and bounded shared paging.
"""

from __future__ import annotations

import os
import sys
import textwrap
from pathlib import Path

import pytest

from tests.fixtures.core_factory import readonly_services
from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.core.services import RuntimeServices
from voidcode.core.storage.store import SqliteStore
from voidcode.sdk.codec import decode_tool_result, encode_tool_result
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import (
    ResourceContractError,
    ResourceEnumRequest,
    ResourceReadRequest,
    ResourceSearchRequest,
    ResourceUnavailable,
    ResourceUnsupported,
)
from voidcode.sdk.tools import TextOutput, ToolCall, ToolFailure, ToolResult, ToolSuccess

FILES_ROOT = Path("src/voidcode/plugins/files").resolve()

_MEMO_PLUGIN = """\
from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin
from voidcode.sdk.resources import (
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReadRequest,
    ResourceReader,
    ResourceReaderServices,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
)
from voidcode.sdk.services import QueryUnavailable
from voidcode.sdk.tools import OutputBounds, TextOutput


def check_cancel(caller: ResourceReadCaller) -> None:
    signal = caller.abort_signal
    assert signal is not None
    signal.set_cancelled(True)
    signal.set_cancelled(False)
    assert signal.cancelled


def memo_handler(request: ResourceReadRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourcePage | None:
    name = request.uri[len("memo://"):]
    if name == "cancel-reset":
        check_cancel(caller)
    if not name:
        raise ValueError("memo://<name> requires a name")
    if name == "missing":
        return None
    if name == "boom":
        raise RuntimeError("memo backend exploded")
    if name == "badshape":
        return {"not": "a page"}  # type: ignore[return-value]
    if name == "peer-gone":
        raise QueryUnavailable("peer query gone")
    state, version = services.get_state("session")
    assert services.owner == "memo", services.owner
    return ResourcePage(
        output=TextOutput(f"memo {name} v{version} state={state}", bounds=OutputBounds()),
        body={"path": request.uri, "type": "memo", "name": name},
    )


def memo_enumerate(request: ResourceEnumRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceEnumPage | None:
    if request.uri == "memo://missing":
        return None
    if request.uri == "memo://cancel-reset":
        check_cancel(caller)
    if request.uri == "memo://boom":
        raise RuntimeError("memo enumeration exploded")
    if request.uri == "memo://badshape":
        return {"not": "a page"}  # type: ignore[return-value]
    if request.uri == "memo://outside":
        return ResourceEnumPage((ResourceEnumEntry("other://hidden"),), next_offset=None)
    if request.uri == "memo://too-many":
        return ResourceEnumPage(
            entries=(ResourceEnumEntry("memo://first"), ResourceEnumEntry("memo://second")),
            next_offset=request.offset + 2,
        )
    if request.uri == "memo://stuck":
        return ResourceEnumPage(entries=(), next_offset=request.offset)
    if request.uri == "memo://empty":
        return ResourceEnumPage(entries=(), next_offset=None, total_count=0)

    if request.uri == "memo://foreign-session":
        services.read_session_history("session-other")
    _state, version = services.get_state("session")
    return ResourceEnumPage(
        entries=(ResourceEnumEntry(uri=f"memo://{caller.session_id}", label=f"{services.owner}-v{version}"),),
        next_offset=None,
        total_count=1,
    )


def memo_search(request: ResourceSearchRequest, caller: ResourceReadCaller, services: ResourceReaderServices) -> ResourceSearchPage | None:
    if request.uri == "memo://cancel-reset":
        check_cancel(caller)
    if request.uri == "memo://missing":
        return None
    if request.uri == "memo://boom":
        raise RuntimeError("memo search exploded")
    if request.uri == "memo://badshape":
        return {"not": "a page"}  # type: ignore[return-value]
    if request.uri == "memo://outside":
        return ResourceSearchPage((ResourceSearchMatch("other://hidden", "hidden"),), next_offset=None)
    if request.uri == "memo://too-many":
        return ResourceSearchPage(
            matches=(
                ResourceSearchMatch("memo://first", "first"),
                ResourceSearchMatch("memo://second", "second"),
            ),
            next_offset=request.offset + 2,
        )
    if request.uri == "memo://stuck":
        return ResourceSearchPage(matches=(), next_offset=request.offset)

    return ResourceSearchPage(
        matches=(ResourceSearchMatch(uri=f"memo://{caller.session_id}", text=f"{request.pattern} in {caller.session_id}", line=1),),
        next_offset=None,
    )


def plain_handler(request, caller, services):
    return None


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    del config
    return Plugin(
        resource_readers=(
            ResourceReader(
                scheme="memo",
                handler=memo_handler,
                inventory_uri="memo://",
                detail="session-scoped memo resources",
                enumerate=memo_enumerate,
                search=memo_search,
            ),
            ResourceReader("plain", plain_handler, detail="Plain reads only."),
        )
    )
"""


@pytest.fixture
def harness(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    memo_root = tmp_path / "memo_plugin"
    memo_root.mkdir()
    (memo_root / "__init__.py").write_text(textwrap.dedent(_MEMO_PLUGIN), encoding="utf-8")
    with SqliteStore(tmp_path / "store.db") as store:
        revision = store.put_revision({"resource": "test"})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session("session-resource", str(workspace), revision)
        store.create_session("session-other", str(workspace), revision)
        with PluginRuntime(
            (
                PluginSource(root=FILES_ROOT, plugin_id="files"),
                PluginSource(root=memo_root, plugin_id="memo"),
            ),
            workspace=workspace,
            revision_id=revision,
            store=store,
            artifacts_dir=tmp_path / "artifacts",
        ) as runtime:
            context = ToolContext(
                workspace=workspace,
                session_id="session-resource",
                run_id="run-resource",
                invocation_id="inv-resource",
                revision_id=revision,
                actor="model",
            )
            yield runtime, store, context


def _read(harness, path: str, **arguments: object) -> ToolResult:
    runtime, _store, context = harness
    return runtime.invoke(ToolCall(tool_name="read", arguments={"path": path, **arguments}), context=context).result


def _grep(harness, path: str, **arguments: object) -> ToolResult:
    runtime, _store, context = harness
    return runtime.invoke(ToolCall(tool_name="grep", arguments={"path": path, **arguments}), context=context).result


def _glob(harness, path: str, *, pattern: str = "*", **arguments: object) -> ToolResult:
    runtime, _store, context = harness
    return runtime.invoke(ToolCall(tool_name="glob", arguments={"path": path, "pattern": pattern, **arguments}), context=context).result


def _spill(harness, data: bytes, *, media_type: str = "text/plain"):
    runtime, _store, context = harness
    lease = runtime._open_lease(
        owner="files",
        session_id=context.session_id,
        run_id=context.run_id,
        invocation_id="inv-spill",
        readonly=False,
        actor="model",
        internal_work=True,
    )
    try:
        return RuntimeServices(runtime, lease).spill_artifact(data, media_type=media_type)
    finally:
        runtime._revoke_lease(lease)


@pytest.fixture
def reader(harness):
    runtime, _store, context = harness
    with readonly_services(runtime, context, owner="memo") as (_, services):
        yield services


def test_third_party_scheme_reads_through_unmodified_read_with_owner_state(harness) -> None:
    result = _read(harness, "memo://hello")
    assert isinstance(result, ToolSuccess)
    output = result.output
    assert isinstance(output, TextOutput)
    assert "memo hello v0 state=None" in output.text
    assert result.coverage == ()


def test_capability_discovery_enumeration_and_search_are_caller_scoped(harness) -> None:
    runtime, _store, context = harness
    capabilities = runtime.resource_capabilities()
    capabilities_by_scheme = {caps.scheme: caps for caps in capabilities}
    assert [caps.scheme for caps in capabilities] == ["artifact", "info", "local", "memo", "plain", "tool", "transcript"]
    assert not capabilities_by_scheme["plain"].searchable
    assert not capabilities_by_scheme["plain"].enumerable
    assert capabilities_by_scheme["plain"].detail == "Plain reads only."
    assert capabilities_by_scheme["artifact"].searchable is True
    assert capabilities_by_scheme["memo"].inventory_uri == "memo://"

    with readonly_services(runtime, context, owner="memo") as (_, services):
        assert services.resource_capabilities() == capabilities
        page = services.enumerate_resource(ResourceEnumRequest(uri="memo://scope", limit=10))
        assert page is not None and len(page.entries) == 1
        assert page.entries[0].uri == "memo://session-resource"
        assert page.entries[0].label == "memo-v0"
        matches = services.search_resource(ResourceSearchRequest(uri="memo://scope", pattern="needle"))
        assert matches is not None and len(matches.matches) == 1
        assert matches.matches[0].uri == "memo://session-resource"
        assert matches.matches[0].text == "needle in session-resource"
        with pytest.raises(PermissionError, match="only for this session"):
            services.enumerate_resource(ResourceEnumRequest(uri="memo://foreign-session"))

    other_context = ToolContext(
        workspace=context.workspace,
        session_id="session-other",
        run_id="run-other",
        invocation_id="inv-other",
        revision_id=context.revision_id,
        actor="model",
    )
    with readonly_services(runtime, other_context, owner="memo") as (_, other_services):
        page = other_services.enumerate_resource(ResourceEnumRequest(uri="memo://scope"))
        assert page is not None and page.entries[0].uri == "memo://session-other"
        matches = other_services.search_resource(ResourceSearchRequest(uri="memo://scope", pattern="needle"))
        assert matches is not None and matches.matches[0].uri == "memo://session-other"


@pytest.mark.parametrize("operation", ["read", "enumerate", "search"])
def test_resource_reader_cannot_clear_caller_cancellation(harness, operation: str) -> None:
    runtime, _store, context = harness
    with readonly_services(runtime, context, owner="memo") as (lease, services):
        cancel_event = runtime.cancel_event_for(lease)
        uri = "memo://cancel-reset"
        if operation == "read":
            page = services.read_resource(ResourceReadRequest(uri=uri))
        elif operation == "enumerate":
            cancel_event.set()
            page = services.enumerate_resource(ResourceEnumRequest(uri=uri))
        else:
            page = services.search_resource(ResourceSearchRequest(uri=uri, pattern="needle"))
        assert page is not None
        assert cancel_event.is_set()


@pytest.mark.parametrize("uri", ["transcript://session-resource", "plain://scope"])
def test_readers_reject_unsupported_paging_before_dispatch(reader: RuntimeServices, uri: str) -> None:
    with pytest.raises(ResourceUnsupported, match="line paging"):
        reader.read_resource(ResourceReadRequest(uri=uri, offset=2))
    with pytest.raises(ResourceUnsupported, match="line paging"):
        reader.read_resource(ResourceReadRequest(uri=uri, limit=5))
    with pytest.raises(ResourceUnsupported, match="byte paging"):
        reader.read_resource(ResourceReadRequest(uri=uri, byte_offset=0))


def test_resource_enumeration_and_search_preserve_failure_distinctions(reader: RuntimeServices) -> None:
    with pytest.raises(ResourceUnavailable):
        reader.enumerate_resource(ResourceEnumRequest(uri="unknown://scope"))
    with pytest.raises(ResourceUnsupported):
        reader.enumerate_resource(ResourceEnumRequest(uri="plain://scope"))
    with pytest.raises(ResourceUnavailable):
        reader.search_resource(ResourceSearchRequest(uri="unknown://scope", pattern="x"))
    with pytest.raises(ResourceUnsupported):
        reader.search_resource(ResourceSearchRequest(uri="plain://scope", pattern="x"))
    with pytest.raises(ResourceUnsupported, match="line paging"):
        reader.read_resource(ResourceReadRequest(uri="memo://scope", offset=2))
    with pytest.raises(ResourceUnsupported, match="byte paging"):
        reader.read_resource(ResourceReadRequest(uri="memo://scope", byte_offset=0))

    assert reader.enumerate_resource(ResourceEnumRequest(uri="memo://missing")) is None
    empty = reader.enumerate_resource(ResourceEnumRequest(uri="memo://empty"))
    assert empty is not None and empty.entries == () and empty.total_count == 0
    with pytest.raises(RuntimeError, match="memo enumeration exploded"):
        reader.enumerate_resource(ResourceEnumRequest(uri="memo://boom"))
    with pytest.raises(ResourceContractError, match="ResourceEnumPage"):
        reader.enumerate_resource(ResourceEnumRequest(uri="memo://badshape"))
    with pytest.raises(ResourceContractError, match="outside its scheme"):
        reader.enumerate_resource(ResourceEnumRequest(uri="memo://outside"))

    assert reader.search_resource(ResourceSearchRequest(uri="memo://missing", pattern="x")) is None
    with pytest.raises(RuntimeError, match="memo search exploded"):
        reader.search_resource(ResourceSearchRequest(uri="memo://boom", pattern="x"))
    with pytest.raises(ResourceContractError, match="ResourceSearchPage"):
        reader.search_resource(ResourceSearchRequest(uri="memo://badshape", pattern="x"))
    with pytest.raises(ResourceContractError, match="outside its scheme"):
        reader.search_resource(ResourceSearchRequest(uri="memo://outside", pattern="x"))


def test_resource_enumeration_rejects_over_requested_item_count(reader: RuntimeServices) -> None:
    request = ResourceEnumRequest(uri="memo://too-many", limit=1)
    with pytest.raises(ResourceContractError, match="requested limit"):
        reader.enumerate_resource(request)


def test_resource_search_rejects_over_requested_item_count(reader: RuntimeServices) -> None:
    request = ResourceSearchRequest(uri="memo://too-many", pattern="needle", limit=1)
    with pytest.raises(ResourceContractError, match="requested limit"):
        reader.search_resource(request)


def test_resource_enumeration_rejects_non_advancing_cursor(reader: RuntimeServices) -> None:
    request = ResourceEnumRequest(uri="memo://stuck", offset=2)
    with pytest.raises(ResourceContractError, match="non-advancing"):
        reader.enumerate_resource(request)


def test_resource_search_rejects_non_advancing_cursor(reader: RuntimeServices) -> None:
    request = ResourceSearchRequest(uri="memo://stuck", pattern="needle", offset=2)
    with pytest.raises(ResourceContractError, match="non-advancing"):
        reader.search_resource(request)


def test_duplicate_scheme_admission_rejected_naming_both_owners(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root in (first, second):
        root.mkdir()
        (root / "__init__.py").write_text(textwrap.dedent(_MEMO_PLUGIN), encoding="utf-8")
    with (
        SqliteStore(tmp_path / "store.db") as store,
        pytest.raises(ValueError, match="Duplicate resource scheme 'memo' registered by second and first"),
    ):
        PluginRuntime(
            (
                PluginSource(root=first, plugin_id="first"),
                PluginSource(root=second, plugin_id="second"),
            ),
            workspace=workspace,
            revision_id="rev-duplicate",
            store=store,
        )


def test_unknown_scheme_unknown_resource_and_backend_failure_stay_distinct(harness) -> None:
    unknown = _read(harness, "nosuch://x")
    assert isinstance(unknown, ToolFailure)
    assert "unsupported resource URI: nosuch://x" in unknown.error

    missing = _read(harness, "memo://missing")
    assert isinstance(missing, ToolFailure)
    assert "memo://missing" in (missing.error or "")
    assert "no such resource" in (missing.error or "")

    boom = _read(harness, "memo://boom")
    assert isinstance(boom, ToolFailure)
    assert "memo backend exploded" in boom.error
    assert "unsupported resource URI" not in boom.error


def test_handler_query_unavailable_is_provider_failure_not_unknown_scheme(harness) -> None:
    result = _read(harness, "memo://peer-gone")
    assert isinstance(result, ToolFailure)
    assert "peer query gone" in result.error
    assert "unsupported resource URI" not in result.error


def test_malformed_page_is_contract_error_not_absence(harness) -> None:
    result = _read(harness, "memo://badshape")
    assert isinstance(result, ToolFailure)
    assert "must answer with a ResourcePage or None" in result.error


def test_byte_args_refused_for_files_and_non_byte_schemes(harness, tmp_path: Path) -> None:
    runtime, _store, context = harness
    target = context.workspace / "plain.txt"
    target.write_text("plain\n", encoding="utf-8")
    refused = _read(harness, "plain.txt", byte_offset=0)
    assert isinstance(refused, ToolFailure)
    assert "byte_offset and byte_limit require" in (refused.error or "")

    tool_refused = _read(harness, "tool://read", byte_offset=0)
    assert isinstance(tool_refused, ToolFailure)
    assert "does not support byte paging" in tool_refused.error


def test_missing_artifact_is_absence_while_unreadable_bytes_propagate(harness) -> None:
    runtime, _store, context = harness
    missing = _read(harness, "artifact://" + "0" * 64)
    assert isinstance(missing, ToolFailure)
    assert missing.error.endswith(": no such resource")

    if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("chmod(0o000) unreadability needs a POSIX filesystem enforced for non-root users")
    reference = _spill(harness, b"secret\n")
    blob = next(iter((context.workspace.parent / "artifacts").glob(reference.sha256)))
    blob.chmod(0o000)
    try:
        with blob.open("rb"):
            pass
    except OSError:
        enforceable = True
    else:
        enforceable = False
    try:
        if not enforceable:
            pytest.skip("filesystem does not enforce chmod(0o000) unreadability here")
        unreadable = _read(harness, reference.uri)
    finally:
        blob.chmod(0o600)
    assert isinstance(unreadable, ToolFailure)
    assert "no such resource" not in unreadable.error
    assert "Permission denied" in unreadable.error


@pytest.mark.parametrize(("tool", "arguments"), [("read", {"offset": 50000, "limit": 2000}), ("grep", {"pattern": "absent"})])
def test_mid_read_cancellation_stops_shared_paging(harness, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, object]) -> None:
    runtime, _store, context = harness
    reference = _spill(harness, b"a\n" * 60000)
    calls: list[int] = []
    from voidcode.core.services import RuntimeServices as _RuntimeServices

    original_read_artifact = _RuntimeServices.read_artifact

    def _flipping_read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536):  # type: ignore[no-untyped-def]
        calls.append(offset)
        if len(calls) >= 2:
            parent = next(
                lease
                for lease in self._runtime._active_leases.values()
                if lease.identity.owner == "files" and lease.identity.invocation_id == "inv-cancel-mid"
            )
            self._runtime.cancel_event_for(parent).set()
        return original_read_artifact(self, sha256, offset=offset, limit=limit)

    monkeypatch.setattr(_RuntimeServices, "read_artifact", _flipping_read_artifact)
    result = runtime.invoke(
        ToolCall(tool_name=tool, arguments={"path": reference.uri, **arguments}),
        context=ToolContext(
            workspace=context.workspace,
            session_id=context.session_id,
            run_id=context.run_id,
            invocation_id="inv-cancel-mid",
            revision_id=context.revision_id,
            actor="model",
        ),
    ).result
    assert isinstance(result, ToolFailure)
    assert result.error == f"{tool} cancelled"
    assert len(calls) == 2


def test_disabled_provider_removes_scheme_with_no_fallback(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with SqliteStore(tmp_path / "store.db") as store:
        revision = store.put_revision({"resource": "disabled"})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session("session-disabled", str(workspace), revision)
        with PluginRuntime(
            (PluginSource(root=FILES_ROOT, plugin_id="files"),),
            workspace=workspace,
            revision_id=revision,
            store=store,
            artifacts_dir=tmp_path / "artifacts",
        ) as runtime:
            context = ToolContext(
                workspace=workspace,
                session_id="session-disabled",
                run_id="run-disabled",
                invocation_id="inv-disabled",
                revision_id=revision,
                actor="model",
            )
            for name, args in (("read", {}), ("glob", {"pattern": "*"}), ("grep", {"pattern": "hello"})):
                result = runtime.invoke(ToolCall(name, {"path": "memo://hello", **args}), context=context).result
                assert isinstance(result, ToolFailure) and result.diagnostics is not None
                assert result.diagnostics.details["reason"] == "unsupported_resource_uri"


def test_files_plugin_is_the_only_resource_dispatcher(tmp_path: Path) -> None:
    """Without `files`, schemes still dispatch in Core but no tool can reach them."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    memo_root = tmp_path / "memo_plugin"
    memo_root.mkdir()
    (memo_root / "__init__.py").write_text(textwrap.dedent(_MEMO_PLUGIN), encoding="utf-8")
    with SqliteStore(tmp_path / "store.db") as store:
        revision = store.put_revision({"resource": "no-files"})
        store.record_workspace_revision(str(workspace), revision)
        store.create_session("session-resource", str(workspace), revision)
        with PluginRuntime(
            (PluginSource(root=memo_root, plugin_id="memo"),),
            workspace=workspace,
            revision_id=revision,
            store=store,
            artifacts_dir=tmp_path / "artifacts",
        ) as runtime:
            assert "read" not in runtime.tool_bindings
            context = ToolContext(
                workspace=workspace,
                session_id="session-resource",
                run_id="run-resource",
                invocation_id="inv-resource",
                revision_id=revision,
                actor="model",
            )
            with pytest.raises(ValueError, match="Unknown tool"):
                runtime.invoke(ToolCall(tool_name="read", arguments={"path": "memo://hello"}), context=context)
            # The scheme itself is still registered: the coupling is the missing tool.
            with readonly_services(runtime, context, owner="memo") as (_, services):
                page = services.read_resource(ResourceReadRequest(uri="memo://hello"))
            assert page is not None
            assert page.body["type"] == "memo"


def test_glob_filters_a_bounded_resource_page_and_preserves_the_source_cursor(harness) -> None:
    first = _glob(harness, "info://", pattern="serv*", limit=1)
    assert isinstance(first, ToolSuccess) and first.body is not None
    assert first.body.as_payload()["matches"] == []
    assert first.output.bounds.truncated
    assert "offset=2" in first.output.text
    replayed = decode_tool_result(encode_tool_result(first))
    assert isinstance(replayed, ToolSuccess) and replayed.body is not None
    cursor = replayed.body.as_payload()["next_offset"]
    assert cursor == 2
    hit = _glob(harness, "info://", pattern="serv*", offset=cursor, limit=1)
    assert isinstance(hit, ToolSuccess) and hit.body is not None
    assert hit.body.as_payload()["matches"] == ["info://services"]
    assert "info://services" in hit.output.text
    assert hit.body.as_payload()["next_offset"] == 3
    last = _glob(harness, "info://", offset=3)
    assert isinstance(last, ToolSuccess) and last.body is not None
    assert "next_offset" not in last.body.as_payload()
    assert last.output.bounds.partial and not last.output.bounds.truncated


@pytest.mark.parametrize(
    ("uri", "reason"),
    [
        ("unknown://", "unsupported_resource_uri"),
        ("plain://", "resource_operation_unsupported"),
        ("memo://missing", "target_not_found"),
        ("memo://badshape", "resource_contract_violation"),
        ("memo://outside", "resource_contract_violation"),
        ("memo://stuck", "resource_contract_violation"),
        ("memo://foreign-session", "resource_access_denied"),
    ],
)
def test_glob_distinguishes_resource_failures(harness, uri: str, reason: str) -> None:
    failure = _glob(harness, uri)
    assert isinstance(failure, ToolFailure) and failure.diagnostics is not None
    assert failure.diagnostics.details["reason"] == reason


def test_glob_distinguishes_empty_enumeration_handler_errors_and_filesystem_options(harness) -> None:
    empty = _glob(harness, "memo://empty")
    assert isinstance(empty, ToolSuccess) and empty.body is not None
    assert empty.body.as_payload()["matches"] == [] and not empty.output.bounds.truncated
    boom = _glob(harness, "memo://boom")
    assert isinstance(boom, ToolFailure) and "memo enumeration exploded" in boom.error
    for args in ({"include_hidden": False}, {"respect_gitignore": True}):
        failure = _glob(harness, "memo://", **args)
        assert isinstance(failure, ToolFailure) and failure.diagnostics is not None
        assert failure.diagnostics.details["reason"] == "resource_search_arguments_unsupported"
    failed = _glob(harness, ".", offset=2)
    assert isinstance(failed, ToolFailure) and "resource URI" in failed.error


def test_grep_rejects_path_filters_when_the_resource_does_not_support_them(harness) -> None:
    for filters in ({"include": ["*.py"]}, {"exclude": ["*.txt"]}):
        result = _grep(harness, "memo://scope", pattern="needle", **filters)
        assert isinstance(result, ToolFailure) and result.diagnostics is not None
        assert result.diagnostics.details["reason"] == "resource_operation_unsupported"
        assert "include/exclude" in result.error


def test_grep_searches_text_artifact_uri_and_replays_its_identity(harness) -> None:
    prefix = ("测试日志\r\n" * 6000).encode()
    artifact = _spill(harness, prefix + b"FAILED first\r\nFAILED second\n")
    first = _grep(harness, artifact.uri, pattern="FAILED", limit=1)
    assert isinstance(first, ToolSuccess)
    assert first.body is not None
    first_payload = first.body.as_payload()
    assert first_payload["path"] == artifact.uri
    assert first_payload["next_offset"] == 2
    first_match = first_payload["matches"][0]
    assert first_match["file"] == artifact.uri
    assert first_match["line"] == 6001
    assert first_match["byte_offset"] == len(prefix)
    assert f"{artifact.uri} byte_offset={len(prefix)}" in first.output.text
    assert "Continue with offset=2" in first.output.text
    assert first.output.bounds.truncated

    replayed = decode_tool_result(encode_tool_result(first))
    assert isinstance(replayed, ToolSuccess)
    assert replayed.body is not None
    replayed_payload = replayed.body.as_payload()
    assert replayed_payload["path"] == artifact.uri
    replayed_match = replayed_payload["matches"][0]
    assert replayed_match["file"] == artifact.uri
    assert replayed_match["byte_offset"] == first_match["byte_offset"]

    continued = _grep(harness, artifact.uri, pattern="FAILED", offset=first_payload["next_offset"], limit=1)
    assert isinstance(continued, ToolSuccess)
    assert continued.body is not None
    assert continued.body.as_payload()["matches"][0]["line"] == 6002
    assert not continued.output.bounds.truncated

    read_match = _read(
        harness,
        replayed_match["file"],
        byte_offset=replayed_match["byte_offset"],
        byte_limit=12,
    )
    assert isinstance(read_match, ToolSuccess)
    assert read_match.body is not None
    assert "FAILED first" in read_match.body.as_payload()["raw_content"]


def test_grep_keeps_resource_search_failures_distinct(harness) -> None:
    unavailable = _grep(harness, "unknown://scope", pattern="needle")
    assert isinstance(unavailable, ToolFailure)
    assert unavailable.diagnostics is not None
    assert unavailable.diagnostics.details["reason"] == "unsupported_resource_uri"

    unsupported = _grep(harness, "transcript://session-1", pattern="needle")
    assert isinstance(unsupported, ToolFailure)
    assert unsupported.diagnostics is not None
    assert unsupported.diagnostics.details["reason"] == "resource_operation_unsupported"

    missing = _grep(harness, f"artifact://{'0' * 64}", pattern="needle")
    assert isinstance(missing, ToolFailure)
    assert missing.diagnostics is not None
    assert missing.diagnostics.details["reason"] == "target_not_found"

    contract = _grep(harness, "memo://badshape", pattern="needle")
    assert isinstance(contract, ToolFailure)
    assert contract.diagnostics is not None
    assert contract.diagnostics.details["reason"] == "resource_contract_violation"

    handler_error = _grep(harness, "memo://boom", pattern="needle")
    assert isinstance(handler_error, ToolFailure)
    assert "memo search exploded" in handler_error.error
    assert "unsupported resource URI" not in handler_error.error

    binary = _spill(harness, b"\x00\xff", media_type="application/octet-stream")
    binary_unsupported = _grep(harness, binary.uri, pattern="needle")
    assert isinstance(binary_unsupported, ToolFailure)
    assert binary_unsupported.diagnostics is not None
    assert binary_unsupported.diagnostics.details["reason"] == "resource_operation_unsupported"
