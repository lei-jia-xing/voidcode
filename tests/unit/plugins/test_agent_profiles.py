"""Subagent files use Claude Code's names, body, paths and executable options."""

from importlib.resources import files

import pytest

from voidcode.plugins.subagents import create_plugin
from voidcode.plugins.subagents.profiles.builtin import list_builtin_agents
from voidcode.plugins.subagents.profiles.registry import agent_from_markdown, load_agent_registry, project_agent_dir, user_agent_dir


def _document(name="helper", extra="", body="Help locally."):
    return f"---\nname: {name}\ndescription: Local helper\n{extra}---\n{body}"


def _write(directory, filename, text):
    path = directory / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_minimal_standard_definition_uses_name_and_body_without_extra_manifest_fields():
    agent = agent_from_markdown(_document("Exact Name"), scope="project")
    assert agent.name == "Exact Name" and agent.prompt == "Help locally."
    assert agent.max_turns is None and not agent.readonly


def test_standard_turn_cap_and_model_routing_are_parsed():
    agent = agent_from_markdown(_document(extra="model: inherit\nmaxTurns: 4\n"), scope="user")
    assert agent.max_turns == 4 and agent.model is None
    for model_value in ("smol", "slow", "plan", "compaction", "judge", "openai/gpt-4o", "openrouter/anthropic/claude-sonnet-4"):
        parsed = agent_from_markdown(_document(extra=f"model: {model_value}\n"), scope="project")
        assert parsed.model == model_value


@pytest.mark.parametrize(
    "extra,match",
    [
        ("model: sonnet\n", "unsupported agent model"),
        ('model: ""\n', "unsupported agent model"),
        ("permissionMode: bypassPermissions\n", "unsupported agent field"),
        ("tools: [read, grep]\n", "unsupported agent field"),
        ("tools: read, grep\n", "unsupported agent field"),
        ("maxTurns: true\n", "positive integer"),
        ("maxTurns: 0\n", "positive integer"),
        ("mode: subagent\n", "unsupported agent field"),
        ("id: fake\n", "unsupported agent field"),
        ("fallback_models: [other]\n", "unsupported agent field"),
        ("skill_refs: [unused]\n", "unsupported agent field"),
        ("prompt_append: text\n", "unsupported agent field"),
        ("tool_allowlist: [read]\n", "unsupported agent field"),
    ],
)
def test_unimplemented_or_invalid_fields_fail_instead_of_being_ignored(extra, match):
    with pytest.raises(ValueError, match=match):
        agent_from_markdown(_document(extra=extra), scope="project")


@pytest.mark.parametrize(
    "text,match",
    [
        ("no metadata", "must start"),
        (_document(body=" "), "empty markdown body"),
        ("---\nname: one\nname: two\ndescription: d\n---\nbody", "duplicate frontmatter"),
        ("---\nname: 7\ndescription: d\n---\nbody", "name.*non-empty string"),
        ("---\nname: one\n---\nbody", "description.*non-empty string"),
        (_document("reserved:name"), "contain no ':'"),
    ],
)
def test_invalid_metadata_and_framing_are_visible(text, match):
    with pytest.raises(ValueError, match=match):
        agent_from_markdown(text, scope="project")


def test_project_overrides_user_and_builtin_and_discovers_nested_files(tmp_path):
    workspace = tmp_path / "workspace"
    user = tmp_path / "user"
    assert user_agent_dir({"CLAUDE_CONFIG_DIR": str(user)}) == user / "agents"
    assert project_agent_dir(workspace) == workspace.resolve() / ".claude/agents"
    _write(user / "agents", "different-filename.md", _document("helper", body="user body"))
    _write(project_agent_dir(workspace), "nested/work.md", _document("helper", body="project body"))
    _write(project_agent_dir(workspace), "override.md", _document("explore", body="custom explore"))
    registry = load_agent_registry(workspace, env={"CLAUDE_CONFIG_DIR": str(user)})
    helper = registry.get("helper")
    assert helper is not None
    assert helper.prompt == "project body"
    assert helper.source_scope == "project"
    explore = registry.get("explore")
    assert explore is not None
    assert explore.prompt == "custom explore"
    assert registry.get("missing") is None


def test_duplicates_in_one_scope_and_malformed_files_report_paths(tmp_path):
    project = project_agent_dir(tmp_path)
    first = _write(project, "one.md", _document())
    second = _write(project, "nested/two.md", _document())
    with pytest.raises(ValueError, match="duplicate agent name") as error:
        load_agent_registry(tmp_path, env={"CLAUDE_CONFIG_DIR": str(tmp_path / "user")})
    assert str(first) in str(error.value) and str(second) in str(error.value)
    second.write_text("invalid")
    with pytest.raises(ValueError, match="invalid agent") as error:
        load_agent_registry(tmp_path, env={"CLAUDE_CONFIG_DIR": str(tmp_path / "user")})
    assert str(second) in str(error.value)


def test_extra_dirs_layer_last_and_must_exist(tmp_path):
    workspace = tmp_path / "workspace"
    extra = tmp_path / "bundle-agents"
    _write(project_agent_dir(workspace), "helper.md", _document("helper", body="project body"))
    _write(extra, "helper.md", _document("helper", body="extra body"))
    _write(extra, "bundled.md", _document("bundled-only", body="from extra dir"))
    registry = load_agent_registry(workspace, env={"CLAUDE_CONFIG_DIR": str(tmp_path / "user")}, extra_dirs=(extra,))
    helper = registry.get("helper")
    assert helper is not None and helper.prompt == "extra body"
    bundled = registry.get("bundled-only")
    assert bundled is not None and bundled.prompt == "from extra dir"
    with pytest.raises(ValueError, match="does not exist"):
        load_agent_registry(workspace, env={"CLAUDE_CONFIG_DIR": str(tmp_path / "user")}, extra_dirs=(tmp_path / "missing",))


def test_create_plugin_parses_agent_dirs_strictly():
    create_plugin({"agent_dirs": ["/tmp/agents"], "providers": {}})
    create_plugin(None)
    with pytest.raises(ValueError, match="unsupported keys"):
        create_plugin({"surprise": True})
    with pytest.raises(ValueError, match="agent_dirs"):
        create_plugin({"agent_dirs": "not-a-list"})


def test_builtin_prompts_and_stances_are_preserved():
    resources = files("voidcode.plugins.subagents.profiles").joinpath("texts")
    agents = list_builtin_agents()
    assert {agent.name for agent in agents} == {"execute", "review", "explore", "research", "plan"}
    expected_models = {"execute": None, "review": "judge", "explore": "smol", "research": "smol", "plan": "plan"}
    for agent in agents:
        assert agent.prompt == resources.joinpath(f"{agent.name}.txt").read_text().strip()
        assert agent.readonly == (agent.name in {"review", "explore", "research", "plan"})
        assert agent.model == expected_models[agent.name]


def test_subagents_plugin_surface():
    plugin = create_plugin({})
    assert [tool.definition.name for tool in plugin.tools] == ["task", "task_batch", "wait"]
    assert [cmd.definition.name for cmd in plugin.commands] == ["subagents.monitor", "subagents.monitor.cancel"]


def test_spawn_child_routes_agent_roles_and_falls_back_cleanly(tmp_path):
    from tests.fixtures.fake_services import FakeServices
    from voidcode.plugins.subagents.child import _spawn_child

    agents = {agent.name: agent for agent in list_builtin_agents()}
    services = FakeServices(
        owner="subagents",
        workspace_root=tmp_path,
        model_roles={"smol": "openai/gpt-4o-mini", "slow": "openai/gpt-5.4"},
    )
    # explore -> smol; review -> judge (falls back to slow); plan -> plan (falls back to slow); execute -> None (inherit)
    for name, expected in (
        ("explore", "openai/gpt-4o-mini"),
        ("review", "openai/gpt-5.4"),
        ("plan", "openai/gpt-5.4"),
        ("execute", None),
    ):
        _spawn_child(
            services,
            prompt="check",
            label=name,
            max_steps=None,
            profile=agents[name],
            tool_allowlist=None,
            notify_on_completion=False,
            origin_readonly=False,
        )
        assert services.spawn_calls[-1].get("model") == expected

    explicit = agent_from_markdown(_document("custom", extra="model: endpoint/custom-fast\n"), scope="project")
    _spawn_child(
        services,
        prompt="custom run",
        label="custom",
        max_steps=None,
        profile=explicit,
        tool_allowlist=None,
        notify_on_completion=False,
        origin_readonly=False,
    )
    assert services.spawn_calls[-1].get("model") == "endpoint/custom-fast"


def test_subagents_and_eval_emit_tool_progress(tmp_path):
    from tests.fixtures.fake_services import FakeServices
    from voidcode.plugins.eval import _emit_eval_progress
    from voidcode.plugins.subagents.child import _join_child_abortable
    from voidcode.sdk.invocation import ToolContext
    from voidcode.sdk.services import ChildOutcome

    emitted: list[dict[str, object]] = []
    ctx = ToolContext(
        tmp_path,
        "sess-1",
        "run-1",
        "inv-1",
        "rev-1",
        "model",
        emit_tool_progress=lambda payload: emitted.append(dict(payload)),
    )
    services = FakeServices(owner="subagents", workspace_root=tmp_path)
    services.roster["child-1"] = ChildOutcome(
        child_session_id="child-1",
        run_id="r-child",
        status="completed",
        output="done",
    )
    outcome = _join_child_abortable(services, "child-1", 5.0, ctx)
    assert outcome is not None and outcome.status == "completed"
    assert any("child child-1: completed" in str(item.get("text")) for item in emitted)

    _emit_eval_progress(ctx, "default", "hello from eval\n", stream="stdout")
    assert emitted[-1]["text"] == "hello from eval\n"
    assert emitted[-1]["namespace_key"] == "default"
