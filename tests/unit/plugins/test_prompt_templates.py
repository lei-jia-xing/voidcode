"""Project prompt template ingestion and literal rendering boundaries."""

from pathlib import Path

import pytest

from voidcode.plugins.skills.limits import MAX_SKILL_BODY_BYTES, MAX_SKILL_FILE_BYTES
from voidcode.plugins.skills.prompt_templates import PromptTemplate, _diagnostic_notice, discover_templates
from voidcode.sdk.views import MAX_VIEW_DATA_BYTES, view_data_bytes


def test_discovery_preserves_healthy_sibling_and_refuses_outside_root(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    root = workspace / ".voidcode" / "commands"
    root.mkdir(parents=True)
    (root / "valid.md").write_text("literal text", encoding="utf-8")
    (root / "bad.md").write_bytes(b"\xff")
    (root / "huge.md").write_bytes(b"x" * (MAX_SKILL_FILE_BYTES + 1))
    (root / "invalid-name!.md").write_text("never selected", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside fixture", encoding="utf-8")
    (root / "escaped.md").symlink_to(outside)
    entries, diagnostics = discover_templates(workspace)
    assert [template.name for template in entries] == ["valid"]
    assert len(diagnostics) == 4
    assert any("outside .voidcode/commands" in item for item in diagnostics)
    assert any("huge.md" in item and "exceeds" in item for item in diagnostics)
    assert all("outside fixture" not in item for item in diagnostics)


def test_literal_prompt_rendering_never_recurses_and_rejects_expansion_bomb() -> None:
    assert PromptTemplate("valid", "", "$ARGUMENTS").render("$ARGUMENTS") == "$ARGUMENTS"
    assert PromptTemplate("valid", "", "body").render("a") == "body\n\nArguments:\na"
    with pytest.raises(ValueError, match="expanded prompt must not be empty"):
        PromptTemplate("valid", "", "$ARGUMENTS").render("")
    with pytest.raises(ValueError, match="expanded prompt exceeds"):
        PromptTemplate("valid", "", "$ARGUMENTS" * 1000).render("x" * MAX_SKILL_BODY_BYTES)


def test_aggregate_diagnostics_fit_view_and_report_omissions() -> None:
    diagnostics = tuple(f"template-{index:02}.md: " + "故障" * 140 for index in range(64))
    notice = _diagnostic_notice(diagnostics)
    assert view_data_bytes(notice) <= MAX_VIEW_DATA_BYTES
    assert "template-00.md" in notice.message
    assert "additional diagnostics omitted" in notice.message
