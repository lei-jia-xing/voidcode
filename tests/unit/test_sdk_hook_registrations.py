"""The public SDK owns each immutable hook declaration and its selection contract."""

from dataclasses import FrozenInstanceError, fields

import pytest

from voidcode.plugins.hooks.hook_config import parse_hooks_config
from voidcode.sdk import FactObserver, Plugin, PostToolHook, PreToolHook, ToolEffect, ToolPolicy, ToolPolicyAllow


def _note(intent, context, services):
    return None


def _policy(intent, context, services):
    return ToolPolicyAllow()


def test_grouped_registrations_snapshot_selection_and_callback() -> None:
    names = ["write"]
    effects = [ToolEffect.WRITE]
    kinds = ["invocation_finished"]
    before = PreToolHook(_note, match=names, effects=effects, mutating=True)
    after = PostToolHook(_note, match=names, effects=effects)
    policy = ToolPolicy(_policy, match=names, effects=effects)
    observer = FactObserver(_note, kinds=kinds)
    registration = Plugin(pre_tool=before, post_tool=after, tool_policy=policy, observer=observer, run_start=_note, run_end=_note)
    names.append("read")
    effects.append(ToolEffect.READ)
    kinds.append("usage")
    assert registration.pre_tool is before and registration.post_tool is after
    assert registration.tool_policy is policy and registration.observer is observer
    for hook in (before, after, policy):
        assert hook.match == ("write",) and hook.effects == (ToolEffect.WRITE,)
        with pytest.raises(FrozenInstanceError):
            hook.match = ("*",)
    assert before.handler is _note and before.mutating is True
    assert after.handler is _note and after.mutating is False
    assert policy.handler is _policy
    assert observer.handler is _note and observer.kinds == ("invocation_finished",)
    assert registration.run_start is _note and registration.run_end is _note
    assert not {
        "pre_tool_match",
        "pre_tool_effects",
        "pre_tool_mutating",
        "post_tool_match",
        "post_tool_effects",
        "post_tool_mutating",
        "tool_policy_match",
        "tool_policy_effects",
        "observed_facts",
        "session_start",
        "session_end",
    } & {info.name for info in fields(Plugin)}


@pytest.mark.parametrize("factory", [PreToolHook, PostToolHook, ToolPolicy])
@pytest.mark.parametrize("kwargs", [{"match": ()}, {"match": "write"}, {"effects": ()}, {"effects": ("write",)}])
def test_malformed_hook_selectors_refuse_at_construction(factory, kwargs) -> None:
    with pytest.raises(ValueError, match="hook (match|effects)"):
        factory(_note, **kwargs)


def test_invalid_hook_or_orphan_metadata_cannot_be_admitted() -> None:
    with pytest.raises(ValueError, match="mutating must be a boolean"):
        PreToolHook(_note, mutating=1)
    with pytest.raises(ValueError, match="handler must be callable"):
        ToolPolicy(None)
    with pytest.raises(ValueError, match="at least one fact kind"):
        FactObserver(_note, kinds=())
    with pytest.raises(ValueError, match="invalid observed fact kind"):
        FactObserver(_note, kinds=("invented",))
    with pytest.raises(ValueError, match="must be a PreToolHook registration"):
        Plugin(pre_tool=_note)
    with pytest.raises(TypeError, match="session_start"):
        Plugin(session_start=_note)
    with pytest.raises(ValueError, match="session_start"):
        parse_hooks_config({"session_start": [["old-name"]]})
