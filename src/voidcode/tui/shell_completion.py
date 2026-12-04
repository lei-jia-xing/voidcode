"""Conservative POSIX literal-path completion for command prefixes."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Literal

from voidcode.capabilities.files.path_queries import PathKind


@dataclass(frozen=True, slots=True)
class ShellPathToken:
    start: int
    end: int
    query: str
    relative_prefix: str


def shell_path_token(text: str, cursor: int, prefix: str, dialect: Literal["posix", "cmd"]) -> tuple[ShellPathToken | None, str | None]:
    """Accept only a simple final POSIX argument; all other shell syntax is refused."""
    if dialect != "posix":
        return None, "cmd path completion is unsupported"
    at_final_quote = cursor == len(text) - 1 and text[-1:] in ("'", '"')
    if not text.startswith(prefix) or (cursor != len(text) and not at_final_quote):
        return None, "move the cursor to the final shell argument"
    shell = text[len(prefix) :]
    if any(char in shell for char in "$`;&|<>(){}*?[]!~\\#") or any(ord(char) < 32 and char not in " \t" for char in shell):
        return None, "operators, expansions, globs, and escapes are not completed"
    try:
        words = shlex.split(shell, posix=True)
    except ValueError:
        return None, "close the quoted path before completing it"

    trailing_space = bool(shell) and shell[-1] in " \t"
    if not words or (not trailing_space and len(words) < 2):
        return None, "command-name completion is disabled; complete a final path argument instead"
    if trailing_space:
        start = end = len(text)
        query = ""
    elif shell[-1] in "'\"":
        quote = shell[-1]
        opening = shell.rfind(quote, 0, len(shell) - 1)
        if opening < 0 or quote in shell[opening + 1 : -1] or (opening and not shell[opening - 1].isspace()):
            return None, "only one simply quoted final path argument is completed"
        start = len(prefix) + opening
        end = len(text)
        query = shell[opening + 1 : -1]
    else:
        start = len(prefix) + max(shell.rfind(" "), shell.rfind("\t")) + 1
        end = len(text)
        query = shell[start - len(prefix) :]
        if "'" in query or '"' in query:
            return None, "only one simply quoted final path argument is completed"

    if start > len(prefix) and any(char in shell[: start - len(prefix)] for char in "'\""):
        return None, "complex shell quoting is not completed"
    relative_prefix = "./" if query.startswith("./") else ""
    if query.startswith(("/", "~")):
        return None, "only workspace-relative paths can be completed"
    if relative_prefix:
        query = query[2:]
    if ".." in query.split("/"):
        return None, "parent-directory paths are not completed"
    return ShellPathToken(start, end, query, relative_prefix), None


def shell_path_replacement(token: ShellPathToken, path: str, kind: PathKind) -> str | None:
    """Quote a workspace-relative candidate as one POSIX shell word."""
    if not path or path.startswith("/") or ".." in path.rstrip("/").split("/"):
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return None
    prefix = token.relative_prefix or ("./" if path.startswith("-") else "")
    replacement = shlex.quote(prefix + path)
    return replacement + (" " if kind == "file" else "")


__all__ = ["ShellPathToken", "shell_path_replacement", "shell_path_token"]
