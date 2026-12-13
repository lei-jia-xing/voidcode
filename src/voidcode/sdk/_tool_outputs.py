"""Tool output variants, content rendering, and model-output bounds."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from .services.artifacts import ArtifactReference

TOOL_OUTPUT_BYTES: Final[int] = 50 * 1024
#: Raster image MIME types the model attachment path renders as media. Other
#: image formats (notably SVG) stay readable text presentations instead.
RASTER_IMAGE_MIMES: Final[frozenset[str]] = frozenset({"image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"})


def sniff_raster_image_mime(sample: bytes) -> str | None:
    """The raster MIME type proven by magic bytes, or ``None`` for anything else.

    The returned JPEG type is always the canonical ``image/jpeg``; ``image/jpg``
    is only accepted as an input spelling by callers that normalize it.
    """
    if sample.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if sample.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if sample.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(sample) >= 12 and sample[:4] == b"RIFF" and sample[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True, slots=True)
class OutputBounds:
    """Resource bounds and recovery identity; ``reference`` is not a page cursor.

    ``TextOutput.text`` is the selected content already chosen by its producer, so hosts must
    preserve it rather than re-reading ``reference`` from byte zero. A typed textual
    ``ArtifactReference`` on ``EmptyOutput`` instead identifies content intentionally kept out
    of line; a host may page that resource into its model projection while retaining
    ``presentation`` as its summary.
    """

    truncated: bool = False
    partial: bool = False
    reference: ArtifactReference | str | None = None
    source: str | None = None
    fallback_reason: str | None = None


@dataclass(frozen=True, slots=True)
class TextOutput:
    text: str
    presentation: str | None = None
    bounds: OutputBounds = OutputBounds()


@dataclass(frozen=True, slots=True)
class EmptyOutput:
    presentation: str | None = None
    bounds: OutputBounds = OutputBounds()


@dataclass(frozen=True, slots=True)
class AttachmentOutput:
    mime: str
    data_uri: str | None
    presentation: str | None = None
    bounds: OutputBounds = OutputBounds()


@dataclass(frozen=True, slots=True)
class TextPart:
    """One ordered inline text segment; ``reference`` is spilled full text when compacted."""

    text: str
    reference: ArtifactReference | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.text, str):
            raise ValueError("text part text must be a string")
        if self.reference is not None and not isinstance(self.reference, ArtifactReference):
            raise ValueError("text part reference must be an artifact reference or null")


@dataclass(frozen=True, slots=True)
class MediaPart:
    """One ordered media segment; ``presentation`` is the required readable fallback."""

    reference: ArtifactReference
    mime: str
    presentation: str

    def __post_init__(self) -> None:
        if not isinstance(self.reference, ArtifactReference):
            raise ValueError("media part requires an artifact reference")
        if not isinstance(self.mime, str) or not self.mime:
            raise ValueError("media part mime must be a non-empty string")
        if not isinstance(self.presentation, str) or not self.presentation:
            raise ValueError("media part presentation must be a non-empty string")


def normalized_table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> tuple[tuple[str, ...], tuple[tuple[str, ...], ...]]:
    """Validate/normalize a string matrix. ``str``/``bytes`` are never sequences here."""
    if isinstance(columns, (str, bytes)):
        raise ValueError("table columns must be a sequence of strings")
    try:
        cols = tuple(columns)
    except TypeError:
        raise ValueError("table columns must be a sequence of strings") from None
    if not cols:
        raise ValueError("table requires at least one column")
    for column in cols:
        if not isinstance(column, str):
            raise ValueError("table column must be a string")
    if isinstance(rows, (str, bytes)):
        raise ValueError("table rows must be a sequence of rows")
    try:
        raw_rows = tuple(rows)
    except TypeError:
        raise ValueError("table rows must be a sequence of rows") from None
    normalized: list[tuple[str, ...]] = []
    for row in raw_rows:
        if isinstance(row, (str, bytes)) or not isinstance(row, (tuple, list)):
            raise ValueError("table row must be a sequence of strings")
        cells = tuple(row)
        if len(cells) != len(cols):
            raise ValueError("table row length must match columns")
        for cell in cells:
            if not isinstance(cell, str):
                raise ValueError("table cell must be a string")
        normalized.append(cells)
    return cols, tuple(normalized)


@dataclass(frozen=True, slots=True)
class TablePart:
    """One ordered string-matrix segment; truncation requires a complete-data reference."""

    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...] = ()
    total_rows: int | None = None
    reference: ArtifactReference | None = None
    presentation: str | None = None

    def __post_init__(self) -> None:
        columns, rows = normalized_table(self.columns, self.rows)
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "rows", rows)
        if self.total_rows is not None:
            if type(self.total_rows) is not int or self.total_rows < 0:
                raise ValueError("table total_rows must be a non-negative integer or null")
            if self.total_rows < len(self.rows):
                raise ValueError("table total_rows must cover inline rows")
        if self.reference is not None and not isinstance(self.reference, ArtifactReference):
            raise ValueError("table reference must be an artifact reference or null")
        if self.total_rows is not None and self.total_rows > len(self.rows) and self.reference is None:
            raise ValueError("truncated table requires a reference to complete data")
        if self.presentation is not None and not isinstance(self.presentation, str):
            raise ValueError("table presentation must be a string or null")


@dataclass(frozen=True, slots=True)
class JsonPart:
    """One ordered JSON segment; complete JSON lives at ``reference``, ``preview`` is inline."""

    reference: ArtifactReference
    preview: str
    media_type: str = "application/json"

    def __post_init__(self) -> None:
        if not isinstance(self.reference, ArtifactReference):
            raise ValueError("json part requires an artifact reference")
        if not isinstance(self.preview, str) or not self.preview:
            raise ValueError("json preview must be a non-empty string")
        if not isinstance(self.media_type, str) or not self.media_type:
            raise ValueError("json media_type must be a non-empty string")


type ContentPart = TextPart | MediaPart | TablePart | JsonPart


@dataclass(frozen=True, slots=True)
class CompositeOutput:
    """Ordered mixed content; ``presentation`` is the overall readable summary."""

    parts: tuple[ContentPart, ...]
    presentation: str | None = None
    bounds: OutputBounds = OutputBounds()

    def __post_init__(self) -> None:
        if not isinstance(self.parts, tuple):
            try:
                object.__setattr__(self, "parts", tuple(self.parts))
            except TypeError:
                raise ValueError("composite parts must be a sequence of parts") from None
        if not self.parts:
            raise ValueError("composite output requires at least one part")
        for part in self.parts:
            if not isinstance(part, (TextPart, MediaPart, TablePart, JsonPart)):
                raise ValueError(f"composite part has invalid type: {type(part).__name__}")
        if self.presentation is not None and not isinstance(self.presentation, str):
            raise ValueError("composite presentation must be a string or null")
        if not isinstance(self.bounds, OutputBounds):
            raise ValueError("composite bounds must be OutputBounds")


type ToolOutput = TextOutput | EmptyOutput | AttachmentOutput | CompositeOutput


def content_part_text(part: ContentPart) -> str:
    """One part's ordered readable text; references stay as URIs, never inlined bytes."""
    if isinstance(part, TextPart):
        if part.reference is not None:
            suffix = f"[full text: {part.reference.uri}]"
            return f"{part.text}\n{suffix}" if part.text else suffix
        return part.text
    if isinstance(part, MediaPart):
        return f"{part.presentation} [{part.mime}, {part.reference.bytes} bytes, {part.reference.uri}]"
    if isinstance(part, TablePart):
        lines = ["\t".join(part.columns)]
        lines.extend("\t".join(row) for row in part.rows)
        table_text = "\n".join(lines)
        if part.presentation:
            table_text = f"{part.presentation}\n{table_text}"
        if part.total_rows is not None and part.total_rows > len(part.rows) and part.reference is not None:
            table_text += f"\n[showing {len(part.rows)}/{part.total_rows} rows; full table: {part.reference.uri}]"
        return table_text
    return f"{part.preview}\n[full JSON: {part.reference.uri}]"


def clip_utf8_bytes(text: str, max_bytes: int) -> tuple[str, bool]:
    """Slice ``text`` on a clean UTF-8 codepoint boundary within ``max_bytes``."""
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError("max_bytes must be a non-negative integer")
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True


def composite_ordered_text(output: CompositeOutput) -> str:
    """All parts in order, joined for model projection, history, and compaction."""
    rendered = [content_part_text(part) for part in output.parts]
    return "\n\n".join(text for text in rendered if text)
