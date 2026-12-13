"""File capabilities depend on optional contracts, not the skills or LSP plugin."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from threading import Thread

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.narrowing import as_mapping
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.tools import ToolFailure, ToolSuccess

_PROVIDER = """
from hashlib import sha256
from pathlib import Path
from voidcode.sdk.plugin import Plugin
from voidcode.capabilities.workspace_queries import DOCUMENT_STATES, DocumentState


def create_plugin(config):
    def document(request, caller):
        target = Path(request.path)
        return DocumentState(
            path="wrong-document" if config.get("broken") else target.as_posix(),
            version=1, content_hash=sha256(target.read_bytes()).hexdigest(), position_encoding="utf-16",
        )

    return Plugin(queries=(DOCUMENT_STATES.bind(document),))
"""


def _turn(name: str | None, arguments: dict[str, object] | None = None) -> dict[str, object]:
    message: dict[str, object] = {"role": "assistant", "content": "done" if name is None else None}
    if name is not None:
        message["tool_calls"] = [
            {"id": f"call-{name}-{arguments}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        ]
    return openai_response(message=message, finish="tool_calls" if name else "stop")


@pytest.mark.parametrize("mode", ["replacement", "absent", "broken"])
def test_file_tools_use_any_optional_workspace_provider(tmp_path: Path, mode: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "note.txt"
    target.write_text("abc\n", encoding="utf-8")
    provider = tmp_path / "alternate-provider"
    provider.mkdir()
    (provider / "__init__.py").write_text(_PROVIDER, encoding="utf-8")
    plugins: dict[str, object] = bundled_plugin_config()
    plugins["files"] = {"enabled": True}
    plugins["providers"] = {"enabled": True}
    if mode != "absent":
        plugins["alternate-provider"] = {"path": str(provider), "config": {"broken": mode == "broken"}}
    edit = {
        "path": "note.txt",
        "startLine": 1,
        "startCharacter": 1,
        "endLine": 1,
        "endCharacter": 2,
        "newText": "Z",
        "expectedHash": hashlib.sha256(b"abc\n").hexdigest(),
        "version": 1,
    }
    server = OpenAILoopbackServer(
        [
            _turn("read", {"path": "note.txt"}),
            _turn("read", {"path": "tool://range_edit"}),
            _turn("range_edit", {"edits": [edit]}),
            _turn(None),
        ]
    )
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "model": {"model": "endpoint/test-model"},
                    "providers": {"endpoint": {"base_url": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "test"}},
                    "policy": {"approval_mode": "yolo"},
                    "plugins": plugins,
                }
            ),
            encoding="utf-8",
        )
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            assert core.plugin_runtime.plugin_ids == (("files", "providers") if mode == "absent" else ("alternate-provider", "files", "providers"))
            result = core.run("Read a file and apply a version-constrained edit")
            assert result.status == "completed", result.error
            answers = [
                decode_tool_result(as_mapping(event.payload["result"], what="result"))
                for event in core.store.events(result.session_id)
                if event.event_type == "core.tool_completed"
            ]
            assert len(answers) == 3 and isinstance(answers[0], ToolSuccess) and isinstance(answers[1], ToolSuccess)
            expected = ToolSuccess if mode == "replacement" else ToolFailure
            second = answers[2]
            assert isinstance(second, expected), second
            assert target.read_text() == ("Zbc\n" if mode == "replacement" else "abc\n")
            if mode == "absent":
                assert isinstance(second, ToolFailure), second
                assert second.diagnostics is not None, second
                assert second.diagnostics.details["reason"] == "document_version_unavailable"
            elif mode == "broken":
                assert isinstance(second, ToolFailure), second
                assert second.diagnostics is not None, second
                assert second.diagnostics.details["reason"] == "document_answer_shape_violation"
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
