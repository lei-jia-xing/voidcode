"""A third-party provider's malformed result must durably fail the real CLI run."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from voidcode.config import dumps_toml


def _cli(workspace: Path, state: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "voidcode", "-C", str(workspace), "--state-dir", str(state), "--json", *arguments],
        input="",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.parametrize("stream", [False, True], ids=["unary", "streaming"])
@pytest.mark.parametrize(
    ("metadata", "diagnostic"),
    [
        ("{'bad': object()}", "non-JSON value"),
        ("{'nested': [float('nan')]}", "finite numbers"),
        ("{'nested': [{'finite': 1.25}]}", None),
    ],
)
def test_public_provider_metadata_is_owned_and_failures_are_durable(tmp_path: Path, stream: bool, metadata: str, diagnostic: str | None) -> None:
    workspace, state, plugin = tmp_path / "workspace", tmp_path / "state", tmp_path / "provider"
    workspace.mkdir()
    plugin.mkdir()
    stream_method = (
        f"""
    def stream_turn(self, request):
        self.record()
        yield ProviderDelta("reply")
        yield ProviderDone("stop", metadata={metadata})
"""
        if stream
        else ""
    )
    (plugin / "__init__.py").write_text(
        f"""from pathlib import Path
from voidcode.sdk import Plugin, ProviderDelta, ProviderDone, ProviderTurnResult

class ExampleProvider:
    configuration_mode = "independent"
    name = "example"
    def record(self):
        with Path(__file__).with_name("calls").open("a", encoding="utf-8") as log:
            log.write("called" + chr(10))
    def propose_turn(self, request):
        self.record()
        return ProviderTurnResult(output="reply", metadata={metadata})
{stream_method}
def create_plugin(config=None):
    return Plugin(providers=(ExampleProvider(),))
""",
        encoding="utf-8",
    )
    (workspace / "voidcode.toml").write_text(
        dumps_toml(
            {
                "model": {"model": "example/echo"},
                "plugins": {"example-fixture": {"path": str(plugin)}},
            }
        ),
        encoding="utf-8",
    )
    run = _cli(workspace, state, "run", "Answer")
    result = json.loads(run.stdout)
    assert run.returncode == (1 if diagnostic else 0), (run.stdout, run.stderr)
    assert result["status"] == ("failed" if diagnostic else "completed")
    if diagnostic:
        assert diagnostic in result["error"]
    else:
        assert result["output"] == "reply" and result["error"] is None
    assert (plugin / "calls").read_text() == "called\n"
    # A separate read-only process must see the same terminal status even
    # before another admission/recovery opens the Core.
    listing = _cli(workspace, state, "session", "list")
    assert listing.returncode == 0, (listing.stdout, listing.stderr)
    sessions = json.loads(listing.stdout)["sessions"]
    assert [row["session_id"] for row in sessions] == [result["session_id"]]
    assert sessions[0]["status"] == result["status"]
    shown = _cli(workspace, state, "session", "show", result["session_id"], "--events")
    assert shown.returncode == 0, (shown.stdout, shown.stderr)
    events = json.loads(shown.stdout)["events"]
    types = [event["type"] for event in events]
    if diagnostic:
        assert types.count("core.run_failed") == 1
        assert types.count("core.provider_interrupted") == 1
        assert not {"core.run_completed", "core.tool_intent", "core.model_turn"} & set(types)
    else:
        assert types.count("core.run_completed") == 1
        turns = [event for event in events if event["type"] == "core.model_turn"]
        assert len(turns) == 1
        assert turns[0]["payload"]["result"]["metadata"] == {"nested": [{"finite": 1.25}]}


def test_echo_provider_example_works_without_fake_credentials_or_endpoint(tmp_path: Path) -> None:
    from shutil import copytree

    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    example = Path(__file__).resolve().parents[2] / "examples/echo-provider"
    plugin = Path(copytree(example, tmp_path / "echo"))
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"model": {"model": "echo/demo"}, "plugins": {"echo-provider": {"path": str(plugin)}}}),
        encoding="utf-8",
    )
    # Doctor is intentionally offline and does not import a custom adapter.
    doctor = _cli(workspace, state, "doctor")
    checks = {check["name"]: check for check in json.loads(doctor.stdout)["checks"]}
    assert checks["credentials"]["status"] == "warn"
    assert "readiness is not verified offline" in checks["credentials"]["summary"]
    first = _cli(workspace, state, "run", "Hello")
    assert first.returncode == 0, (first.stdout, first.stderr)
    first_result = json.loads(first.stdout)
    assert first_result["output"] == "Echo: Hello"
    second = _cli(workspace, state, "run", "-c", "Again")
    assert second.returncode == 0, (second.stdout, second.stderr)
    second_result = json.loads(second.stdout)
    assert second_result["session_id"] == first_result["session_id"]
    assert second_result["output"] == "Echo: Again"


@pytest.mark.parametrize("declared", ["workspace", "missing"])
def test_custom_provider_configuration_requirement_is_explicit(tmp_path: Path, declared: str) -> None:
    workspace, state, plugin = tmp_path / "workspace", tmp_path / "state", tmp_path / "provider"
    workspace.mkdir()
    plugin.mkdir()
    declaration = '    configuration_mode = "workspace"' if declared == "workspace" else ""
    (plugin / "__init__.py").write_text(
        f"""from voidcode.sdk import Plugin, ProviderTurnResult
class ConfiguredProvider:
    name = "custom"
{declaration}
    def __init__(self, config):
        self.config = config
    def propose_turn(self, request):
        return ProviderTurnResult(output=str(self.config.get("message")))
def create_plugin(config=None):
    return Plugin(providers=(ConfiguredProvider(config.get("providers", {{}}).get("custom", {{}})),))
""",
        encoding="utf-8",
    )
    cfg = {"model": {"model": "custom/demo"}, "plugins": {"fixture": {"path": str(plugin)}}}
    file = workspace / "voidcode.toml"
    file.write_text(dumps_toml(cfg), encoding="utf-8")
    failed = _cli(workspace, state, "run", "Hello")
    assert failed.returncode == 1
    expected = "requires [providers.custom] configuration" if declared == "workspace" else "must explicitly declare configuration_mode"
    assert expected in json.loads(failed.stdout)["error"]
    if declared == "workspace":
        # Vendor-specific non-HTTP configuration is passed through unchanged.
        file.write_text(dumps_toml({**cfg, "providers": {"custom": {"message": "local"}}}), encoding="utf-8")
        result = _cli(workspace, tmp_path / "configured-state", "run", "Hello")
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert json.loads(result.stdout)["output"] == "local"
