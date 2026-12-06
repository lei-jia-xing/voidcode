from pathlib import Path

from tests.fixtures.core_factory import open_core_for_test


def test_bundled_catalog_admits_model_schema_parity(tmp_path: Path) -> None:
    core = open_core_for_test(tmp_path)
    tool_names = {definition.name for definition in core.plugin_runtime.tools}
    assert {
        "read",
        "write",
        "edit",
        "grep",
        "glob",
        "shell_exec",
        "background_process",
        "find",
        "ast_grep",
        "ast_grep_replace",
        "lsp",
        "ask",
        "web_search",
        "web_fetch",
    } <= tool_names
    command_names = {descriptor.name for descriptor in core.command_catalog().commands}
    assert {"plan", "plan.approve", "plan.off", "providers", "todo", "loop.list"} <= command_names
