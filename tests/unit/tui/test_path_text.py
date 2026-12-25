"""Quoted workspace path tokens are reversible and preserve surrounding draft text."""

import shlex

import pytest

from voidcode.tui.path_text import CompletionReplacement, quoted_path_at, quoted_path_under_cursor, workspace_path_replacement


@pytest.mark.parametrize("path", ["space folder/leaf file.txt", "资料/测试 文档.md", 'quotes/it\'s "fine".md', "slash/back\\slash.py"])
def test_selected_file_path_round_trips_as_one_literal_argument(path: str) -> None:
    replacement = workspace_path_replacement(path, "file")
    assert replacement is not None
    assert shlex.split(replacement.text) == [path]
    raw = replacement.text.rstrip()
    parsed = quoted_path_at(raw, 0, len(raw))
    assert parsed is not None and parsed.query == path


def test_quoted_prefix_under_caret_preserves_surrounding_text() -> None:
    text = 'inspect @"space folder/leaf file.txt" now'
    cursor = text.index(" file")
    token = quoted_path_under_cursor(text, cursor)
    assert token is not None
    assert (token.query, text[token.start : token.end]) == ("space folder/leaf", '@"space folder/leaf file.txt"')
    assert text[token.end :] == " now"
    for explicit in ('@"space folder/leaf', "@'space folder/leaf"):
        selected = quoted_path_under_cursor(explicit, len(explicit))
        assert selected is not None and selected.query == "space folder/leaf"


def test_selected_folder_cursor_sits_inside_closing_quote() -> None:
    replacement = workspace_path_replacement("space folder/", "directory")
    assert replacement == CompletionReplacement('"space folder/"', 1)
    cursor = len(replacement.text) - replacement.cursor_before_suffix
    token = quoted_path_under_cursor(replacement.text, cursor)
    assert token is not None and token.query == "space folder/"
    assert workspace_path_replacement("src/", "directory") == CompletionReplacement("src/")
    assert workspace_path_replacement("unsafe\nfile", "file") is None
