"""Read-only ``ssh://`` resource reader with file reading, directory enumeration, and pattern search."""

from __future__ import annotations

import fnmatch
import shlex
from urllib.parse import unquote

from voidcode.capabilities.resource_pages import enumeration_page, raise_if_cancelled, render_text_resource_page, search_page
from voidcode.sdk.resources import (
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
from voidcode.sdk.tools import TOOL_OUTPUT_BYTES

from .config import SshHostConfig, SshPluginConfig
from .transport import run_ssh_command

_MAX_REMOTE_READ_BYTES = 1024 * 1024
_DIR_MARKER = b"__VOIDCODE_SSH_DIR__\n"
_FILE_MARKER = b"__VOIDCODE_SSH_FILE__\n"
_ABSENT_EXIT = 44
_NOT_READABLE_TYPE_EXIT = 45


def _parse_ssh_uri(uri: str) -> tuple[str | None, str]:
    """Parse ``ssh://``, ``ssh://<alias>``, ``ssh://<alias>/<rel>``, ``ssh://<alias>//<abs>``."""
    raw = uri[len("ssh://") :]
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


def _effective_remote_path(host_cfg: SshHostConfig, raw_path: str) -> str:
    if not raw_path:
        return host_cfg.default_cwd or "."
    if raw_path.startswith("/"):
        return raw_path
    if host_cfg.default_cwd:
        base = host_cfg.default_cwd.rstrip("/")
        return f"{base}/{raw_path}"
    return raw_path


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


def make_ssh_reader(cfg: SshPluginConfig) -> ResourceReader:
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
        remote_path = _effective_remote_path(host_cfg, raw_path)
        quoted = shlex.quote(remote_path)
        script = (
            f"P={quoted}; "
            'if [ -d "$P" ]; then printf "__VOIDCODE_SSH_DIR__\\n"; ls -la -- "$P"; '
            f'elif [ -f "$P" ]; then printf "__VOIDCODE_SSH_FILE__\\n"; head -c {_MAX_REMOTE_READ_BYTES + 1} -- "$P"; '
            f'elif [ -e "$P" ]; then exit {_NOT_READABLE_TYPE_EXIT}; '
            f"else exit {_ABSENT_EXIT}; fi"
        )
        res = run_ssh_command(
            cfg,
            host_cfg,
            script,
            timeout=cfg.default_timeout,
            max_output_bytes=_MAX_REMOTE_READ_BYTES + len(_FILE_MARKER) + 128,
            abort_signal=caller.abort_signal,
        )
        if res.exit_code == _ABSENT_EXIT:
            return None
        if res.exit_code == _NOT_READABLE_TYPE_EXIT:
            raise ValueError(f"remote path is not a regular file or directory: {remote_path}")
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
                extra_body={"alias": alias, "remote_path": remote_path},
            )
        if res.stdout.startswith(_FILE_MARKER):
            raw_bytes = res.stdout[len(_FILE_MARKER) :]
            if len(raw_bytes) > _MAX_REMOTE_READ_BYTES:
                raise ValueError(f"remote file {remote_path} exceeds {_MAX_REMOTE_READ_BYTES}-byte limit")
            if b"\x00" in raw_bytes[:4096]:
                raise ValueError(f"remote file {remote_path} appears to be binary")
            try:
                content = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"remote file {remote_path} is not valid UTF-8 text") from exc
            return render_text_resource_page(
                uri=request.uri,
                text=content,
                resource_type="ssh_file",
                offset=request.offset,
                limit=request.limit,
                extra_body={"alias": alias, "remote_path": remote_path},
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
        glob_pat: str | None = None
        clean_raw = raw_path
        if any(ch in raw_path for ch in ("*", "?", "[")):
            if "/" in raw_path:
                clean_raw, glob_pat = raw_path.rsplit("/", 1)
            else:
                clean_raw, glob_pat = "", raw_path
        remote_path = _effective_remote_path(host_cfg, clean_raw)
        limit_lines = MAX_RESOURCE_PAGE_ITEMS * 4
        script = f'P={shlex.quote(remote_path)}; [ -e "$P" ] || exit {_ABSENT_EXIT}; find "$P" -maxdepth 4 -mindepth 1 | head -n {limit_lines}'
        res = run_ssh_command(
            cfg,
            host_cfg,
            script,
            timeout=cfg.default_timeout,
            max_output_bytes=TOOL_OUTPUT_BYTES,
            abort_signal=caller.abort_signal,
        )
        if res.exit_code == _ABSENT_EXIT:
            return None
        if res.exit_code != 0:
            raise _ssh_error(res.stderr, exit_code=res.exit_code, action=f"{alias}/{raw_path}")

        paths = [line for line in res.stdout.decode("utf-8", errors="replace").splitlines() if line]
        if glob_pat:
            paths = [item for item in paths if fnmatch.fnmatchcase(item, glob_pat) or fnmatch.fnmatchcase(item.rsplit("/", 1)[-1], glob_pat)]
        entries = [ResourceEnumEntry(uri=_format_uri(alias, item)) for item in sorted(paths)]
        return enumeration_page(request, entries)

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
        remote_path = _effective_remote_path(host_cfg, raw_path)
        flags = ["-rnI", "-m", str(MAX_RESOURCE_PAGE_ITEMS + 1)]
        flags.append("-E" if request.regex else "-F")
        if request.ignore_case:
            flags.append("-i")
        script = (
            f"P={shlex.quote(remote_path)}; "
            f'[ -e "$P" ] || exit {_ABSENT_EXIT}; '
            f'grep {" ".join(flags)} -- {shlex.quote(request.pattern)} "$P"; '
            'status=$?; if [ "$status" -le 1 ]; then exit 0; else exit "$status"; fi'
        )
        res = run_ssh_command(
            cfg,
            host_cfg,
            script,
            timeout=cfg.default_timeout,
            max_output_bytes=TOOL_OUTPUT_BYTES,
            abort_signal=caller.abort_signal,
        )
        if res.exit_code == _ABSENT_EXIT:
            return None
        if res.exit_code != 0:
            raise _ssh_error(res.stderr, exit_code=res.exit_code, action=f"{alias}/{raw_path}")

        matches: list[ResourceSearchMatch] = []
        single_file = not remote_path.endswith("/")
        for raw_line in res.stdout.decode("utf-8", errors="replace").splitlines():
            if not raw_line:
                continue
            parts = raw_line.split(":", 2)
            if len(parts) == 3 and parts[1].isdigit():
                match_uri = _format_uri(alias, parts[0])
                matches.append(ResourceSearchMatch(uri=match_uri, line=int(parts[1]), text=parts[2][:400]))
            elif single_file and len(parts) >= 2 and parts[0].isdigit():
                matches.append(ResourceSearchMatch(uri=_format_uri(alias, remote_path), line=int(parts[0]), text=raw_line.split(":", 1)[1][:400]))
        return search_page(request, matches)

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
