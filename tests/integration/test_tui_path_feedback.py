"""Path-search hints are visible but are never committed or treated as candidates."""

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import bundled_sources
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


@pytest.mark.parametrize(("width", "height"), [(40, 18), (100, 28)])
def test_path_feedback_is_narrow_ephemeral_and_does_not_intercept_submit(tmp_path: Path, width: int, height: int) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "src" / "deep").mkdir(parents=True)
    (workspace / "src" / "deep" / "unique_nested.py").touch()
    for index in range(65):
        (workspace / f"match-{index:03}.txt").touch()
    plugins = {name: {"enabled": name in {"files", "providers"}} for name in bundled_sources()}
    with loopback_server([openai_response(message={"role": "assistant", "content": "LITERAL-OK"}, finish="stop")]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": plugins,
                    "model": {"model": "endpoint/path-probe"},
                    "providers": {"endpoint": {"api_key": "local-fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with TuiPty(workspace, tmp_path / "state", width=width, height=height) as terminal:
            terminal.until("path-probe")
            terminal.send(b"@unique_nested")
            terminal.until("@**/name searches deeper", timeout=8)
            assert "unique_nested.py" not in terminal.screen.visible()
            terminal.send(b"\x1b")
            terminal.until_gone("@**/name searches deeper")
            assert "@unique_nested" in terminal.screen.visible()
            terminal.send(b"\x03")
            terminal.until_gone("@unique_nested")
            terminal.send(b"@**/unique_nested")
            terminal.until("src/deep/unique_nested.py")
            terminal.send(b"\x1b")
            terminal.until_gone("src/deep/unique_nested.py")
            terminal.send(b"\x03")
            terminal.until_gone("@**/unique_nested")

            terminal.send(b"@match")
            terminal.until("50 paths returned", timeout=8)
            terminal.send(b"-064")
            terminal.until_screen(
                lambda screen: "match-064.txt" in screen.visible() and "50 paths returned" not in screen.visible(),
                "refined complete result",
                timeout=8,
            )
            terminal.send(b"\x1b")
            terminal.until_gone("match-064.txt")
            terminal.send(b"\x03")
            terminal.until_gone("@match-064")

            terminal.send(b"@literal_missing")
            terminal.until("No paths", timeout=8)
            assert len(server.requests) == 0
            terminal.send(b"\r")
            terminal.until("LITERAL-OK", timeout=8)
            messages = server.requests[0]["messages"]
            assert [m["content"] for m in messages if m["role"] == "user"] == ["@literal_missing"]
            assert "searches deeper" not in str(messages)

            terminal.send(b"/export md new-report.md")
            terminal.until("No matching existing paths", timeout=8)
            terminal.send(b"\r")
            terminal.until("Exported", timeout=8)
            assert (workspace / "new-report.md").is_file()
            assert len(server.requests) == 1
            terminal.quit()
