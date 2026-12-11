"""Shared workspace execution capabilities and optional plugin factory.

Owns the shell execution tool: process-group lifetime,
bounded capture and the honest partial/settled reporting the runtime relies on.
It also owns background process management on the core's process lease:
supervised processes the host owns, whose identity this plugin persists so a
later host can report them honestly instead of guessing.
"""

from collections.abc import Mapping

from voidcode.sdk.plugin import Plugin, strict_plugin_config

from .background_process import BackgroundProcessTool, prepare_exec_deactivation
from .background_tool import exec_context_contributor
from .process_reader import PROC_READER
from .shell_exec import ShellExecTool


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    strict_plugin_config(config, "exec")
    return Plugin(
        tools=(ShellExecTool(), BackgroundProcessTool()),
        resource_readers=(PROC_READER,),
        context=exec_context_contributor,
        prepare_deactivate=prepare_exec_deactivation,
    )
