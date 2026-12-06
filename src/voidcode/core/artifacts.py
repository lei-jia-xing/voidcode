"""Content-addressed artifacts the core owns under its state directory.

An artifact's path is its own digest, so identity and integrity are the same fact, a repeated spill
is free, and nothing is ever rewritten. Spill-then-commit is the contract that matters: the bytes
land at their final path before returning, so any durable result that references an artifact
commits strictly after the artifact exists. Nothing is garbage collected, and a spilled blob can
never be confused with an admitted plugin artifact (that is a directory, this is a file).
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Final, Protocol

#: Content address: a sha256 digest, and nothing else — never a caller-supplied path.
SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
#: One artifact is bounded so a runaway producer cannot exhaust the disk through this service.
MAX_ARTIFACT_BYTES: Final[int] = 256 * 1024 * 1024
#: Bounded page size for reading artifact and process-output chunks.
MAX_PAGE_BYTES: Final[int] = 256 * 1024

_MODE: Final[int] = 0o600
#: A media type is a bounded, printable claim; a claim that fails the bound is refused with
#: :class:`ArtifactError` rather than stored as a guess.
_MEDIA_TYPE_MAX: Final[int] = 128


class ArtifactError(ValueError):
    """A spill or read that the store refuses, always with a reason a caller can act on."""


class ArtifactNotFoundError(ArtifactError, LookupError):
    """The requested digest is well-formed but no artifact is stored under it."""


def _valid_media_type(value: str) -> bool:
    return bool(value) and len(value) <= _MEDIA_TYPE_MAX and all(char.isprintable() and char != "\x7f" for char in value)


def normalize_media_type(value: object) -> str:
    """Validate a producer's media-type claim; a refused claim is a visible error, not a default."""
    text = "" if value is None else str(value)
    if not _valid_media_type(text):
        raise ArtifactError("artifact media_type must be a short printable string")
    return text


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


@dataclass(slots=True)
class Spill:
    """One in-progress streaming write; private to the store until it is finalized."""

    owner: str
    path: Path
    media_type: str
    handle: BinaryIO
    digest: _Digest = field(default_factory=hashlib.sha256)
    written: int = 0

    def append(self, data: bytes) -> None:
        if self.written + len(data) > MAX_ARTIFACT_BYTES:
            raise ArtifactError(f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes")
        self.handle.write(data)
        self.digest.update(data)
        self.written += len(data)

    def close(self) -> None:
        with suppress(OSError):
            self.handle.close()


class ArtifactStore:
    """The workspace's artifact directory, used only through content addresses."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._spills: dict[str, Spill] = {}
        self._spills_lock = threading.Lock()

    def start_spill(self, media_type: str, *, owner: str) -> tuple[str, Spill]:
        self.root.mkdir(parents=True, exist_ok=True)
        spill_id = uuid.uuid4().hex
        # The temporary name is dot-prefixed and is not a digest, so it can never be read back
        # as an artifact, even while the write is still in flight.
        path = self.root / f".spill-{spill_id}"
        handle = path.open("xb")
        try:
            os.chmod(path, _MODE)
        except BaseException:
            handle.close()
            path.unlink(missing_ok=True)
            raise
        spill = Spill(owner=owner, path=path, media_type=media_type, handle=handle)
        with self._spills_lock:
            self._spills[spill_id] = spill
        return spill_id, spill

    def spill(self, spill_id: str) -> Spill:
        with self._spills_lock:
            spill = self._spills.get(spill_id)
        if spill is None:
            raise ArtifactError(f"unknown spill: {spill_id!r}")
        return spill

    def finish(self, spill_id: str) -> tuple[str, int, str]:
        """Publish the spill under its digest and return `(sha256, bytes, media_type)`."""
        spill = self.spill(spill_id)
        with self._spills_lock:
            self._spills.pop(spill_id, None)
        try:
            spill.handle.flush()
            os.fsync(spill.handle.fileno())
        except OSError:
            pass
        spill.close()
        digest = spill.digest.hexdigest()
        destination = self.root / digest
        try:
            # A hard link publishes atomically and refuses an existing path, so a stored artifact
            # is never rewritten and a collision is visible rather than silent.
            os.link(spill.path, destination)
        except FileExistsError:
            # Identity is the digest: the same bytes are already stored, so this is a no-op.
            pass
        finally:
            spill.path.unlink(missing_ok=True)
        if destination.stat().st_size != spill.written:
            raise ArtifactError(f"stored artifact {digest} does not match the spilled bytes")
        self._write_media_type(digest, spill.media_type)
        self._sync_directory()
        return digest, spill.written, self.media_type(digest)

    def _write_media_type(self, digest: str, media_type: str) -> None:
        """Record the producer's type claim once; the bytes stay addressed by content alone."""
        if not media_type:
            return
        sidecar = self.root / f"{digest}.media"
        temp = self.root / f".media-{uuid.uuid4().hex}"
        try:
            descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _MODE)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(media_type)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temp, sidecar)
            except FileExistsError:
                # Another producer already stored these bytes with a type: the first claim stands.
                pass
        finally:
            temp.unlink(missing_ok=True)

    def _sync_directory(self) -> None:
        """Make the new name durable before any fact that references it may commit."""
        o_directory = getattr(os, "O_DIRECTORY", None)
        if o_directory is None:
            return
        try:
            fd = os.open(self.root, os.O_RDONLY | o_directory)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def discard(self, spill_id: str) -> None:
        with self._spills_lock:
            spill = self._spills.pop(spill_id, None)
        if spill is not None:
            spill.close()
            spill.path.unlink(missing_ok=True)

    def discard_owner(self, token: str) -> None:
        """Drop the unfinished spills of one lease; a lease can never outlive its own bytes."""
        with self._spills_lock:
            owned = [spill_id for spill_id, spill in self._spills.items() if spill.owner == token]
        for spill_id in owned:
            self.discard(spill_id)

    def resolve(self, sha256: str) -> Path:
        """The path of one stored artifact, refused for anything that is not a digest."""
        if not isinstance(sha256, str) or SHA256_PATTERN.fullmatch(sha256) is None:
            raise ArtifactError("artifact reference must be a lowercase sha256 digest")
        path = self.root / sha256
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise ArtifactNotFoundError(f"artifact is not stored: {sha256}")
        except FileNotFoundError:
            raise ArtifactNotFoundError(f"artifact is not stored: {sha256}") from None
        return path

    def media_type(self, sha256: str) -> str:
        """The media type the artifact was stored with, when its producer declared one.

        The bytes are addressed by content, so their type is a claim stored beside them: the first
        declaration wins and a later reader with no declaration of its own recovers this one.
        """
        sidecar = self.root / f"{sha256}.media"
        try:
            value = sidecar.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        return value if _valid_media_type(value) else ""

    def read(self, sha256: str, *, offset: int, limit: int) -> tuple[bytes, int, bool, str]:
        """Read one bounded page; returns `(data, total_bytes, eof, media_type)`."""
        if type(offset) is not int or offset < 0:
            raise ArtifactError("artifact offset must be a non-negative integer")
        if type(limit) is not int or limit <= 0 or limit > MAX_PAGE_BYTES:
            raise ArtifactError(f"artifact page limit must be an integer between 1 and {MAX_PAGE_BYTES}")
        path = self.resolve(sha256)
        total = path.stat().st_size
        if offset >= total:
            return b"", total, True, self.media_type(sha256)
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(limit)
        return data, total, offset + len(data) >= total, self.media_type(sha256)
