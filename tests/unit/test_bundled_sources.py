"""Product test: representative tool-providing plugins boot and dispatch together."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from tests.fixtures.narrowing import as_mapping, as_sequence
from tests.provider_loopback import OpenAILoopbackServer, openai_response
from voidcode.bootstrap import BUNDLED_PLUGIN_IDS, OPTIONAL_BUNDLED_PLUGIN_IDS, _revision_dependencies, bundled_sources, open_core
from voidcode.config import dumps_toml
from voidcode.core.coverage import read_artifact_content
from voidcode.sdk.codec import decode_tool_result
from voidcode.sdk.services import ArtifactReference
from voidcode.sdk.tools import ToolFailure, ToolSuccess

_REPRESENTATIVE_CALLS: tuple[tuple[str, dict[str, object], type[object]], ...] = (
    ("read", {"path": "subject.txt"}, ToolSuccess),
    ("find", {"query": "initial content", "mode": "literal"}, ToolSuccess),
    ("shell_exec", {"command": "echo bundle-ok"}, ToolSuccess),
    ("todo", {"op": "view"}, ToolSuccess),
    ("task", {"tasks": [{"task": "delegate", "solutionSpace": "test"}]}, ToolFailure),
    ("mcp_list_resources", {"server": "absent"}, ToolFailure),
    ("web_search", {"query": "test search"}, ToolFailure),
)


def _call(call_id: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _turn(*calls: dict[str, object], output: str | None = None) -> dict[str, object]:
    return openai_response(
        message={"role": "assistant", "content": output, "tool_calls": list(calls)},
        finish="tool_calls" if calls else "stop",
    )


def _workspace(tmp_path: Path, server: OpenAILoopbackServer | None) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "subject.txt").write_text("initial content\n", encoding="utf-8")
    config = {
        "schema_version": 1,
        "model": {"model": "endpoint/test-model"},
        "policy": {"approval_mode": "yolo"},
        "providers": {
            "endpoint": {
                "base_url": f"http://127.0.0.1:{server.server_port}/v1" if server is not None else "http://127.0.0.1:9/v1",
                "api_key": "test-key",
            }
        },
    }
    (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
    return workspace


def test_bundled_registry_matches_shipped_plugin_directories() -> None:
    """Every shipped plugin directory is registered, and every registered id ships.

    Without this parity a plugin directory added under ``plugins/`` would silently
    never be admitted (the id tuples are hand-maintained).
    """
    sources = bundled_sources()
    assert set(sources) == set(BUNDLED_PLUGIN_IDS) | set(OPTIONAL_BUNDLED_PLUGIN_IDS)
    plugins = Path(__file__).resolve().parents[2] / "src" / "voidcode" / "plugins"
    assert set(sources.values()) == {path.parent for path in plugins.glob("*/__init__.py")}
    for plugin_id, root in sources.items():
        assert root.is_dir(), f"bundled plugin {plugin_id} missing at {root}"
        assert (root / "__init__.py").is_file(), f"bundled plugin {plugin_id} has no __init__.py"


def test_revision_dependencies_derive_from_installed_metadata() -> None:
    """Revision deps = installed dist-info Requires-Dist = pyproject declarations.

    No package list lives in production code: pyproject.toml is the sole
    declaration source, the installer froze it into dist-info, and the revision
    payload reads it back from there (extras such as dev tools excluded).
    """
    import re
    import tomllib
    from importlib.metadata import distribution, version

    def _names(entries: list[str]) -> set[str]:
        names = set()
        for entry in entries:
            head, _sep, marker = entry.partition(";")
            if "extra" in marker:
                continue
            match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", head)
            assert match is not None, entry
            names.add(re.sub(r"[-_.]+", "-", match.group(1)).lower())
        return names

    pyproject = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8"))
    declared = {re.sub(r"[-_.]+", "-", re.split(r"[<>=!~ \[;]", dep, maxsplit=1)[0].strip()).lower() for dep in pyproject["project"]["dependencies"]}

    recorded = _revision_dependencies()
    assert set(recorded) == declared == _names(distribution("voidcode").requires)
    assert recorded == {name: version(name) for name in declared}


def test_bundle_dispatches_one_tool_per_tool_plugin(tmp_path: Path) -> None:
    calls = [_call(f"bundle-{name}", name, arguments) for name, arguments, _expected in _REPRESENTATIVE_CALLS]
    server = OpenAILoopbackServer([_turn(*calls, output=None), _turn(output="bundle dispatch complete")])
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    workspace = _workspace(tmp_path, server)
    try:
        with open_core(workspace, state_dir=tmp_path / "state") as core:
            result = core.run("Exercise representative bundled tool providers.")
            assert result.status == "completed", result.error
            assert result.output == "bundle dispatch complete"
            completed = [event for event in core.store.events(result.session_id) if event.event_type == "core.tool_completed"]
            assert len(completed) == len(_REPRESENTATIVE_CALLS)
            expected_by_tool = {name: expected for name, _arguments, expected in _REPRESENTATIVE_CALLS}
            for event in completed:
                decoded = decode_tool_result(as_mapping(event.payload["result"], what="result"))
                assert decoded.tool_name in expected_by_tool, decoded.tool_name
                assert isinstance(decoded, expected_by_tool[decoded.tool_name]), f"{decoded.tool_name}: {decoded}"

            # Verify local tools produced real output
            tool_outputs: dict[str, str] = {}
            shell_decoded = None
            for e in completed:
                decoded_r = decode_tool_result(as_mapping(e.payload["result"], what="result"))
                text = getattr(getattr(decoded_r, "output", None), "text", None)
                if text:
                    tool_outputs[decoded_r.tool_name] = text
                if decoded_r.tool_name == "shell_exec":
                    shell_decoded = decoded_r
            assert "initial content" in tool_outputs.get("read", "")
            assert shell_decoded is not None and shell_decoded.body is not None
            shell_body = shell_decoded.body.structured_content
            assert shell_body["exit_code"] == 0
            stdout = shell_body["stdout"]
            reference = ArtifactReference(sha256=str(stdout["sha256"]), bytes=int(stdout["bytes"]), media_type=str(stdout["media_type"]))
            captured = read_artifact_content(reference, core.artifact_page).decode("utf-8")
            assert "bundle-ok" in captured

            # Tool results reached model in message history
            messages = [as_mapping(message, what="message") for message in as_sequence(server.requests[1]["messages"], what="messages")]
            reports = [message for message in messages if message.get("role") == "tool"]
            assert [report["tool_call_id"] for report in reports] == [f"bundle-{name}" for name, _a, _e in _REPRESENTATIVE_CALLS]
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
