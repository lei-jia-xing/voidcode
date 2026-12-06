"""Package-local static Markdown prompt template loader."""

from __future__ import annotations

from collections.abc import Mapping
from importlib.resources import files
from string import Template


def load_prompt(
    package: str | None,
    relative_path: str,
    *,
    substitutions: Mapping[str, object] | None = None,
) -> str:
    """Load one UTF-8 static prompt template shipped inside ``package``.

    Uses strict ``string.Template.substitute`` when ``substitutions`` is supplied so
    missing placeholders fail loudly instead of silently passing raw ``$vars`` to a model.
    """
    if not package:
        raise ValueError("load_prompt requires a non-empty package name")
    parts = [segment for segment in relative_path.split("/") if segment]
    if not parts or any(segment in (".", "..") for segment in parts):
        raise ValueError(f"invalid prompt resource path: {relative_path!r}")
    raw = files(package).joinpath(*parts).read_text(encoding="utf-8")
    text = raw.strip()
    if not text:
        raise ValueError(f"prompt resource is empty: {package}:{relative_path}")
    if substitutions is None:
        return text
    return Template(text).substitute(substitutions)
