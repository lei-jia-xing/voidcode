"""Shared workspace read, write, edit and search tools."""

from __future__ import annotations

from voidcode.sdk.tools import Tool

from .edit_tool import edit
from .glob_tool import glob
from .grep_tool import grep
from .info import files_context
from .range_edit import range_edit as _range_edit
from .read_tool import read
from .write_tool import write


def create_tools() -> tuple[Tool, ...]:
    """Create the file plugin's tools; each public invoke owns its typed failure boundary."""
    return (read, write, edit, _range_edit, glob, grep)


__all__ = ["create_tools", "files_context"]
