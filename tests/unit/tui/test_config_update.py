"""One validated compare-and-swap API owns model-section rewrites."""

from pathlib import Path

import pytest

from voidcode.config import ModelConfig, load_config, update_model_section


def _write_config(workspace: Path, payload: str) -> None:
    (workspace / "voidcode.toml").write_text(payload, encoding="utf-8")


def test_update_model_preserves_other_sections_and_round_trips(tmp_path: Path) -> None:
    _write_config(tmp_path, 'schema_version = 1\n\n[model]\nmodel = "old/model"\n\n[policy]\napproval_mode = "write"\n')
    config = update_model_section(tmp_path, "model", "openai/gpt-5.2")
    assert config.model == ModelConfig(model="openai/gpt-5.2")
    stored = load_config(tmp_path)
    assert stored.model.model == "openai/gpt-5.2"
    assert stored.policy.approval_mode == "write"


def test_update_creates_a_missing_config_with_schema_version(tmp_path: Path) -> None:
    config = update_model_section(tmp_path, "reasoning_effort", "high")
    assert config.model.reasoning_effort == "high"
    assert load_config(tmp_path).model.reasoning_effort == "high"


def test_invalid_values_leave_the_file_byte_identical(tmp_path: Path) -> None:
    original = 'schema_version = 1\n\n[model]\nmodel = "old/model"\n'
    _write_config(tmp_path, original)
    before = (tmp_path / "voidcode.toml").read_bytes()
    with pytest.raises(ValueError):
        update_model_section(tmp_path, "model", "")
    with pytest.raises(ValueError):
        update_model_section(tmp_path, "reasoning_effort", "ultra")
    with pytest.raises(ValueError):
        update_model_section(tmp_path, "reasoning_effort", -1)
    assert (tmp_path / "voidcode.toml").read_bytes() == before


def test_surgical_update_preserves_comments_and_formatting(tmp_path: Path) -> None:
    original = (
        "# my workspace config\nschema_version = 1\n\n[model]\n# primary model\n"
        'model = "old/model"  # switch me\nreasoning_effort = "low"\n\n[policy]\napproval_mode = "write"  # keep\n'
    )
    _write_config(tmp_path, original)
    config = update_model_section(tmp_path, "model", "new/model")
    assert config.model.model == "new/model"
    stored = (tmp_path / "voidcode.toml").read_text(encoding="utf-8")
    assert "# my workspace config" in stored
    assert "# primary model" in stored
    assert 'model = "new/model"  # switch me' in stored
    assert 'reasoning_effort = "low"' in stored
    assert "# keep" in stored
    assert load_config(tmp_path).policy.approval_mode == "write"


def test_surgical_update_handles_multiline_array_inside_table() -> None:
    from voidcode._config_toml import surgical_section_update

    original = (
        "schema_version = 1\n\n"
        "[model]\n"
        "nested = [\n"
        '  ["a", "b"],\n'
        '  ["c", "d"],\n'
        "]\n"
        'model = "old/model"  # keep comment\n\n'
        "[policy]\n"
        'approval_mode = "write"\n'
    )
    updated = surgical_section_update(
        original,
        section_name="model",
        field="model",
        value="new/model",
        section_present=True,
        field_present=True,
    )
    assert 'model = "new/model"  # keep comment' in updated
    assert '  ["a", "b"],' in updated
    assert '  ["c", "d"],' in updated


def test_surgical_update_inserts_missing_field_and_section(tmp_path: Path) -> None:
    _write_config(tmp_path, 'schema_version = 1\n\n[model]\nmodel = "old/model"\n\n[policy]\napproval_mode = "write"\n')
    update_model_section(tmp_path, "reasoning_effort", 4)
    stored = (tmp_path / "voidcode.toml").read_text(encoding="utf-8")
    assert "reasoning_effort = 4" in stored
    assert "[policy]" in stored and 'approval_mode = "write"' in stored
    update_model_section(tmp_path, "model", "new/model")
    assert load_config(tmp_path).model.model == "new/model"


def test_inline_section_shape_is_refused_without_touching_the_file(tmp_path: Path) -> None:
    original = 'schema_version = 1\nmodel = { model = "old/model" }\n'
    _write_config(tmp_path, original)
    with pytest.raises(ValueError, match="not written as a table"):
        update_model_section(tmp_path, "model", "new/model")
    assert (tmp_path / "voidcode.toml").read_text(encoding="utf-8") == original


def test_already_invalid_config_is_refused_before_any_write(tmp_path: Path) -> None:
    original = "schema_version = 1\nmodel = []\nunknown = true\n"
    _write_config(tmp_path, original)
    before = (tmp_path / "voidcode.toml").read_bytes()
    with pytest.raises(ValueError):
        update_model_section(tmp_path, "model", "openai/gpt-5.2")
    assert (tmp_path / "voidcode.toml").read_bytes() == before
