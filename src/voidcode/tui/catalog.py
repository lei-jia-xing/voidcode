"""Catalog lifecycle for the TUI: acquire, cache, surface failures, recover.

State lives on ``CoreTuiApp``; these functions own the one cache/retry policy.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from voidcode.sdk.commands import CommandDescriptor, PluginCatalogEntry

from .formatting import prefixed_rows, resolve_keymaps, safe
from .input_catalog import InputCatalog

if TYPE_CHECKING:
    from .terminal_app import CoreTuiApp

logger = logging.getLogger(__name__)


def cache(
    app: CoreTuiApp,
    commands: tuple[CommandDescriptor, ...],
    revision: str,
    *,
    plugins: tuple[PluginCatalogEntry, ...] | None = None,
) -> None:
    """Replace the displayed revision and its compiled input routes."""
    app.state.catalog_error = None
    if plugins is not None:
        app.state.catalog_plugins = plugins
    previous = app._input_catalog
    if previous.revision == revision and previous.commands == commands:
        return
    app._input_catalog = InputCatalog(commands, revision=revision)
    app._shortcut_bindings, app._shortcut_conflicts, app._client_key_bindings, app._action_chords = resolve_keymaps(
        commands,
        overrides=app._tui_keys,
    )
    app._completion.cancel()
    if app.composer.completion:
        app._sync_input_completion()


def unavailable(app: CoreTuiApp, detail: str | None = None, *, rows: list[str] | None = None) -> None:
    """One visible, retryable status for every catalog-dependent action."""
    if detail is not None:
        app.state.catalog_error = detail
    if app.state.catalog_error is None:
        app.state.catalog_error = "unknown error"
    app.status_line = f"Catalog unavailable: {safe(app.state.catalog_error)} (retry)"
    if rows is not None:
        rows.extend(prefixed_rows("Error: command catalog:", f"{app.state.catalog_error} (retry)", app.styles, slot="error"))


def load(app: CoreTuiApp, *, rows: list[str] | None = None) -> bool:
    """Fetch the command catalog; failures are visible, never raised into the loop."""
    try:
        catalog = app.client.command_catalog()
    except Exception as exc:
        logger.warning("command catalog unavailable", exc_info=True)
        unavailable(app, safe(exc) or type(exc).__name__, rows=rows)
        return False
    cache(app, catalog.commands, catalog.revision_id, plugins=catalog.plugins)
    return True


def invalidate(app: CoreTuiApp, revision: str) -> None:
    """Drop obsolete routes immediately, whichever of the receipt or stream event arrives first."""
    if app.catalog_revision and app.catalog_revision != revision:
        cache(app, (), "", plugins=())


def get(app: CoreTuiApp, *, retry: bool = False) -> tuple[CommandDescriptor, ...]:
    """Cached catalog, or one visible failure when none can be acquired.

    Automatic UI paths pass ``retry=False`` so a failed load is reported
    without hammering the server on every keystroke; explicit actions pass
    ``retry=True`` because the user asked for this action now.
    """
    if app.catalog_revision:
        return app._input_catalog.commands
    if app.state.catalog_error is not None and not retry:
        return ()
    load(app)
    return app._input_catalog.commands


def displayed_revision(app: CoreTuiApp) -> str:
    """Revision rendered overlays capture; catalog failure is visible, not blank-silent."""
    get(app)
    if not app.catalog_revision:
        unavailable(app)
    return app.catalog_revision
