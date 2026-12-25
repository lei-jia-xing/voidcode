"""Literal path text for prompt references and one-path slash arguments.

This is not a shell parser: shell prefixes retain their separate dialect-bound
completion contract. A selected workspace path is one readable token.
"""

from dataclasses import dataclass

from voidcode.capabilities.files.path_queries import PathKind


@dataclass(frozen=True, slots=True)
class QuotedPath:
    start: int
    end: int
    query: str


@dataclass(frozen=True, slots=True)
class CompletionReplacement:
    text: str
    cursor_before_suffix: int = 0


def quoted_path_at(text: str, start: int, cursor: int) -> QuotedPath | None:
    """Decode the prefix up to the caret, and replace through its closing quote."""
    opening = start + int(text[start : start + 1] == "@")
    quote = text[opening : opening + 1]
    if quote not in ('"', "'") or cursor <= opening:
        return None
    chars: list[str] = []
    i = opening + 1
    while i < len(text) and text[i] != "\n":
        char = text[i]
        if char == quote:
            if cursor <= i + 1:
                return QuotedPath(start, i + 1, "".join(chars))
            return None
        if quote == '"' and char == "\\" and text[i + 1 : i + 2] in ('"', "\\"):
            i += 1
            char = text[i]
        if i < cursor:
            chars.append(char)
        i += 1
    return QuotedPath(start, i, "".join(chars)) if cursor <= i else None


def quoted_path_under_cursor(text: str, cursor: int) -> QuotedPath | None:
    """Find a quoted @reference or a quoted bare path on the active line."""
    line_start = text.rfind("\n", 0, cursor) + 1
    for start in range(line_start, cursor):
        if start > line_start and text[start - 1] not in " \t([{:":
            continue
        if text[start] not in ("@", '"', "'"):
            continue
        token = quoted_path_at(text, start, cursor)
        if token is not None and (text[start] == "@" or "/" in token.query or "/" in text[cursor : token.end]):
            return token
    return None


def workspace_path_replacement(path: str, kind: PathKind) -> CompletionReplacement | None:
    """Render a single workspace-relative path, leaving the caret inside a quoted folder."""
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return None
    if all(char.isalnum() or char in "-_./" for char in path):
        return CompletionReplacement(path + (" " if kind == "file" else ""))
    quoted = '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return CompletionReplacement(quoted + (" " if kind == "file" else ""), cursor_before_suffix=int(kind == "directory"))
