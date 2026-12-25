"""A long directory prefix must not make distinct path candidates look identical."""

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
def test_long_path_candidates_remain_distinct_and_insert_exact_path(tmp_path: Path, width: int, height: int) -> None:
    workspace = tmp_path / "workspace"
    parent = workspace / "directory_with_long_shared_name_01234567890123456789" / "src"
    parent.mkdir(parents=True)
    filenames = ("candidate_A.py", "candidate_B_你好.py")
    for name in filenames:
        (parent / name).touch()
    plugins = {name: {"enabled": name in {"files", "providers"}} for name in bundled_sources()}
    with loopback_server([openai_response(message={"role": "assistant", "content": "PATH-OK"}, finish="stop")]) as server:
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
            terminal.send(b"@**/candidate")
            terminal.until_screen(
                lambda screen: all(name in screen.visible() for name in filenames),
                "two distinguishable file candidates",
                timeout=8,
            )
            candidates = terminal.screen.visible()
            selected = str((parent / filenames[1]).relative_to(workspace))
            if width == 40:
                assert any("…" in line and filenames[1] in line for line in candidates.splitlines())
            else:
                assert selected in candidates
            assert len(server.requests) == 0
            terminal.send(b"\x1b[B\t")
            terminal.until(filenames[1])
            terminal.send(b"inspect\r")
            terminal.until("PATH-OK", timeout=8)
            messages = server.requests[0]["messages"]
            assert [m["content"] for m in messages if m["role"] == "user"] == [selected + " inspect"]
            terminal.quit()
