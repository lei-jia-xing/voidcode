"""A third-party typed state author uses the real Core for CAS, fork and restart."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fixtures.core_factory import bundled_plugin_config, loopback_server
from tests.provider_loopback import openai_response
from voidcode.bootstrap import open_core
from voidcode.config import dumps_toml
from voidcode.core.engine import Core

_PLUGIN = """
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal
from voidcode.sdk import (
    Arguments, CommandResult, ModelState, Plugin, ToolEffect, command, parse_plugin_config,
)
from voidcode.sdk.services import StateConflict


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    label: str = "Counter"


class Counter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    count: int = Field(ge=MINIMUM)
    summary: str = "unset"

    @model_validator(mode="after")
    def derive_summary(self):
        if self.summary == "unset":
            self.summary = f"Count {self.count}"
        return self


COUNTER = ModelState(version=1, model=Counter, empty=lambda: Counter(count=MINIMUM))


class ReadArgs(Arguments):
    scope: Literal["session", "workspace"] = "session"


class EditArgs(ReadArgs):
    count: int
    expected_version: int = Field(ge=0)


class RawEditArgs(EditArgs):
    summary: str | None = None


def create_plugin(config):
    parsed = parse_plugin_config(config, "counter", Config)

    @command(name="count", description="Read counter", args=ReadArgs)
    def count(args, invocation, services):
        current, version = COUNTER.bind(services, scope=args.scope).load()
        return CommandResult(status="ok", data={"label": parsed.label, "count": current.count, "version": version})

    @command(name="count.set", description="Set counter", args=EditArgs, effects={ToolEffect.SESSION})
    def set_count(args, invocation, services):
        store = COUNTER.bind(services, scope=args.scope)
        try:
            version = store.save(Counter(count=args.count), expected_version=args.expected_version)
        except StateConflict as exc:
            return CommandResult(status="error", error=str(exc))
        return CommandResult(status="ok", data={"count": args.count, "version": version})

    @command(name="count.form", description="A raw state writer under the same admitted model", args=RawEditArgs, effects={ToolEffect.SESSION})
    def set_from_form(args, invocation, services):
        payload = {"count": args.count}
        if args.summary is not None:
            payload["summary"] = args.summary
        services.replace_state(payload, expected_version=args.expected_version, scope=args.scope)
        return CommandResult(status="ok")

    def prepare_fork(payload, context):
        return COUNTER.encode(COUNTER.decode(payload))

    return Plugin(commands=(count, set_count, set_from_form), state=COUNTER, prepare_fork=prepare_fork)
"""


def _read(core: Core, session: str, scope: str = "session") -> dict[str, object]:
    result = core.invoke_command(session, "count", {"scope": scope}, expected_revision=core.revision_id)
    assert result.status == "ok" and result.data is not None, result.as_payload()
    return dict(result.data)


def _edit(core: Core, session: str, count: int, version: int, scope: str = "session"):
    return core.invoke_command(
        session, "count.set", {"scope": scope, "count": count, "expected_version": version}, expected_revision=core.revision_id
    )


def test_public_typed_state_preserves_scopes_defaults_cas_fork_and_restart(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state_dir = tmp_path / "state"
    plugin = tmp_path / "counter"
    plugin.mkdir()
    source = plugin / "__init__.py"
    source.write_text(_PLUGIN.replace("MINIMUM", "0"), encoding="utf-8")
    replies = [
        openai_response(message={"role": "assistant", "content": "first"}, finish="stop"),
        openai_response(message={"role": "assistant", "content": "second"}, finish="stop"),
    ]
    with loopback_server(replies) as provider:
        config = {
            "model": {"model": "endpoint/demo"},
            "providers": {"endpoint": {"api_key": "local-fixture", "base_url": f"http://127.0.0.1:{provider.server_port}/v1"}},
            "plugins": {**bundled_plugin_config("providers"), "counter": {"path": str(plugin), "config": {"label": "Demo"}}},
        }
        (workspace / "voidcode.toml").write_text(dumps_toml(config), encoding="utf-8")
        with open_core(workspace, state_dir=state_dir) as core:
            core.create_session("source")
            revision = core.revision_id
            assert _read(core, "source") == {"label": "Demo", "count": 0, "version": 0}
            assert core.store.plugin_state("counter", "session", "source") == (None, 0)
            assert _read(core, "source", "workspace")["version"] == 0
            assert core.store.plugin_state("counter", "workspace", str(workspace.resolve())) == (None, 0)
            assert _edit(core, "source", 3, 0).status == "ok"
            assert _edit(core, "source", 8, 0).status == "error"
            assert _read(core, "source")["count"] == 3
            assert _edit(core, "source", 7, 0, "workspace").status == "ok"
            assert core.run("First turn", session_id="source").status == "completed"
            assert _edit(core, "source", 5, 1).status == "ok"
            assert core.run("Second turn", session_id="source").status == "completed"
            points = core.rewind_points("source")
            fork = core.rewind_session("source", before_sequence=points[1].sequence, new_session_id="fork")
            assert fork.session.session_id == "fork"
            assert _read(core, "fork") == {"label": "Demo", "count": 5, "version": 1}
            assert _read(core, "source")["version"] == 2
            assert _read(core, "fork", "workspace")["count"] == 7
            assert _edit(core, "fork", 6, 1).status == "ok"

        # A source edit changes the author's model, not the durable rows.
        # Even a read-only startup must validate the declared invariant.
        source.write_text(_PLUGIN.replace("MINIMUM", "10"), encoding="utf-8")
        with pytest.raises(ValueError, match="greater than or equal to 10"):
            with open_core(workspace, state_dir=state_dir):
                pass

        source.write_text(_PLUGIN.replace("MINIMUM", "0"), encoding="utf-8")
        with open_core(workspace, state_dir=state_dir) as core:
            assert core.revision_id == revision
            assert _read(core, "source") == {"label": "Demo", "count": 5, "version": 2}
            assert _read(core, "fork") == {"label": "Demo", "count": 6, "version": 2}
            assert _read(core, "fork", "workspace") == {"label": "Demo", "count": 7, "version": 1}
            # The untyped/raw service is also subject to this same contract.
            # The old form omits a persisted summary; its derived default is not a migration.
            rejected = core.invoke_command("fork", "count.form", {"count": 8, "expected_version": 2}, expected_revision=core.revision_id)
            assert rejected.status == "error" and "persisted fields" in (rejected.error or "")
            # Keep a separate complete-shape constraint check: negative count
            # is invalid even when the form supplies every persisted key.
            bad_count = core.invoke_command(
                "fork", "count.form", {"count": -1, "summary": "Count -1", "expected_version": 2}, expected_revision=core.revision_id
            )
            assert bad_count.status == "error" and "greater than or equal to 0" in (bad_count.error or "")
            assert _read(core, "fork")["count"] == 6
            assert core.store.plugin_state("counter", "session", "fork") == ({"count": 6, "summary": "Count 6"}, 2)
        assert len(provider.requests) == 2


def test_model_validator_does_not_migrate_an_incomplete_old_row_on_restart(tmp_path: Path) -> None:
    workspace, state_dir, plugin = tmp_path / "workspace", tmp_path / "state", tmp_path / "counter"
    workspace.mkdir()
    plugin.mkdir()
    source = plugin / "__init__.py"
    raw_source = """
from voidcode.sdk import JsonState, Plugin, NoArguments, command, CommandResult, ToolEffect

@command(name="count.old", description="Set old counter", args=NoArguments, effects={ToolEffect.SESSION})
def set_old(args, invocation, services):
    services.replace_state({"count": 3}, expected_version=0)
    return CommandResult(status="ok")

def create_plugin(config):
    return Plugin(commands=(set_old,), state=JsonState(version=1))
"""
    source.write_text(raw_source, encoding="utf-8")
    (workspace / "voidcode.toml").write_text(dumps_toml({"plugins": {**bundled_plugin_config(), "counter": {"path": str(plugin)}}}), encoding="utf-8")
    with open_core(workspace, state_dir=state_dir) as core:
        core.create_session("old")
        revision = core.revision_id
        assert core.invoke_command("old", "count.old", {}, expected_revision=revision).status == "ok"
        assert core.store.plugin_state("counter", "session", "old") == ({"count": 3}, 1)

    # The maintainer edits the plugin to declare a new persisted field, with
    # an explicit model validator to derive it from the old data. Merely
    # reopening is not an authorized migration.
    source.write_text(_PLUGIN.replace("MINIMUM", "0"), encoding="utf-8")
    with pytest.raises(ValueError, match="persisted fields.*summary"):
        with open_core(workspace, state_dir=state_dir):
            pass

    source.write_text(raw_source, encoding="utf-8")
    with open_core(workspace, state_dir=state_dir) as core:
        assert core.revision_id == revision
        assert core.store.plugin_state("counter", "session", "old") == ({"count": 3}, 1)
