"""Load distribution metadata only when a caller asks for the version."""

from typing import TYPE_CHECKING

__all__ = ["__version__"]

if TYPE_CHECKING:
    __version__: str
else:

    def __getattr__(name: str) -> str:
        if name != "__version__":
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        from importlib.metadata import PackageNotFoundError, version

        try:
            value = version("voidcode")
        except PackageNotFoundError:  # Source checkout without installed metadata.
            value = "0.0.0+unknown"
        globals()[name] = value
        return value
