"""Absolute local slash paths must never pick a relative server-workspace path."""

import os
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.tui_pty import TuiPty
from tests.provider_loopback import openai_response
from voidcode.bootstrap import bundled_sources
from voidcode.config import dumps_toml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="requires POSIX PTY")


def test_absolute_export_and_edit_drafts_keep_literal_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "report_folder").mkdir(parents=True)
    (workspace / "report_folder" / "leaf.md").touch()
    (workspace / "~" / "report_folder").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    plugins = {name: {"enabled": name in {"files", "providers"}} for name in bundled_sources()}
    with loopback_server([openai_response(message={"role": "assistant", "content": "EXPORT-CONTENT"}, finish="stop")]) as server:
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
        with TuiPty(workspace, tmp_path / "state", width=160, height=28) as terminal:
            terminal.until("path-probe")
            terminal.send(b"write report text\r")
            terminal.until("EXPORT-CONTENT")
            for draft in ("/export md /report_", '/edit "/report_', "/export md ~/report_", "inspect /report_folder/le"):
                terminal.send(draft.encode())
                terminal.until("Workspace paths only")
                assert "leaf.md" not in terminal.screen.visible()
                assert not any(line.strip().endswith("directory") and "report_folder/" in line for line in terminal.screen.visible().splitlines())
                terminal.send(b"\t")
                terminal.settle(0.2)
                assert draft in terminal.screen.visible()
                assert len(server.requests) == 1
                terminal.send(b"\x1b")
                terminal.until_gone("Workspace paths only", timeout=8)
                terminal.send(b"\x03")
                terminal.until_gone(draft, timeout=8)

            # Still support explicit workspace-root selection.
            terminal.send(b"@/report_")
            terminal.until("report_folder/")
            terminal.send(b"\x1b")
            terminal.until_gone("report_folder/", timeout=8)
            terminal.send(b"\x03")
            terminal.until_gone("@/report_", timeout=8)

            # No filesystem outside the isolated fixture is touched.
            target = tmp_path / "absolute report.md"
            terminal.send(f'/export md "{target}"'.encode())
            terminal.until("Workspace paths only")
            terminal.send(b"\r")
            terminal.until_screen(lambda screen: target.is_file() and "Exported" in screen.visible(), "literal export", timeout=8)
            assert "EXPORT-CONTENT" in target.read_text()
            terminal.send(b"/export md ~/home-report.md")
            terminal.until("Workspace paths only")
            terminal.send(b"\r")
            terminal.until_screen(lambda screen: (home / "home-report.md").is_file() and "Exported" in screen.visible(), "home export", timeout=8)
            assert "EXPORT-CONTENT" in (home / "home-report.md").read_text()
            assert not (workspace / "~" / "home-report.md").exists()
            assert len(server.requests) == 1
            terminal.quit()
