"""Real interactive reference and slash-path acceptance, using only a mock model."""

import os
import re
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import bundled_sources
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


@pytest.mark.parametrize(("width", "height"), [(40, 18), (100, 30)])
def test_quoted_path_completion_drills_down_and_exports_in_real_terminal(tmp_path: Path, width: int, height: int) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    folder = workspace / "space folder"
    folder.mkdir()
    (folder / "leaf file.txt").write_text("FILE-CONTENT-ONLY")
    (workspace / "spaced shell.txt").write_text("SHELL-SPACE-OK")
    plugins = {name: {"enabled": name in {"files", "providers", "user_shell"}} for name in bundled_sources()}
    with loopback_server([openai_response(message={"role": "assistant", "content": "PATH-OK"}, finish="stop")]) as server:
        (workspace / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "plugins": plugins,
                    "model": {"model": "endpoint/path-probe"},
                    "policy": {"approval_mode": "yolo"},
                    "providers": {"endpoint": {"api_key": "synthetic", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            )
        )
        with TuiPty(workspace, tmp_path / "state", width=width, height=height) as terminal:
            terminal.until("path-probe")
            terminal.send(b"@space")
            terminal.until("space folder/")
            terminal.send(b"\t")
            terminal.until("leaf file.txt", timeout=8)
            terminal.send(b"leaf")
            terminal.until_screen(
                lambda screen: '"space folder/leaf"' in screen.visible() and "leaf file.txt  file" in screen.visible(),
                "filtered quoted folder completion",
                timeout=8,
            )
            terminal.send(b"\t")
            terminal.until('"space folder/leaf file.txt"', timeout=8)
            assert server.requests == []
            terminal.send(b"inspect\r")
            terminal.until("PATH-OK")
            assert len(server.requests) == 1
            request = server.requests[0]
            user_contents = [m["content"] for m in request["messages"] if m["role"] == "user"]
            assert user_contents == ['"space folder/leaf file.txt" inspect']
            assert "FILE-CONTENT-ONLY" not in str(request["messages"])

            terminal.send(b"/export md space")
            terminal.until_screen(
                lambda screen: "/export md space" in screen.visible() and re.search(r"space folder/ +directory", screen.visible()) is not None,
                "export directory candidate",
                timeout=8,
            )
            terminal.send(b"\t")
            terminal.until_screen(
                lambda screen: '/export md "space folder/"' in screen.visible() and re.search(r"leaf file.txt +file", screen.visible()) is not None,
                "quoted export directory and child candidate",
                timeout=8,
            )
            terminal.send(b"proof.md\r")
            terminal.until("Exported", timeout=8)
            proof = folder / "proof.md"
            assert proof.is_file()
            exported = proof.read_text()
            assert "PATH-OK" in exported

            # Existing shell completion is dialect-specific and still quotes a
            # selected single argument without executing until Enter.
            terminal.send(b"!cat spaced\t")
            terminal.until("spaced shell.txt", timeout=8)
            terminal.send(b"\t")
            terminal.until("'spaced shell.txt'", timeout=8)
            assert "SHELL-SPACE-OK" not in terminal.screen.visible()
            terminal.send(b"\r")
            terminal.until("SHELL-SPACE-OK")
            assert len(server.requests) == 1
            terminal.quit()
