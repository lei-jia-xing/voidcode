"""Runtime-level dynamic context transform chaining and failure typing."""

from __future__ import annotations

from pathlib import Path

import pytest

from voidcode.core.plugins import PluginRuntime, PluginSource
from voidcode.sdk.hooks import DynamicContextSegment
from voidcode.sdk.services import ContextTransformFailed

_ALPHA = """
from voidcode.sdk.hooks import DynamicContextSegment
from voidcode.sdk.plugin import Plugin


def _transform(segments, context, services):
    return tuple(
        DynamicContextSegment(owner=segment.owner, content=segment.content + "+alpha", role=segment.role)
        for segment in segments
    )


def create_plugin(config=None):
    return Plugin(context_transform=_transform)
"""

_BETA = """
from voidcode.sdk.hooks import DynamicContextSegment
from voidcode.sdk.plugin import Plugin


def _transform(segments, context, services):
    seen = ",".join(segment.content for segment in segments)
    return (DynamicContextSegment(owner="beta", content=f"saw:{seen}"),)


def create_plugin(config=None):
    return Plugin(context_transform=_transform)
"""

_BROKEN = """
from voidcode.sdk.plugin import Plugin


def _transform(segments, context, services):
    raise RuntimeError("boom")


def create_plugin(config=None):
    return Plugin(context_transform=_transform)
"""

_MALFORMED = """
from voidcode.sdk.plugin import Plugin


def _transform(segments, context, services):
    return "not-a-tuple"


def create_plugin(config=None):
    return Plugin(context_transform=_transform)
"""


def _plugin(tmp_path: Path, name: str, source: str) -> PluginSource:
    root = tmp_path / name
    root.mkdir()
    (root / "__init__.py").write_text(source, encoding="utf-8")
    return PluginSource(root=root, plugin_id=name, config={})


def test_context_transforms_chain_in_registration_order(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sources = (_plugin(tmp_path, "alpha", _ALPHA), _plugin(tmp_path, "beta", _BETA))
    with PluginRuntime(sources, workspace=workspace, revision_id="rev-1") as runtime:
        result = runtime.transform_context(
            (DynamicContextSegment(owner="orig", content="base"),),
            session_id="s1",
        )
    assert [(segment.owner, segment.content) for segment in result] == [("beta", "saw:base+alpha")]


def test_context_transform_failure_names_owner(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with PluginRuntime((_plugin(tmp_path, "broken", _BROKEN),), workspace=workspace, revision_id="rev-1") as runtime:
        with pytest.raises(ContextTransformFailed, match="boom") as caught:
            runtime.transform_context((DynamicContextSegment(owner="orig", content="base"),), session_id="s1")
    assert caught.value.owner == "broken"


def test_context_transform_malformed_return_names_owner(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with PluginRuntime((_plugin(tmp_path, "malformed", _MALFORMED),), workspace=workspace, revision_id="rev-1") as runtime:
        with pytest.raises(ContextTransformFailed, match="must return a tuple") as caught:
            runtime.transform_context((DynamicContextSegment(owner="orig", content="base"),), session_id="s1")
    assert caught.value.owner == "malformed"


def test_dynamic_segment_validation() -> None:
    with pytest.raises(ValueError, match="owner"):
        DynamicContextSegment(owner="", content="x")
    with pytest.raises(ValueError, match="content"):
        DynamicContextSegment(owner="o", content="  ")
    with pytest.raises(ValueError, match="role"):
        DynamicContextSegment(owner="o", content="x", role="bogus")  # ty: ignore[invalid-argument-type]
