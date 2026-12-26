"""A third-party plugin developer can diagnose and recover a refused import."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from voidcode.client import Client
from voidcode.sdk import ClientError, StatusViewData

_EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.mark.parametrize(
    ("broken_module", "expected"),
    (
        ("if DO_NOT_PRINT_SOURCE\n", ("SyntaxError", "helpers.py:1")),
        ("import nonexistent_fixture_dependency\n", ("ModuleNotFoundError", "nonexistent_fixture_dependency")),
    ),
)
def test_plugin_import_failure_identifies_owner_and_retains_revision(
    tmp_path: Path, broken_module: str, expected: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    tally = tmp_path / "tally-counter"
    echo = tmp_path / "echo-provider"
    shutil.copytree(_EXAMPLES / "tally-counter", tally)
    shutil.copytree(_EXAMPLES / "echo-provider", echo)
    (workspace / "voidcode.toml").write_text(
        f'[plugins.tally-counter]\npath = "{tally}"\n[plugins.echo-provider]\npath = "{echo}"\n',
        encoding="utf-8",
    )
    entry = tally / "__init__.py"
    source = entry.read_text(encoding="utf-8")

    async def exercise() -> None:
        async with Client.local(workspace, state_dir=tmp_path / "state") as client:
            session = await client.create_session("demo")
            revision = (await client.command_catalog()).revision_id
            first = await session.invoke_command("tally", {"delta": 3}, expected_revision=revision)
            assert first.data == {"total": 3, "updates": 1}

            nested = tally / "nested"
            nested.mkdir()
            (nested / "__init__.py").write_text("", encoding="utf-8")
            (nested / "helpers.py").write_text(broken_module, encoding="utf-8")
            entry.write_text(source + "\nfrom .nested import helpers\n", encoding="utf-8")
            refused = await session.invoke_command("reload", {}, expected_revision=revision)
            assert refused.status == "error"
            assert refused.error is not None and "Plugin tally-counter module import failed" in refused.error
            assert all(part in refused.error for part in expected)
            if "SyntaxError" in expected:
                assert "nested/helpers.py:1" in refused.error
                assert "DO_NOT_PRINT_SOURCE" not in refused.error
            assert (await client.command_catalog()).revision_id == revision
            second = await session.invoke_command("tally", {"delta": 2}, expected_revision=revision)
            assert second.data == {"total": 5, "updates": 2}

            entry.write_text(source.replace('title="Tally"', 'title="Tally v2"'), encoding="utf-8")
            accepted = await session.invoke_command("reload", {}, expected_revision=revision)
            assert accepted.status == "ok"
            assert (await client.command_catalog()).revision_id != revision
            with pytest.raises(ClientError, match="stale"):
                await session.invoke_command("tally", {"delta": 100}, expected_revision=revision)
            tally_view = next(view for view in (await session.views()).views if view.owner == "tally-counter")
            assert tally_view.title == "Tally v2"
            assert isinstance(tally_view.parsed_data, StatusViewData)
            assert tally_view.parsed_data.value == "5 (2 update(s))"

    asyncio.run(exercise())
