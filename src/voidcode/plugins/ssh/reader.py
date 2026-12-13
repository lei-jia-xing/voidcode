"""Read-only ``ssh://`` resource reader with remote line paging, enumeration, and search."""

from __future__ import annotations

import re
import shlex
from urllib.parse import unquote

from voidcode.capabilities.resource_pages import (
    enumeration_page,
    format_resource_text,
    raise_if_cancelled,
    render_text_resource_page,
    search_page,
)
from voidcode.sdk.resources import (
    MAX_RESOURCE_PAGE_BYTES,
    MAX_RESOURCE_PAGE_ITEMS,
    ResourceEnumEntry,
    ResourceEnumPage,
    ResourceEnumRequest,
    ResourcePage,
    ResourceReadCaller,
    ResourceReader,
    ResourceReaderServices,
    ResourceReadRequest,
    ResourceSearchMatch,
    ResourceSearchPage,
    ResourceSearchRequest,
)
from voidcode.sdk.tools import TOOL_OUTPUT_BYTES, OutputBounds

from .config import SshHostConfig, SshPluginConfig
from .transport import SshSessionPool, run_ssh_command

_DIR_MARKER = b"__VOIDCODE_SSH_DIR__\n"
_FILE_MARKER = b"__VOIDCODE_SSH_FILE__\n"
_ABSENT_EXIT = 44
_NOT_READABLE_TYPE_EXIT = 45
_GREP_LINE_RE = re.compile(r"^(.+?):([0-9]+):(.*)$")


def _parse_ssh_uri(uri: str) -> tuple[str | None, str]:
    """Parse ``ssh://``, ``ssh://<alias>``, ``ssh://<alias>/<rel>``, ``ssh://<alias>//<abs>``."""
    raw = uri.partition("://")[2]
    if not raw or raw == "/":
        return None, ""
    alias_part, sep, path_part = raw.partition("/")
    alias = unquote(alias_part)
    if not alias:
        raise ValueError(f"invalid ssh:// URI: {uri!r}")
    decoded_path = unquote(path_part) if sep else ""
    if "\x00" in decoded_path or "\n" in decoded_path or "\r" in decoded_path:
        raise ValueError(f"invalid control character in ssh:// path: {uri!r}")
    return alias, decoded_path


def _resolve_host(cfg: SshPluginConfig, alias: str) -> SshHostConfig:
    host_cfg = cfg.hosts.get(alias)
    if host_cfg is None:
        configured = ", ".join(sorted(cfg.hosts)) or "none"
        raise PermissionError(f"SSH host {alias!r} is not configured in plugins.ssh.config.hosts (configured: {configured})")
    return host_cfg


def _split_remote_scope(host_cfg: SshHostConfig, raw_path: str) -> tuple[str | None, str, bool]:
    """Return ``(base_cwd, target_path, is_absolute)`` so emitted paths round-trip cleanly.

    Absolute URIs (``ssh://<alias>//abs/path``) run without ``default_cwd`` and keep their
    leading ``/``. Relative URIs (``ssh://<alias>/<rel>``) ``cd`` into ``default_cwd`` first
    when configured so ``find``/``grep`` emit paths relative to ``default_cwd``, preventing
    double-prefixing when callers feed returned URIs back into ``read``.
    """
    if raw_path.startswith("/"):
        return None, raw_path, True
    target = raw_path.rstrip("/") or "."
    return host_cfg.default_cwd, target, False


def _prefix_cd(base_cwd: str | None) -> str:
    if not base_cwd:
        return ""
    return f"cd -- {shlex.quote(base_cwd)} 2>/dev/null || exit {_ABSENT_EXIT}; "


def _normalize_emitted_path(path: str, *, is_absolute: bool) -> str:
    if is_absolute:
        return path
    cleaned = path
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _format_uri(alias: str, path: str) -> str:
    return f"ssh://{alias}/{path}"


def _hosts_inventory_text(cfg: SshPluginConfig) -> str:
    if not cfg.hosts:
        return "No SSH hosts configured under plugins.ssh.config.hosts.\n"
    lines = ["Configured SSH hosts:"]
    for alias, entry in cfg.hosts.items():
        port_part = f":{entry.port}" if entry.port is not None else ""
        mode = " [read_only]" if entry.read_only else ""
        cwd = f" cwd={entry.default_cwd}" if entry.default_cwd else ""
        lines.append(f"- ssh://{alias}/ -> {entry.destination}{port_part}{cwd}{mode}")
    return "\n".join(lines) + "\n"


def _ssh_error(res_stderr: bytes, *, exit_code: int, action: str) -> RuntimeError:
    detail = res_stderr.decode("utf-8", errors="replace").strip() or f"exit code {exit_code}"
    return RuntimeError(f"ssh://{action} failed: {detail}")


def _render_remote_file_page(
    *,
    uri: str,
    alias: str,
    remote_path: str,
    raw_bytes: bytes,
    stream_truncated: bool,
    offset: int,
    page_limit: int,
) -> ResourcePage:
    if b"\x00" in raw_bytes:
        raise ValueError(f"remote file {remote_path} appears to be binary")
    if not raw_bytes:
        if offset > 1:
            raise ValueError(f"Offset {offset} is out of range for {uri}")
        body: dict[str, object] = {
            "path": uri,
            "type": "ssh_file",
            "offset": 1,
            "limit": page_limit,
            "next_offset": None,
            "truncated": False,
            "partial": False,
            "byte_count": 0,
            "line_count": 0,
            "raw_content": "",
            "alias": alias,
            "remote_path": remote_path,
        }
        return ResourcePage(output=format_resource_text(f"Read 0 lines from {uri}.", bounds=OutputBounds(source=uri)), body=body)

    if stream_truncated:
        # Cut back to the last complete line when remote byte capture hit the page cap.
        last_nl = raw_bytes.rfind(b"\n")
        if last_nl != -1:
            try:
                text = raw_bytes[: last_nl + 1].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"remote file {remote_path} is not valid UTF-8 text") from exc
        else:
            text = raw_bytes[:MAX_RESOURCE_PAGE_BYTES].decode("utf-8", errors="ignore")
    else:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"remote file {remote_path} is not valid UTF-8 text") from exc

    lines = text.splitlines(keepends=True)
    remote_has_more = stream_truncated or len(lines) > page_limit
    candidate_lines = lines[:page_limit]

    shown: list[str] = []
    bytes_used = 0
    clipped = False
    for line in candidate_lines:
        encoded = line.encode("utf-8")
        if bytes_used + len(encoded) > MAX_RESOURCE_PAGE_BYTES:
            if not shown:
                clipped = True
                prefix = encoded[:MAX_RESOURCE_PAGE_BYTES].decode("utf-8", errors="ignore")
                shown.append(prefix)
                bytes_used = len(prefix.encode("utf-8"))
            break
        shown.append(line)
        bytes_used += len(encoded)

    has_more = remote_has_more or len(shown) < len(candidate_lines) or clipped
    next_offset = offset + len(shown) if (remote_has_more or len(shown) < len(candidate_lines)) else None
    partial = offset > 1 or has_more
    raw_content = "".join(shown)
    label = f"Read {len(shown)} line(s) from {uri}"
    label += f"; continue with offset={next_offset}." if next_offset is not None else (" (truncated)." if clipped else ".")
    body = {
        "path": uri,
        "type": "ssh_file",
        "offset": offset,
        "limit": page_limit,
        "next_offset": next_offset,
        "truncated": has_more,
        "partial": partial,
        "byte_count": bytes_used,
        "line_count": len(shown),
        "raw_content": raw_content,
        "alias": alias,
        "remote_path": remote_path,
    }
    return ResourcePage(
        output=format_resource_text(
            label,
            raw_content=raw_content,
            next_offset=next_offset,
            truncated=has_more,
            partial=partial,
            bounds=OutputBounds(truncated=has_more, partial=partial, source=uri),
        ),
        body=body,
    )


def make_ssh_reader(cfg: SshPluginConfig, *, pool: SshSessionPool | None = None) -> ResourceReader:
    """Create the config-bound read-only ``ssh://`` resource reader."""

    def read_ssh_resource(
        request: ResourceReadRequest,
        caller: ResourceReadCaller,
        _services: ResourceReaderServices,
    ) -> ResourcePage | None:
        raise_if_cancelled(caller)
        if request.byte_offset is not None or request.byte_limit is not None:
            raise ValueError("ssh:// does not support byte_offset or byte_limit")

        alias, raw_path = _parse_ssh_uri(request.uri)
        if alias is None:
            return render_text_resource_page(
                uri=request.uri,
                text=_hosts_inventory_text(cfg),
                resource_type="ssh_hosts",
                offset=request.offset,
                limit=request.limit,
            )

        host_cfg = _resolve_host(cfg, alias)
        base_cwd, target, _is_abs = _split_remote_scope(host_cfg, raw_path)
        page_limit = min(request.limit if request.limit is not None else 2000, 2000)
        start = request.offset
        end = start + page_limit
        quoted = shlex.quote(target)
        script = (
            f"{_prefix_cd(base_cwd)}"
            f"P={quoted}; "
            'if [ -d "$P" ]; then printf "__VOIDCODE_SSH_DIR__\\n"; ls -la -- "$P"; '
            f'elif [ -f "$P" ]; then printf "__VOIDCODE_SSH_FILE__\\n"; sed -n "{start},{end}p;{end}q" -- "$P"; '
            f'elif [ -e "$P" ]; then exit {_NOT_READABLE_TYPE_EXIT}; '
            f"else exit {_ABSENT_EXIT}; fi"
        )
        res = run_ssh_command(
            cfg,
            host_cfg,
            script,
            timeout=cfg.default_timeout,
            max_output_bytes=MAX_RESOURCE_PAGE_BYTES + len(_FILE_MARKER) + 1024,
            abort_signal=caller.abort_signal,
            pool=pool,
        )
        if res.exit_code == _ABSENT_EXIT:
            return None
        if res.exit_code == _NOT_READABLE_TYPE_EXIT:
            raise ValueError(f"remote path is not a regular file or directory: {target}")
        if res.exit_code != 0:
            raise _ssh_error(res.stderr, exit_code=res.exit_code, action=f"{alias}/{raw_path}")

        if res.stdout.startswith(_DIR_MARKER):
            listing = res.stdout[len(_DIR_MARKER) :].decode("utf-8", errors="replace")
            return render_text_resource_page(
                uri=request.uri,
                text=listing,
                resource_type="ssh_dir",
                offset=request.offset,
                limit=request.limit,
                extra_body={"alias": alias, "remote_path": target},
            )
        if res.stdout.startswith(_FILE_MARKER):
            raw_bytes = res.stdout[len(_FILE_MARKER) :]
            return _render_remote_file_page(
                uri=request.uri,
                alias=alias,
                remote_path=target,
                raw_bytes=raw_bytes,
                stream_truncated=res.stdout_truncated,
                offset=start,
                page_limit=page_limit,
            )
        raise RuntimeError(f"unexpected ssh:// read response from {alias}")

    def enumerate_ssh_resources(
        request: ResourceEnumRequest,
        caller: ResourceReadCaller,
        _services: ResourceReaderServices,
    ) -> ResourceEnumPage | None:
        raise_if_cancelled(caller)
        alias, raw_path = _parse_ssh_uri(request.uri)
        if alias is None:
            entries = [
                ResourceEnumEntry(uri=f"ssh://{name}/", label=f"{entry.destination}{' [read_only]' if entry.read_only else ''}")
                for name, entry in cfg.hosts.items()
            ]
            return enumeration_page(request, entries)

        host_cfg = _resolve_host(cfg, alias)
        base_cwd, target, is_abs = _split_remote_scope(host_cfg, raw_path)
        limit_lines = MAX_RESOURCE_PAGE_ITEMS * 4
        script = (
            f"{_prefix_cd(base_cwd)}"
            f"P={shlex.quote(target)}; "
            f'[ -e "$P" ] || exit {_ABSENT_EXIT}; '
            f'find "$P" -maxdepth 4 -mindepth 1 2>/dev/null | head -n {limit_lines}'
        )
        res = run_ssh_command(
            cfg,
            host_cfg,
            script,
            timeout=cfg.default_timeout,
            max_output_bytes=TOOL_OUTPUT_BYTES,
            abort_signal=caller.abort_signal,
            pool=pool,
        )
        if res.exit_code == _ABSENT_EXIT:
            return None
        if res.exit_code != 0:
            raise _ssh_error(res.stderr, exit_code=res.exit_code, action=f"{alias}/{raw_path}")

        decoded = res.stdout.decode("utf-8", errors="replace")
        raw_lines = decoded.splitlines()
        capped = res.stdout_truncated or len(raw_lines) >= limit_lines
        if res.stdout_truncated and raw_lines:
            # Drop the potentially partial final line when byte capture hit the cap.
            raw_lines = raw_lines[:-1]
        paths = [_normalize_emitted_path(line, is_absolute=is_abs) for line in raw_lines if line]
        entries = [ResourceEnumEntry(uri=_format_uri(alias, item)) for item in sorted(paths) if item]
        page = enumeration_page(request, entries)
        if capped:
            return ResourceEnumPage(page.entries, page.next_offset, total_count=None)
        return page

    def search_ssh_resources(
        request: ResourceSearchRequest,
        caller: ResourceReadCaller,
        _services: ResourceReaderServices,
    ) -> ResourceSearchPage | None:
        raise_if_cancelled(caller)
        alias, raw_path = _parse_ssh_uri(request.uri)
        if alias is None:
            raise ValueError("ssh:// search requires a configured host alias (ssh://<alias>/<path>)")
        host_cfg = _resolve_host(cfg, alias)
        base_cwd, target, is_abs = _split_remote_scope(host_cfg, raw_path)
        flags = ["-rnIH"]
        flags.append("-E" if request.regex else "-F")
        if request.ignore_case:
            flags.append("-i")
        max_lines = request.offset + (request.limit or MAX_RESOURCE_PAGE_ITEMS) + 1
        grep_cmd = f'grep {" ".join(flags)} -- {shlex.quote(request.pattern)} "$P"'
        script = (
            f"{_prefix_cd(base_cwd)}"
            f"P={shlex.quote(target)}; "
            f'[ -e "$P" ] || exit {_ABSENT_EXIT}; '
            f"{{ rc=$({{ {{ {grep_cmd}; echo $? >&3; }} | head -n {max_lines} >&4; }} 3>&1); }} 4>&1; "
            'case "$rc" in 0|1|141) exit 0;; *) exit "${rc:-1}";; esac'
        )
        res = run_ssh_command(
            cfg,
            host_cfg,
            script,
            timeout=cfg.default_timeout,
            max_output_bytes=TOOL_OUTPUT_BYTES,
            abort_signal=caller.abort_signal,
            pool=pool,
        )
        if res.exit_code == _ABSENT_EXIT:
            return None
        if res.exit_code != 0:
            raise _ssh_error(res.stderr, exit_code=res.exit_code, action=f"{alias}/{raw_path}")

        decoded = res.stdout.decode("utf-8", errors="replace")
        raw_lines = decoded.splitlines()
        if res.stdout_truncated and raw_lines:
            raw_lines = raw_lines[:-1]
        matches: list[ResourceSearchMatch] = []
        for raw_line in raw_lines:
            matched = _GREP_LINE_RE.match(raw_line)
            if matched is None:
                continue
            emitted_path = _normalize_emitted_path(matched.group(1), is_absolute=is_abs)
            if not emitted_path:
                continue
            matches.append(
                ResourceSearchMatch(
                    uri=_format_uri(alias, emitted_path),
                    line=int(matched.group(2)),
                    text=matched.group(3)[:400],
                )
            )
        page = search_page(request, matches)
        if res.stdout_truncated and not page.truncated:
            return ResourceSearchPage(page.matches, page.next_offset, truncated=True)
        return page

    return ResourceReader(
        scheme="ssh",
        handler=read_ssh_resource,
        line_paging=True,
        inventory_uri="ssh://",
        enumerate=enumerate_ssh_resources,
        search=search_ssh_resources,
        detail=(
            "Read-only inspection, enumeration, and search across configured SSH hosts "
            "(ssh://<alias>/<path> relative to default_cwd, or ssh://<alias>//abs/path)."
        ),
    )
