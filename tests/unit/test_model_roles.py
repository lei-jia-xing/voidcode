"""Tests for declarative [model.roles] parsing, fail-closed admission, query routing, and plugin consumers."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.fixtures.core_factory import loopback_server
from tests.fixtures.fake_services import FakeServices
from tests.provider_loopback import openai_response
from voidcode.bootstrap import admit_live, bundled_sources, config_from_snapshot, open_core
from voidcode.capabilities.model_roles import MODEL_ROLES, ModelRoleRequest, resolve_role_model
from voidcode.config import dumps_toml, parse_config
from voidcode.plugins.btw.btw_plugin import btw_command
from voidcode.plugins.compaction.compaction_plugin import CompactionConfig, CompactionState, apply_projection
from voidcode.plugins.find.models import FindArgs
from voidcode.plugins.find.tool import find as FIND_TOOL
from voidcode.plugins.review.review_plugin import review_command
from voidcode.sdk.commands import CommandInvocation
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.services import QueryContractError, QueryUnavailable
from voidcode.sdk.tools import ToolCall


def test_parse_config_strictly_validates_model_roles() -> None:
    cfg = parse_config(
        {
            "schema_version": 1,
            "model": {
                "model": "openai/gpt-5",
                "roles": {
                    "smol": "openai/gpt-5-mini",
                    "slow": "anthropic/claude-opus-4-6",
                    "plan": "anthropic/claude-sonnet-4-6",
                    "compaction": "openai/gpt-5-mini",
                    "judge": "google/gemini-2.5-flash",
                },
            },
        }
    )
    assert cfg.model.roles.as_mapping() == {
        "smol": "openai/gpt-5-mini",
        "slow": "anthropic/claude-opus-4-6",
        "plan": "anthropic/claude-sonnet-4-6",
        "compaction": "openai/gpt-5-mini",
        "judge": "google/gemini-2.5-flash",
    }

    with pytest.raises(ValueError, match="unsupported field"):
        parse_config({"schema_version": 1, "model": {"roles": {"fast": "openai/gpt-5-mini"}}})

    for bad in ("", "no-slash", "openai/", "/gpt-5", " openai/gpt-5"):
        with pytest.raises(ValueError, match="<provider>/<model>"):
            parse_config({"schema_version": 1, "model": {"roles": {"smol": bad}}})


def test_admit_live_fails_closed_on_unconfigured_role_provider_and_roundtrips_snapshot(tmp_path: Path) -> None:
    bad_cfg = parse_config(
        {
            "schema_version": 1,
            "model": {"model": "endpoint/main", "roles": {"smol": "missing_prov/tiny"}},
            "providers": {"endpoint": {"api_key": "k", "base_url": "http://127.0.0.1:9999/v1"}},
        }
    )
    admission = admit_live(bad_cfg, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-bad")
    assert admission.validate is not None
    with pytest.raises(ValueError, match=r"model\.roles\.smol"):
        admission.validate({"endpoint": "workspace", "openai": "workspace"})

    good_cfg = parse_config(
        {
            "schema_version": 1,
            "model": {"model": "endpoint/main", "roles": {"smol": "openai/small", "judge": "endpoint/judge"}},
            "providers": {
                "endpoint": {"api_key": "k1", "base_url": "http://127.0.0.1:9999/v1"},
                "openai": {"api_key": "k2"},
            },
        }
    )
    good = admit_live(good_cfg, workspace=tmp_path, bundled_sources=bundled_sources(), revision_id="rev-good", use_environment=False)
    assert good.validate is not None
    good.validate({"endpoint": "workspace", "openai": "workspace"})

    providers_src = next(p for p in good.plugins if p.plugin_id == "providers")
    other_src = next(p for p in good.plugins if p.plugin_id == "btw")
    assert providers_src.config.get("model_roles") == {"smol": "openai/small", "judge": "endpoint/judge"}
    assert "model_roles" not in other_src.config

    restored = config_from_snapshot(good.private_snapshot)
    assert restored.model.roles.as_mapping() == {"smol": "openai/small", "judge": "endpoint/judge"}


def test_resolve_role_model_distinguishes_unavailable_unset_and_contract_violation() -> None:
    class _QueryServices(FakeServices):
        def __init__(self, mapping: dict[str, object | None]) -> None:
            super().__init__()
            self._q = mapping

        def query(self, name: str, arguments=None):
            if name not in self._q:
                raise QueryUnavailable(name)
            return self._q[name]

    empty = _QueryServices({})
    assert resolve_role_model(empty, "compaction", "smol") is None
    with pytest.raises(QueryUnavailable):
        MODEL_ROLES.ask(empty, ModelRoleRequest(role="smol"))

    unset = _QueryServices({"workspace.model_role": None})
    assert resolve_role_model(unset, "compaction", "smol") is None
    assert MODEL_ROLES.ask(unset, ModelRoleRequest(role="smol")) is None

    malformed = _QueryServices({"workspace.model_role": "bad-string"})
    with pytest.raises(QueryContractError):
        resolve_role_model(malformed, "smol")

    wrong_role = _QueryServices({"workspace.model_role": {"role": "judge", "model": "endpoint/m"}})
    with pytest.raises(QueryContractError):
        MODEL_ROLES.ask(wrong_role, ModelRoleRequest(role="smol"))


def test_compaction_btw_find_and_review_consume_role_models(tmp_path: Path) -> None:
    target = tmp_path / "src.py"
    target.write_text("def target_fn():\n    return 42\n", encoding="utf-8")

    # Initialize clean git repo with uncommitted diff for review_command
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "src.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=tmp_path, check=True)
    target.write_text("def target_fn():\n    return 99\n", encoding="utf-8")

    roles_cfg = {
        "compaction": "openai/compact-mini",
        "smol": "openai/fast-smol",
        "judge": "openai/judge-pro",
    }
    recorded_query_models: list[str | None] = []
    recorded_find_models: list[str | None] = []

    class _RoleServices(FakeServices):
        def query(self, name: str, arguments=None):
            if name == "workspace.model_role":
                role = (arguments or {}).get("role")
                target_model = roles_cfg.get(str(role))
                return None if target_model is None else {"role": role, "model": target_model}
            if name == "workspace.find_grep":
                return {
                    "matches": [{"file": "src.py", "line": 1, "text": "def target_fn():"}],
                    "truncated": False,
                }
            if name == "workspace.find_read":
                return {
                    "line_count": 2,
                    "offset": 1,
                    "limit": 200,
                    "next_offset": None,
                    "truncated": False,
                    "partial": False,
                    "byte_count": len(target.read_bytes()),
                    "content_hash": None,
                    "lines": [
                        {"line": 1, "text": "def target_fn():", "truncated": False},
                        {"line": 2, "text": "    return 99", "truncated": False},
                    ],
                }
            return super().query(name, arguments)

        def model_query(self, prompt: str, *, model: str | None = None, max_output_tokens: int | None = None, include_context: bool = False) -> str:
            recorded_query_models.append(model)
            return super().model_query(prompt, model=model, max_output_tokens=max_output_tokens, include_context=include_context)

        def model_query_structured(
            self, prompt: str, *, result_schema, model: str | None = None, max_output_tokens=None, include_context: bool = False
        ):
            recorded_find_models.append(model)
            return super().model_query_structured(
                prompt, result_schema=result_schema, model=model, max_output_tokens=max_output_tokens, include_context=include_context
            )

    ctx = ToolContext(workspace=tmp_path, session_id="s1", run_id="r1", invocation_id="i1", revision_id="rev", actor="plugin")

    # 1. compaction -> "compaction" role
    from voidcode.core.storage.store import StoredEvent
    from voidcode.core.transcript import context_records
    from voidcode.sdk.services import EventView

    evs = (
        EventView(1, "core.user_message", "r1", "rev", "client", "user", {"content": "hello " * 100}),
        EventView(
            2, "core.model_turn", "r1", "rev", "provider", "model", {"dispatch_sequence": 1, "result": {"output": "world", "done_reason": "stop"}}
        ),
    )
    recs = context_records(
        tuple(StoredEvent("s1", e.sequence, e.run_id, e.event_type, e.source, e.actor, e.revision_id, e.payload or {}) for e in evs)
    )
    comp_services = _RoleServices(evs, model_answer="summary")
    apply_projection(
        comp_services,
        state=CompactionState(),
        version=0,
        config=CompactionConfig(keep_recent_tokens=0),
        reason="manual",
        events=recs,
        reached_end=True,
        measured_input_tokens=100,
    )
    assert recorded_query_models[-1] == "openai/compact-mini"

    # 2. btw -> "smol" role
    btw_services = _RoleServices(model_answer="quick answer")
    btw_res = btw_command.invoke(
        CommandInvocation(name="btw", arguments={"question": "why?"}, context=ctx),
        btw_services,
    )
    assert btw_res.status == "ok" and recorded_query_models[-1] == "openai/fast-smol"

    # 3. find -> "judge" role (when args.model is None)
    find_services = _RoleServices(
        model_answer=json.dumps(
            {
                "verdicts": [
                    {
                        "candidate_id": 0,
                        "path": "src.py",
                        "verdict": "match",
                        "line": 1,
                        "rationale": "Defines target_fn.",
                    }
                ]
            }
        )
    )
    find_res = FIND_TOOL.invoke(ToolCall("find", FindArgs(query="target_fn").model_dump()), context=ctx, services=find_services)
    assert getattr(find_res, "error", None) is None
    assert recorded_find_models == ["openai/judge-pro"]

    # 4. review -> spawns read-only child with "judge" role
    rev_services = _RoleServices()
    rev_res = review_command.invoke(
        CommandInvocation(name="review", arguments={}, context=ctx),
        rev_services,
    )
    assert rev_res.status == "ok"
    assert rev_services.spawn_calls[0]["model"] == "openai/judge-pro"


def test_review_role_model_executes_against_loopback_provider(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=ws, check=True)
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=ws, check=True)
    (ws / "app.py").write_text("x = 2\n", encoding="utf-8")

    with loopback_server([openai_response(message={"role": "assistant", "content": "looks clean"}, finish="stop")]) as server:
        (ws / "voidcode.toml").write_text(
            dumps_toml(
                {
                    "schema_version": 1,
                    "model": {"model": "endpoint/default-model", "roles": {"judge": "endpoint/judge-model"}},
                    "policy": {"approval_mode": "yolo", "read_only": False},
                    "providers": {"endpoint": {"api_key": "secret", "base_url": f"http://127.0.0.1:{server.server_port}/v1"}},
                }
            ),
            encoding="utf-8",
        )
        with open_core(ws, state_dir=tmp_path / "state") as core:
            sess = core.create_session("sess-review-role")
            res = core.invoke_command(
                sess.session_id,
                "review",
                {},
                expected_revision=core.revision_id,
            )
            assert res.status == "ok" and "looks clean" in (res.output or "")
            assert len(server.requests) == 1
            body = server.requests[0]
            assert body["model"] == "judge-model"
