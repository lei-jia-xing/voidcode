"""Tests for the closed LSP loop: WorkspaceEdit extraction, safe rollback apply, completeness, publishDiagnostics, and hook ledger."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from pathlib import Path

import pytest

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.lsp import create_plugin
from voidcode.plugins.lsp.apply_tool import create_lsp_apply_tool
from voidcode.plugins.lsp.diagnostics_ledger import DiagnosticsLedger, diagnostic_identity
from voidcode.plugins.lsp.edits import (
    WorkspaceTextOp,
    apply_text_edits_to_string,
    apply_workspace_edit,
    missing_occurrences_note,
    plan_document_changes,
)
from voidcode.plugins.lsp.lsp_manager import DisabledLspManager, LspRequest, LspRequestResult
from voidcode.plugins.lsp.lsp_tool import create_lsp_tool
from voidcode.plugins.lsp.lsp_types import DiagnosticsBySource, LspDocumentState
from voidcode.plugins.lsp.protocol import encode_lsp_message, try_read_lsp_frame
from voidcode.plugins.lsp.server_registry import RunningLspServer
from voidcode.sdk.hooks import ToolOutcome
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.provider import ProviderAbortSignal
from voidcode.sdk.services import ProcessOutput, ProcessServices, ProcessStream
from voidcode.sdk.tools import Change, TextOutput, ToolCall, ToolEffect, ToolFailure, ToolResult, ToolSuccess


class _Services(FakeServices):
    def __init__(self) -> None:
        super().__init__()
        self._stdout_chunks: dict[str, bytes] = {}

    def read_process_output(
        self,
        process_id: str,
        *,
        stream: ProcessStream = "stdout",
        offset: int = 0,
        limit: int = 65536,
    ) -> ProcessOutput:
        _ = stream
        raw = self._stdout_chunks.get(process_id, b"")
        chunk = raw[offset : offset + limit]
        return ProcessOutput(
            process_id=process_id,
            stream="stdout",
            offset=offset,
            total_bytes=len(raw),
            data=chunk,
            eof=offset + len(chunk) >= len(raw),
            running=True,
        )


def _text(result: ToolResult) -> str:
    output = result.output
    assert isinstance(output, TextOutput), output
    return output.text


def _ctx(workspace: Path) -> ToolContext:
    return ToolContext(
        workspace=workspace,
        session_id="sess-lsp",
        run_id="run-1",
        invocation_id="inv-1",
        revision_id="rev-1",
        actor="model",
    )


def test_lsp_tool_rename_and_code_action_emit_machine_applicable_workspace_edit_and_file_states(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text("old_name = 1\nprint(old_name)\n", encoding="utf-8")
    target_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    rename_edit = {
        "changes": {
            target.as_uri(): [
                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 8}}, "newText": "new_name"},
                {"range": {"start": {"line": 1, "character": 6}, "end": {"line": 1, "character": 14}}, "newText": "new_name"},
            ]
        }
    }

    class _FakeManager(DisabledLspManager):
        def __init__(self) -> None:
            super().__init__()
            self._docs = {target.resolve(): LspDocumentState(version=3, content_hash=target_hash, position_encoding="utf-16")}

        def request(self, request: LspRequest) -> LspRequestResult:
            _ = request
            return LspRequestResult(
                response={"jsonrpc": "2.0", "id": 1, "result": rename_edit},
                document_state=self._docs[target.resolve()],
                position_encoding="utf-16",
            )

        def document_state(self, *, session_id: str, file_path: Path, workspace: Path) -> LspDocumentState | None:
            _ = session_id, workspace
            return self._docs.get(file_path.resolve())

    result = create_lsp_tool(_FakeManager()).invoke(
        ToolCall("lsp", {"operation": "rename", "path": "mod.py", "line": 1, "character": 1, "newName": "new_name"}),
        context=_ctx(tmp_path),
        services=_Services(),
    )
    assert isinstance(result, ToolSuccess)
    tool_body = result.body
    assert tool_body is not None
    body = tool_body.as_payload()
    assert body["workspace_edit"] == rename_edit
    assert body["file_states"]["mod.py"] == {
        "exists": True,
        "expectedHash": target_hash,
        "document_state": {"version": 3, "content_hash": target_hash, "position_encoding": "utf-16"},
    }


def test_apply_workspace_edit_plans_flushes_before_rename_and_rolls_back_on_error(tmp_path: Path) -> None:
    src = tmp_path / "old_mod.py"
    ref = tmp_path / "caller.py"
    src.write_bytes(b"value = '\xf0\x9f\x99\x82old_sym'\r\n")
    ref.write_text("from old_mod import old_sym\n# leftover old_sym in comment\n", encoding="utf-8")
    src_hash = hashlib.sha256(src.read_bytes()).hexdigest()
    ref_hash = hashlib.sha256(ref.read_bytes()).hexdigest()

    # UTF-16 offset after emoji '🙂' (2 surrogate units) -> character 11
    updated_src, _ = apply_text_edits_to_string(
        src.read_bytes().decode("utf-8"),
        [{"range": {"start": {"line": 0, "character": 11}, "end": {"line": 0, "character": 18}}, "newText": "new_sym"}],
        file_path="old_mod.py",
        encoding="utf-16",
    )
    assert updated_src == "value = '🙂new_sym'\r\n"

    # Reject snippet edits & overlaps cleanly
    with pytest.raises(ValueError, match="snippet-formatted"):
        apply_text_edits_to_string(
            "abc\n",
            [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "$1", "insertTextFormat": 2}],
            file_path="a.py",
        )
    with pytest.raises(ValueError, match="overlapping LSP edits"):
        apply_text_edits_to_string(
            "abcdef\n",
            [
                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}}, "newText": "X"},
                {"range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 5}}, "newText": "Y"},
            ],
            file_path="a.py",
        )

    # Plan flushes text edits before rename even if changes are interleaved
    doc_changes = [
        {
            "textDocument": {"uri": ref.as_uri()},
            "edits": [{"range": {"start": {"line": 0, "character": 20}, "end": {"line": 0, "character": 27}}, "newText": "new_sym"}],
        },
        {
            "textDocument": {"uri": src.as_uri()},
            "edits": [{"range": {"start": {"line": 0, "character": 11}, "end": {"line": 0, "character": 18}}, "newText": "new_sym"}],
        },
        {"kind": "rename", "oldUri": src.as_uri(), "newUri": (tmp_path / "new_mod.py").as_uri()},
    ]
    ops = plan_document_changes({"documentChanges": doc_changes})
    assert [op.kind for op in ops] == ["text", "rename", "text"]
    first_op = ops[0]
    assert isinstance(first_op, WorkspaceTextOp)
    assert first_op.uri == src.as_uri()

    # Rollback proof #1: create a conflicting destination file so rename raises mid-apply after editing src
    conflict = tmp_path / "new_mod.py"
    conflict.write_text("existing conflict\n", encoding="utf-8")
    with pytest.raises(ValueError, match="rename target already exists"):
        apply_workspace_edit(
            {"documentChanges": doc_changes},
            workspace_root=tmp_path,
            expected_hashes={"old_mod.py": src_hash, "caller.py": ref_hash},
        )
    # src remained untouched and unmodified despite pre-rename text edit
    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_hash
    assert hashlib.sha256(ref.read_bytes()).hexdigest() == ref_hash
    conflict.unlink()

    # Rollback proof #2: post-rename invalid edit restores both renamed old_mod.py and removes new_mod.py
    bad_after_rename = list(doc_changes) + [
        {
            "textDocument": {"uri": ref.as_uri()},
            "edits": [{"range": {"start": {"line": 99, "character": 0}, "end": {"line": 99, "character": 1}}, "newText": "x"}],
        }
    ]
    with pytest.raises(ValueError, match="out of bounds"):
        apply_workspace_edit({"documentChanges": bad_after_rename}, workspace_root=tmp_path)
    assert src.exists() and not (tmp_path / "new_mod.py").exists()
    assert hashlib.sha256(src.read_bytes()).hexdigest() == src_hash
    assert hashlib.sha256(ref.read_bytes()).hexdigest() == ref_hash

    # Successful apply + rename + completeness warning
    applied = apply_workspace_edit(
        {"documentChanges": doc_changes},
        workspace_root=tmp_path,
        expected_hashes={"old_mod.py": src_hash, "caller.py": ref_hash},
    )
    assert not src.exists()
    assert (tmp_path / "new_mod.py").read_bytes() == b"value = '\xf0\x9f\x99\x82new_sym'\r\n"
    assert ref.read_text(encoding="utf-8") == "from old_mod import new_sym\n# leftover old_sym in comment\n"
    assert {item.path for item in applied.files} == {"old_mod.py", "caller.py"}
    assert all(item.additions == 1 and item.deletions == 1 and "new_sym" in item.diff for item in applied.files)
    warning = missing_occurrences_note(
        "old_sym",
        workspace_root=tmp_path,
        changed_paths=applied.touched_paths,
        edited_lines_by_path=applied.edited_lines_by_path,
    )
    assert warning is not None and "caller.py:2" in warning

    # Direct rename documentChange + separate stale hash refusal before any write
    apply_workspace_edit(
        {
            "documentChanges": [
                {"kind": "rename", "oldUri": (tmp_path / "new_mod.py").resolve().as_uri(), "newUri": (tmp_path / "dest.py").resolve().as_uri()}
            ]
        },
        workspace_root=tmp_path,
    )
    assert (tmp_path / "dest.py").read_bytes() == b"value = '\xf0\x9f\x99\x82new_sym'\r\n"
    with pytest.raises(ValueError, match="stale_edit"):
        apply_workspace_edit(
            {"changes": {ref.as_uri(): [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 4}}, "newText": "XXXX"}]}},
            workspace_root=tmp_path,
            expected_hashes={"caller.py": "0" * 64},
        )
    assert ref.read_text(encoding="utf-8").startswith("from ")


def test_diagnostics_ledger_deduplicates_shifted_lines_and_plugin_hook_reports_without_spawning(tmp_path: Path) -> None:
    ledger = DiagnosticsLedger()
    target = tmp_path / "app.py"
    target.write_text("x = bad\n", encoding="utf-8")

    assert diagnostic_identity("app.py:12:4 [ERROR] Undefined name 'bad'") == "[ERROR] Undefined name 'bad'"
    first = ledger.reduce("s1", target, {"proc-a": ["app.py:1:5 [ERROR] Undefined name 'bad' (pyright E1)"]})
    assert first == ("app.py:1:5 [ERROR] Undefined name 'bad' (pyright E1)",)
    # Shifted line number only -> deduplicated
    second = ledger.reduce("s1", target, {"proc-a": ["app.py:4:5 [ERROR] Undefined name 'bad' (pyright E1)"]})
    assert second == ()
    # New second diagnostic appears alone
    third = ledger.reduce(
        "s1",
        target,
        {
            "proc-a": [
                "app.py:4:5 [ERROR] Undefined name 'bad' (pyright E1)",
                "app.py:5:1 [WARNING] Unused import (pyright W1)",
            ]
        },
    )
    assert third == ("app.py:5:1 [WARNING] Unused import (pyright W1)",)
    # A restarted server (new process id) is never suppressed by the retired process's entries,
    # and the retired entry is dropped so it cannot suppress anything later either.
    restarted = ledger.reduce("s1", target, {"proc-b": ["app.py:4:5 [ERROR] Undefined name 'bad' (pyright E1)"]})
    assert restarted == ("app.py:4:5 [ERROR] Undefined name 'bad' (pyright E1)",)
    assert ledger.reduce("s1", target, {"proc-b": ["app.py:4:5 [ERROR] Undefined name 'bad' (pyright E1)"]}) == ()
    assert ledger.reduce("s1", target, {"proc-a": ["app.py:5:1 [WARNING] Unused import (pyright W1)"]}) == (
        "app.py:5:1 [WARNING] Unused import (pyright W1)",
    )

    # Frame drain & push notification handling via try_read_lsp_frame (read-only safe)
    services = _Services()
    from voidcode.plugins.lsp.contracts import ResolvedLspServerConfig

    server = RunningLspServer(
        config=ResolvedLspServerConfig(id="py", command=("py",), extensions=(".py",), languages=("python",)),
        process_id="proc-1",
        workspace_root=tmp_path.resolve(),
    )
    notif = encode_lsp_message(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {
                "uri": target.resolve().as_uri(),
                "diagnostics": [
                    {"range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}}, "severity": 1, "message": "Undefined 'bad'"}
                ],
            },
        }
    )
    services._stdout_chunks["proc-1"] = notif
    frame = try_read_lsp_frame(services, server)
    assert frame is not None and frame["method"] == "textDocument/publishDiagnostics"
    assert try_read_lsp_frame(services, server) is None

    # Plugin registration: WRITE lsp_apply + read-only post_tool hook
    plugin = create_plugin({"enabled": True, "servers": {}})
    tools_by_name = {t.definition.name: t for t in plugin.tools}
    assert set(tools_by_name) == {"lsp", "lsp_apply"}
    assert tools_by_name["lsp"].definition.effects == frozenset({ToolEffect.READ})
    assert tools_by_name["lsp_apply"].definition.effects == frozenset({ToolEffect.WRITE})
    assert plugin.post_tool is not None
    assert plugin.post_tool.mutating is False
    assert plugin.post_tool.match == ("edit", "range_edit", "write", "ast_grep_replace", "lsp_apply")

    # Mock manager returning cached diagnostics for hook verification
    class _HookManager(DisabledLspManager):
        def collect_pushed_diagnostics(
            self,
            *,
            session_id: str,
            workspace: Path,
            file_paths: Sequence[Path],
            services: ProcessServices,
        ) -> dict[Path, DiagnosticsBySource]:
            _ = session_id, workspace, services
            return {
                p.resolve(): {
                    "proc-1": [
                        {
                            "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 7}},
                            "severity": 1,
                            "message": "Undefined 'bad'",
                        }
                    ]
                }
                for p in file_paths
            }

        def reconcile_changes(
            self,
            *,
            session_id: str,
            workspace: Path,
            paths: Sequence[Path],
            deleted_paths: Sequence[Path],
            services: ProcessServices,
            abort_signal: ProviderAbortSignal | None = None,
        ) -> dict[Path, DiagnosticsBySource]:
            _ = session_id, workspace, deleted_paths, services, abort_signal
            return self.collect_pushed_diagnostics(session_id="x", workspace=tmp_path, file_paths=paths, services=services)

    from voidcode.plugins.lsp import _lsp_post_tool_hook

    hook_ledger = DiagnosticsLedger()
    hook_fn = _lsp_post_tool_hook(_HookManager(), hook_ledger)
    outcome = ToolOutcome(
        tool_name="edit",
        tool_call_id="c1",
        status="ok",
        text="edited",
        arguments={},
        changes=(Change(path="app.py", operation="update"),),
    )
    first_note = hook_fn(outcome, _ctx(tmp_path), _Services())
    assert first_note is not None
    assert first_note.startswith("[Post-edit LSP diagnostics — edit succeeded; non-fatal]\n")
    assert "Undefined 'bad'" in first_note
    # Second identical hook pass produces no repeat noise
    assert hook_fn(outcome, _ctx(tmp_path), _Services()) is None

    # create_lsp_apply_tool end-to-end with reconciled diagnostics
    apply_tool = create_lsp_apply_tool(_HookManager(), DiagnosticsLedger())
    edit_res = apply_tool.invoke(
        ToolCall(
            "lsp_apply",
            {
                "workspace_edit": {
                    "changes": {
                        target.as_uri(): [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "y"}]
                    }
                },
                "expected_hashes": {"app.py": hashlib.sha256(target.read_bytes()).hexdigest()},
                "renamed_from": "x",
            },
        ),
        context=_ctx(tmp_path),
        services=_Services(),
    )
    assert isinstance(edit_res, ToolSuccess)
    assert [c.path for c in edit_res.changes] == ["app.py"]
    assert "Applied 1 edit(s) to app.py" in _text(edit_res)
    assert "Undefined 'bad'" in _text(edit_res)

    # Symlink rejection cleanly returns ToolFailure
    real = tmp_path / "real.py"
    real.write_text("a = 1\n", encoding="utf-8")
    link = tmp_path / "sym.py"
    os.symlink(real, link)
    sym_fail = apply_tool.invoke(
        ToolCall(
            "lsp_apply",
            {
                "workspace_edit": {
                    "changes": {
                        link.as_uri(): [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "newText": "b"}]
                    }
                }
            },
        ),
        context=_ctx(tmp_path),
        services=_Services(),
    )
    assert isinstance(sym_fail, ToolFailure)


def test_lsp_static_context_lists_configured_servers_when_enabled(tmp_path: Path) -> None:
    disabled_plugin = create_plugin({"enabled": False, "servers": {}})
    assert disabled_plugin.tools == ()
    assert disabled_plugin.post_tool is None
    assert disabled_plugin.context is not None
    assert disabled_plugin.context(_ctx(tmp_path), _Services()) is None

    managed_empty = create_plugin({"enabled": True, "servers": {}})
    assert [(tool.definition.name, tool.definition.deferred) for tool in managed_empty.tools] == [
        ("lsp", True),
        ("lsp_apply", True),
    ]
    assert managed_empty.post_tool is not None

    enabled_plugin = create_plugin({"enabled": True, "servers": {"pyright": {"command": ["pyright-langserver", "--stdio"], "extensions": [".py"]}}})
    assert enabled_plugin.context is not None
    contribution = enabled_plugin.context(_ctx(tmp_path), _Services())
    assert contribution is not None and contribution.cache_scope == "static"
    assert "pyright (" in contribution.content and ".py" in contribution.content
