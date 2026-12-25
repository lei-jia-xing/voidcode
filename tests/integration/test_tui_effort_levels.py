"""Model-declared reasoning levels govern menu, completion and actual switch wire."""

import os
import tomllib
from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import OpenAIResponsesLoopbackServer, openai_responses_response
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


@pytest.mark.parametrize(("model", "supports_off"), [("gpt-5", False), ("gpt-5.2", True)])
def test_effort_picker_and_direct_switch_follow_admitted_levels(tmp_path: Path, model: str, supports_off: bool) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with OpenAIResponsesLoopbackServer([openai_responses_response(output_text="EFFORT-WIRE-OK")]).running() as server:
        config = workspace / "voidcode.toml"
        config.write_text(
            dumps_toml(
                {
                    "plugins": bundled_plugin_config("providers"),
                    "model": {"model": f"openai/{model}", "reasoning_effort": "medium"},
                    "providers": {
                        "openai": {"api": "responses", "api_key": "local-fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}
                    },
                }
            ),
            encoding="utf-8",
        )
        before = config.read_bytes()
        with TuiPty(workspace, tmp_path / "state", width=100, height=28) as term:
            term.until(f"openai/{model} · medium")
            term.send(b"/effort\r")
            term.until("Select reasoning effort")
            term.until("medium [current]")
            assert sum("] off" in row for row in term.screen.visible().splitlines()) == int(supports_off)
            term.send(b"\x1b")
            term.until_gone("Select reasoning effort")
            assert config.read_bytes() == before

            term.send(b"/effort ")
            term.until("Reasoning effort level")
            assert ("Disable reasoning" in term.screen.visible()) is supports_off
            term.send(b"\x1b")
            term.until_gone("Reasoning effort level")
            term.send(b"\x15")
            term.until_gone("/effort")

            term.send(b"/effort off\r")
            if supports_off:
                term.until("Effort set: off")
                term.until(f"openai/{model} · off")
                selected = "off"
                expected_wire = {"effort": "none"}
            else:
                term.until("Unsupported level for this model: off")
                assert config.read_bytes() == before
                assert "Effort set: off" not in term.screen.visible()
                term.until(f"openai/{model} · medium")
                term.send(b"/effort high\r")
                term.until("Effort set: high")
                term.until(f"openai/{model} · high")
                selected = "high"
                expected_wire = {"effort": "high", "summary": "auto"}
            assert len(server.requests) == 0
            assert tomllib.loads(config.read_text())["model"]["reasoning_effort"] == selected
            term.send(b"wire control\r")
            term.until("EFFORT-WIRE-OK")
            assert len(server.requests) == 1
            assert server.requests[0]["reasoning"] == expected_wire
            term.quit()
