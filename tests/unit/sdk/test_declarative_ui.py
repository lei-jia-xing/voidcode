"""Contracts, bounds, and OpenAPI schema checks for ``voidcode.sdk.ui``."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from voidcode.sdk import ui
from voidcode.sdk.commands import CommandPresentation, present
from voidcode.sdk.ui import (
    MAX_UI_DEPTH,
    MAX_UI_NODES,
    HighlightSpec,
    ThemeSpec,
    UiViewData,
    ViewAction,
)
from voidcode.sdk.views import PluginViewDescriptor, ViewContent, describe_view, parse_view_data, validate_view_data
from voidcode.transport.http import rpc_schema_document


def test_fluent_ui_builders_roundtrip_strictly() -> None:
    tree = ui.panel(
        ui.col(
            ui.row(
                ui.badge("running", highlight="info"),
                ui.spinner("Indexing workspace"),
                ui.key_hint("alt+a", "monitor", action="subagents.monitor"),
                justify="between",
            ),
            ui.divider("Progress"),
            ui.progress(3, 4, label="Build"),
            ui.kv(("Phase", "compile"), ("Cache", "warm")),
            ui.bullets("Alpha", "Beta"),
            ui.table(("File", "Lines"), (("a.py", "12"), ("b.py", "40"))),
            ui.markdown("## Notes\n- **done**"),
            ui.code("x = 1", language="python", line_numbers=True),
            ui.diff("old\n", "new\n", path="app.py"),
            ui.when(60, ui.text(ui.span("Wide view", highlight="success", bold=True)), otherwise="Narrow"),
            ui.spacer(1),
            gap=1,
        ),
        title="Pipeline",
        subtitle="v1",
        padding=1,
    )
    descriptor = describe_view(
        "builder",
        "pipeline",
        ViewContent("Pipeline", UiViewData(tree, actions=(ViewAction(label="Refresh", action="builder.refresh"),)), live=True, placement="live"),
    )
    payload = descriptor.as_payload()
    assert payload["placement"] == "live"
    reloaded = PluginViewDescriptor.from_payload(payload)
    parsed = parse_view_data("ui", reloaded.data)
    assert isinstance(parsed, UiViewData)
    assert len(parsed.actions) == 1
    assert parsed.actions[0].action == "builder.refresh"

    pres = present("Inspect", UiViewData(ui.text("hello")), refresh_after_ms=1000)
    assert isinstance(pres, CommandPresentation)
    assert pres.view_type == "ui"
    assert pres.refresh_after_ms == 1000


def test_ui_tree_enforces_depth_and_node_bounds() -> None:
    node: ui.UiNode = ui.text("leaf")
    for _ in range(MAX_UI_DEPTH - 1):
        node = ui.panel(node)
    UiViewData(root=node)

    too_deep = ui.panel(node)
    with pytest.raises(ValueError, match="maximum depth"):
        UiViewData(root=too_deep)

    too_wide = ui.col(*(ui.text(f"item {i}") for i in range(MAX_UI_NODES)))
    with pytest.raises(ValueError, match="maximum node count"):
        UiViewData(root=too_wide)


def test_ui_ingress_rejects_malformed_nodes_and_theme_contracts() -> None:
    for bad in (
        {"root": {"kind": "unknown"}},
        {"root": {"kind": "badge", "label": "   "}},
        {"root": {"kind": "progress", "value": True, "total": 10}},
        {"root": {"kind": "progress", "value": 1, "total": 0}},
        {"root": {"kind": "table", "columns": ["a", "b"], "rows": [["only_one"]]}},
        {"root": {"kind": "spacer", "rows": 99}},
        {"root": {"kind": "text", "spans": [{"text": "ok", "extra": 1}]}},
    ):
        with pytest.raises(ValueError):
            validate_view_data("ui", bad)

    with pytest.raises(ValueError, match="cannot be combined"):
        HighlightSpec(fg="#ffffff", link="accent")
    with pytest.raises(ValueError):
        ThemeSpec(name="bad name!")
    with pytest.raises(ValueError):
        ThemeSpec(name="ok", palette={"123bad": "#ffffff"})

    # ProgressNode rejects bool/nan in direct Python construction too.
    with pytest.raises(ValueError):
        ui.progress(float("nan"), 10)
    assert asdict(UiViewData(root=ui.text("ok")))["root"]["kind"] == "text"


def test_openapi_schema_includes_ui_view_data() -> None:
    doc = rpc_schema_document()
    encoded = json.dumps(doc, allow_nan=False)
    assert "UiViewData" in encoded
    schemas = doc["components"]["schemas"]
    refs = {entry["$ref"] for entry in schemas["PluginViewData"]["oneOf"]}
    assert "#/components/schemas/UiViewData" in refs
    cmd_refs = {entry["$ref"] for entry in schemas["CommandPresentationData"]["oneOf"]}
    assert "#/components/schemas/UiViewData" in cmd_refs
