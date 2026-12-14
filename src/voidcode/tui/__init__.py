"""Generic RPC-backed TUI and client for the VoidCode core."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import CoreRpcClient
    from .entrypoint import run_embedded_tui, run_tui
    from .local_client import CoreLocalClient
    from .terminal_app import CoreTuiApp
    from .views import (
        InteractiveChoices,
        InteractiveConfirmation,
        InteractiveForm,
        UnsupportedViewError,
        render_plugin_view,
    )

_EXPORTS: dict[str, str] = {
    "CoreRpcClient": "client",
    "CoreLocalClient": "local_client",
    "CoreTuiApp": "terminal_app",
    "InteractiveChoices": "views",
    "InteractiveConfirmation": "views",
    "InteractiveForm": "views",
    "UnsupportedViewError": "views",
    "render_plugin_view": "views",
    "run_embedded_tui": "entrypoint",
    "run_tui": "entrypoint",
}

__all__ = [
    "InteractiveChoices",
    "InteractiveConfirmation",
    "InteractiveForm",
    "CoreRpcClient",
    "CoreLocalClient",
    "CoreTuiApp",
    "UnsupportedViewError",
    "render_plugin_view",
    "run_embedded_tui",
    "run_tui",
]


def __getattr__(name: str) -> object:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module_name}", __name__), name)
    globals()[name] = value
    return value
