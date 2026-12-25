"""Tests for Stage A plugin feedback contracts, view caching/namespacing, progress identity, and zero-config reload."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.events import EventType
from voidcode.core.execution import is_parked_intervening
from voidcode.core.history_renderer import render_event_block
from voidcode.core.storage.store import StoredEvent
from voidcode.sdk.views import PluginViewDescriptor, StatusViewData


def test_plugin_view_descriptor_caches_parsed_data_and_placement_helpers() -> None:
    desc = PluginViewDescriptor(
        owner="plan",
        name="status",
        title="Plan Mode",
        view_type="status",
        data={"label": "PLAN", "value": "gpt-5"},
        live=True,
        placement="statusline",
    )
    first = desc.parsed_data
    second = desc.parsed_data
    assert first is second
    assert first == StatusViewData(label="PLAN", value="gpt-5")
    assert desc.is_statusline is True
    assert desc.is_live_strip is False

    round_tripped = PluginViewDescriptor.from_payload(desc.as_payload())
    assert round_tripped.parsed_data == first

    live_only = PluginViewDescriptor(
        owner="demo",
        name="strip",
        title="Demo",
        view_type="status",
        data={"label": "A", "value": "B"},
        live=False,
        placement="live",
    )
    assert live_only.is_live_strip is True
    assert live_only.is_statusline is False

    overlay_only = PluginViewDescriptor(
        owner="demo",
        name="panel",
        title="Panel",
        view_type="status",
        data={"label": "A", "value": "B"},
        live=True,
        placement="overlay",
    )
    assert overlay_only.is_live_strip is False


def test_emit_notice_commits_core_event_and_renders_durable_only(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    plugin_dir = workspace / ".voidcode" / "plugins" / "notifier"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text(
        """from __future__ import annotations

from voidcode.sdk.arguments import JsonArguments
from voidcode.sdk.commands import command
from voidcode.sdk.commands import CommandInvocation, CommandResult, SlashEntry
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.tools import ToolEffect


@command(
    name="notifier.ping",
    description="Emit both durable and ephemeral notices.",
    args=JsonArguments({}),
    entry=SlashEntry(path=("notifier", "ping")),
    effects=frozenset({ToolEffect.SESSION}),
)
def notify_cmd(args, *, invocation: CommandInvocation, services):
    _ = invocation
    services.emit_notice("Durable note", level="success", detail_uri="local://plan.md")
    services.emit_notice("Ephemeral toast", level="info", ephemeral=True)
    return CommandResult(status="ok", output="done")


def create_plugin(config):
    _ = config
    return Plugin(commands=(notify_cmd,))
""",
        encoding="utf-8",
    )
    (workspace / "voidcode.toml").write_text(
        dumps_toml({"schema_version": 1, "plugins": {"notifier": {"path": str(plugin_dir)}}}),
        encoding="utf-8",
    )

    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session = core.create_session("notice-test")
        res = core.invoke_command(session.session_id, "notifier.ping", {}, expected_revision=core.revision_id)
        assert res.status == "ok", res.error

        notice_events = [ev for ev in core.store.events(session.session_id) if ev.event_type == EventType.PLUGIN_NOTICE]
        assert len(notice_events) == 2
        durable, ephemeral = notice_events
        assert durable.payload == {
            "owner": "notifier",
            "level": "success",
            "message": "Durable note",
            "ephemeral": False,
            "detail_uri": "local://plan.md",
        }
        assert ephemeral.payload == {
            "owner": "notifier",
            "level": "info",
            "message": "Ephemeral toast",
            "ephemeral": True,
        }
        assert is_parked_intervening(durable) is True
        assert "Durable note" in (render_event_block(durable) or "")
        assert "local://plan.md" in (render_event_block(durable) or "")
        assert render_event_block(ephemeral) is None


def test_two_plugins_can_register_same_view_name_and_zero_config_reload_works(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Open Core with NO voidcode.toml at all (fresh zero-config workspace).
    with open_core(workspace, state_dir=tmp_path / "state") as core:
        session = core.create_session("zero-cfg")
        # Drop two local plugins both declaring a view named "status".
        for pid in ("alpha", "beta"):
            pdir = workspace / ".voidcode" / "plugins" / pid
            pdir.mkdir(parents=True)
            (pdir / "__init__.py").write_text(
                f'''from __future__ import annotations

from voidcode.sdk.plugin import Plugin
from voidcode.sdk.views import PluginViewDescriptor


class StatusView:
    name = "status"

    def render(self, session_id, services):
        _ = (session_id, services)
        return PluginViewDescriptor(
            owner={pid!r},
            name=self.name,
            title="{pid} status",
            view_type="status",
            data={{"label": {pid!r}, "value": "ok"}},
            placement="statusline",
        )


def create_plugin(config):
    _ = config
    return Plugin(views=(StatusView(),))
''',
                encoding="utf-8",
            )

        reloaded = core.invoke_command(session.session_id, "reload", {}, expected_revision=core.revision_id)
        assert reloaded.status == "ok", reloaded.error
        snapshot = core.plugin_views(session.session_id)
        owners_by_status = {v.owner for v in snapshot.views if v.name == "status"}
        assert {"alpha", "beta", "plan"} <= owners_by_status


def test_emit_notice_rejects_invalid_inputs() -> None:
    from voidcode.core.events import EventType as _EventType

    fake = StoredEvent(
        sequence=1,
        session_id="s",
        run_id="r",
        revision_id="rev",
        event_type=_EventType.PLUGIN_NOTICE,
        source="plugin.x",
        actor="plugin",
        payload={"owner": "x", "level": "warning", "message": "heads up", "ephemeral": False},
    )
    rendered = render_event_block(fake)
    assert rendered is not None and "warning" in rendered and "heads up" in rendered
    with pytest.raises(ValueError, match="Unknown view_type"):
        PluginViewDescriptor(owner="x", name="y", title="t", view_type="bogus", data={})  # type: ignore[arg-type]
