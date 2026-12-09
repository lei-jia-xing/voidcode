"""Whole-artifact read bounds and service response validation."""

from __future__ import annotations

import hashlib

import pytest

from voidcode.sdk.services import ArtifactPage, ArtifactReadLimitExceeded, ArtifactReadStalled, ArtifactReference, read_artifact_bytes


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.artifact = ArtifactReference(hashlib.sha256(data).hexdigest(), len(data))
        self.requests: list[tuple[int, int]] = []

    def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
        assert sha256 == self.artifact.sha256
        self.requests.append((offset, limit))
        data = self.data[offset : offset + limit]
        return ArtifactPage(self.artifact, offset, data, offset + len(data) >= len(self.data))


def test_reads_whole_artifact_in_bounded_byte_pages() -> None:
    reader = _Reader(b"x" * 65535 + "🙂".encode())
    assert read_artifact_bytes(reader, reader.artifact.sha256, max_bytes=len(reader.data)) == reader.data
    assert reader.requests == [(0, 65536), (65536, len(reader.data) - 65536 + 1)]


def test_refuses_size_limit_after_first_page() -> None:
    reader = _Reader(b"x" * (65536 * 2))
    with pytest.raises(ArtifactReadLimitExceeded) as raised:
        read_artifact_bytes(reader, reader.artifact.sha256, max_bytes=65536)
    assert raised.value.total_bytes == len(reader.data)
    assert reader.requests == [(0, 65536)]


@pytest.mark.parametrize("eof", [False, True])
def test_refuses_empty_page_before_reported_end(eof: bool) -> None:
    artifact = ArtifactReference("a" * 64, 4)

    class Reader:
        def read_artifact(self, sha256: str, *, offset: int = 0, limit: int = 65536) -> ArtifactPage:
            return ArtifactPage(artifact, offset, b"", eof)

    error = ValueError if eof else ArtifactReadStalled
    message = "inconsistent size or EOF" if eof else "made no progress"
    with pytest.raises(error, match=message):
        read_artifact_bytes(Reader(), artifact.sha256)
