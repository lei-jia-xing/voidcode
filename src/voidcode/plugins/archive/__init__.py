"""Optional read-only ``archive://`` resource plugin for zip/tar/whl inspection."""

from __future__ import annotations

import tarfile
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from voidcode.capabilities.files._common import resolve_workspace_path
from voidcode.capabilities.resource_pages import raise_if_cancelled, render_text_resource_page
from voidcode.sdk.plugin import Plugin
from voidcode.sdk.resources import (
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSchemeCaps,
)

_MAX_ARCHIVE_LIST_ENTRIES = 2000
_MAX_MEMBER_BYTES = 512 * 1024
_MAX_COMPRESSION_RATIO = 100
_TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")


def _clean_member_path(raw: str) -> str:
    text = unquote(raw).lstrip("/")
    if not text or "\x00" in text:
        raise ValueError(f"invalid archive member path: {raw!r}")
    posix = PurePosixPath(text)
    if any(part in {"", ".", ".."} for part in posix.parts):
        raise ValueError(f"archive member path cannot traverse: {raw!r}")
    return posix.as_posix()


def _is_tar_archive(path: Path) -> bool:
    name = path.name.lower()
    return any(name.endswith(suffix) for suffix in _TAR_SUFFIXES)


def _decode_member_bytes(raw: bytes, *, member: str) -> str:
    if b"\x00" in raw[:4096]:
        raise ValueError(f"archive member is binary: {member}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"archive member is not valid UTF-8 text: {member}") from exc


def _list_zip(archive_path: Path) -> str:
    with zipfile.ZipFile(archive_path) as zf:
        infos = zf.infolist()
        lines = [f"{info.filename} ({'dir' if info.is_dir() else f'{info.file_size} bytes'})" for info in infos[:_MAX_ARCHIVE_LIST_ENTRIES]]
        if len(infos) > _MAX_ARCHIVE_LIST_ENTRIES:
            lines.append(f"... ({len(infos) - _MAX_ARCHIVE_LIST_ENTRIES} more entries)")
        return "\n".join(lines) + ("\n" if lines else "")


def _read_zip_member(archive_path: Path, member: str) -> str | None:
    with zipfile.ZipFile(archive_path) as zf:
        try:
            info = zf.getinfo(member)
        except KeyError:
            return None
        if info.is_dir():
            raise ValueError(f"archive member is a directory: {member}")
        if info.file_size > _MAX_MEMBER_BYTES:
            raise ValueError(f"archive member {member} exceeds {_MAX_MEMBER_BYTES}-byte limit")
        if info.compress_size > 0 and (info.file_size / info.compress_size) > _MAX_COMPRESSION_RATIO:
            raise ValueError(f"archive member {member} exceeds safe compression ratio")
        with zf.open(info, "r") as handle:
            raw = handle.read(_MAX_MEMBER_BYTES + 1)
        if len(raw) > _MAX_MEMBER_BYTES:
            raise ValueError(f"archive member {member} exceeded {_MAX_MEMBER_BYTES}-byte limit during decompression")
        return _decode_member_bytes(raw, member=member)


def _list_tar(archive_path: Path) -> str:
    with tarfile.open(archive_path, mode="r:*") as tf:
        members = tf.getmembers()
        lines = [f"{m.name} ({'dir' if m.isdir() else f'{m.size} bytes'})" for m in members[:_MAX_ARCHIVE_LIST_ENTRIES]]
        if len(members) > _MAX_ARCHIVE_LIST_ENTRIES:
            lines.append(f"... ({len(members) - _MAX_ARCHIVE_LIST_ENTRIES} more entries)")
        return "\n".join(lines) + ("\n" if lines else "")


def _read_tar_member(archive_path: Path, member: str) -> str | None:
    with tarfile.open(archive_path, mode="r:*") as tf:
        try:
            info = tf.getmember(member)
        except KeyError:
            return None
        if info.issym() or info.islnk():
            raise PermissionError(f"archive member is a symlink or hardlink: {member}")
        if not info.isreg():
            raise ValueError(f"archive member is not a regular file: {member}")
        if info.size > _MAX_MEMBER_BYTES:
            raise ValueError(f"archive member {member} exceeds {_MAX_MEMBER_BYTES}-byte limit")
        extracted = tf.extractfile(info)
        if extracted is None:
            return None
        with extracted:
            raw = extracted.read(_MAX_MEMBER_BYTES + 1)
        if len(raw) > _MAX_MEMBER_BYTES:
            raise ValueError(f"archive member {member} exceeded {_MAX_MEMBER_BYTES}-byte limit")
        return _decode_member_bytes(raw, member=member)


def read_archive_resource(
    request: ResourceReadRequest,
    caller: ResourceReadCaller,
    _services: ResourceReaderServices,
) -> ResourcePage | None:
    raise_if_cancelled(caller)
    if request.byte_offset is not None or request.byte_limit is not None:
        raise ValueError("archive:// does not support byte_offset or byte_limit")

    spec = request.uri[len("archive://") :]
    raw_path, sep, raw_member = spec.partition("!")
    if not raw_path.strip():
        raise ValueError("archive:// URI requires an archive file path")

    archive_path, relative = resolve_workspace_path(caller.workspace, unquote(raw_path), allow_outside_workspace=False)
    if not archive_path.is_file():
        return None

    is_tar = _is_tar_archive(archive_path)
    is_zip = archive_path.suffix.lower() in {".zip", ".whl", ".jar"}
    if not is_tar and not is_zip:
        raise ValueError(f"unsupported archive format: {relative}")

    if not sep:
        listing = _list_tar(archive_path) if is_tar else _list_zip(archive_path)
        return render_text_resource_page(
            uri=request.uri,
            text=listing,
            resource_type="archive_listing",
            offset=request.offset,
            limit=request.limit,
            extra_body={"archive": relative},
        )

    member = _clean_member_path(raw_member)
    content = _read_tar_member(archive_path, member) if is_tar else _read_zip_member(archive_path, member)
    if content is None:
        return None
    return render_text_resource_page(
        uri=request.uri,
        text=content,
        resource_type="archive_member",
        offset=request.offset,
        limit=request.limit,
        extra_body={"archive": relative, "member": member},
    )


ARCHIVE_READER = ResourceReader(
    scheme="archive",
    handler=read_archive_resource,
    capabilities=ResourceSchemeCaps(
        scheme="archive",
        enumerable=False,
        searchable=False,
        line_paging=True,
        byte_paging=False,
        detail="Read-only listing and UTF-8 member inspection for .zip/.whl/.tar.* archives.",
    ),
)


def create_plugin(config: Mapping[str, object] | None = None) -> Plugin:
    unknown = sorted(set(config or {}) - {"providers"})
    if unknown:
        raise ValueError(f"archive config does not support field: {unknown[0]}")
    return Plugin(resource_readers=(ARCHIVE_READER,))
