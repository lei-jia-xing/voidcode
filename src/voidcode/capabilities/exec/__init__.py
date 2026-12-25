"""Shared workspace execution capabilities and optional plugin factory.

Owns the shell execution tool: process-group lifetime,
bounded capture and the honest partial/settled reporting the runtime relies on.
It also owns background process management on the core's process lease:
supervised processes the host owns, whose identity this plugin persists so a
later host can report them honestly instead of guessing.
"""

from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, StrictBool

from voidcode.sdk.plugin import Plugin, parse_plugin_config

from .background_process import create_background_process_tool, prepare_exec_deactivation
from .background_tool import exec_context_contributor
from .process_reader import PROC_READER
from .shell_exec import create_shell_exec_tool


class _ExecPluginConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    auto_background: StrictBool | None = None


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    parsed = parse_plugin_config(config, "exec", _ExecPluginConfig)
    allow_auto_background = True if parsed.auto_background is None else parsed.auto_background
    return Plugin(
        tools=(create_shell_exec_tool(allow_auto_background=allow_auto_background), create_background_process_tool()),
        resource_readers=(PROC_READER,),
        context=exec_context_contributor,
        prepare_deactivate=prepare_exec_deactivation,
    )
