"""Finite plugin-view dispatch over the typed view data union."""

from __future__ import annotations

from voidcode.sdk.views import (
    ChoicesViewData,
    ConfirmationViewData,
    FormViewData,
    PluginViewDescriptor,
    UiViewData,
    parse_view_data,
)

from .styles import Styles
from .ui_layout import render_ui_view
from .view_forms import InteractiveForm
from .view_overlays import InteractiveChoices, InteractiveConfirmation
from .view_renderers import render_static_view


class UnsupportedViewError(ValueError):
    """Raised when a plugin attempts to render an unrecognised view type."""


def render_plugin_view(descriptor: PluginViewDescriptor, width: int, styles: Styles | None = None) -> list[str]:
    """Render any finite view kind into ANSI rows.

    Raises UnsupportedViewError if the view_type is outside the finite kinds.
    """
    data = parse_view_data(descriptor.view_type, descriptor.data)

    if (rows := render_static_view(data, width, styles)) is not None:
        return rows
    if isinstance(data, UiViewData):
        return render_ui_view(data, width, styles)
    if isinstance(data, ChoicesViewData):
        return InteractiveChoices(data).render_rows(width, styles)
    if isinstance(data, ConfirmationViewData):
        return InteractiveConfirmation(data).render_rows(width, styles)
    if isinstance(data, FormViewData):
        return InteractiveForm(data).render_rows(width, styles)

    raise UnsupportedViewError(f"unsupported view type: {descriptor.view_type}")
