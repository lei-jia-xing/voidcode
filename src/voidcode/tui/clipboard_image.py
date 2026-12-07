"""Clipboard image ingress for the TUI.

The client uses the desktop's existing ``wl-paste``/``xclip`` command when
present and never imports a Python clipboard package. Only declared image
targets are read; plain text is never reinterpreted as a local file path. A
file-manager ``text/uri-list`` entry is accepted only when it names exactly one
local file, and that file still goes through the same bounded image validator.
"""

from __future__ import annotations

import base64
import binascii
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal
from urllib.parse import unquote, urlparse

from .attachments import PendingImage, load_image_file, pending_image_from_bytes

_CLIPBOARD_TIMEOUT_SECONDS: Final[float] = 2.0
_IMAGE_TARGETS: Final[tuple[str, ...]] = ("image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif")
_URI_TARGET: Final[str] = "text/uri-list"

_APPLESCRIPT_READ_PNG: Final[str] = (
    "on run argv\n"
    "    set outPath to item 1 of argv\n"
    "    try\n"
    "        set pngData to (the clipboard as «class PNGf»)\n"
    "    on error\n"
    '        error "clipboard holds no PNG image"\n'
    "    end try\n"
    "    set fref to open for access POSIX file outPath with write permission\n"
    "    try\n"
    "        set eof of fref to 0\n"
    "        write pngData to fref\n"
    "        close access fref\n"
    "    on error errMsg\n"
    "        close access fref\n"
    "        error errMsg\n"
    "    end try\n"
    "end run"
)

_POWERSHELL_READ_IMAGE: Final[str] = (
    "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
    "if ([System.Windows.Forms.Clipboard]::ContainsImage()) { "
    "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
    "$ms = New-Object System.IO.MemoryStream; "
    "try { "
    "$img.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png); "
    "'PNG:' + [Convert]::ToBase64String($ms.ToArray()) "
    "} finally { $ms.Dispose(); $img.Dispose() } "
    "} elseif ([System.Windows.Forms.Clipboard]::ContainsFileDropList()) { "
    "$files = [System.Windows.Forms.Clipboard]::GetFileDropList(); "
    "if ($files.Count -eq 1) { 'FILE:' + $files[0] } else { 'MULTI:' + $files.Count } "
    "} else { 'NONE' }"
)


class ClipboardImageUnavailable(RuntimeError):
    """The clipboard cannot provide image bytes or one unambiguous image path."""


@dataclass(frozen=True, slots=True)
class _Backend:
    tool: str
    wayland: bool
    pngpaste: bool = False
    kind: Literal["auto", "osascript", "powershell"] = "auto"

    def targets_argv(self) -> tuple[str, ...]:
        if self.wayland:
            return (self.tool, "--list-types")
        return (self.tool, "-selection", "clipboard", "-t", "TARGETS", "-o")

    def read_argv(self, target: str) -> tuple[str, ...]:
        if self.pngpaste:
            return (self.tool, "-")
        if self.wayland:
            return (self.tool, "--no-newline", "--type", target)
        return (self.tool, "-selection", "clipboard", "-t", target, "-o")


def _command(argv: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(argv, capture_output=True, timeout=_CLIPBOARD_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ClipboardImageUnavailable(f"{argv[0]} timed out reading the clipboard") from exc
    except FileNotFoundError as exc:
        raise ClipboardImageUnavailable(f"{argv[0]} is not installed") from exc
    except OSError as exc:
        raise ClipboardImageUnavailable(f"cannot run {argv[0]}: {exc}") from exc


def _backends() -> tuple[_Backend, ...]:
    backends: list[_Backend] = []
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        backends.append(_Backend("wl-paste", wayland=True))
    if os.environ.get("DISPLAY") and shutil.which("xclip"):
        backends.append(_Backend("xclip", wayland=False))
    if sys.platform == "darwin":
        if shutil.which("pngpaste"):
            backends.append(_Backend("pngpaste", wayland=False, pngpaste=True))
        if shutil.which("osascript"):
            backends.append(_Backend("osascript", wayland=False, kind="osascript"))
    if sys.platform == "win32":
        ps = shutil.which("pwsh") or shutil.which("powershell")
        if ps:
            backends.append(_Backend(ps, wayland=False, kind="powershell"))
    return tuple(backends)


def _targets(backend: _Backend) -> tuple[str, ...]:
    result = _command(backend.targets_argv())
    if result.returncode != 0:
        return ()
    return tuple(line.strip().lower() for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line.strip())


def _read_target(backend: _Backend, target: str) -> bytes:
    result = _command(backend.read_argv(target))
    if result.returncode != 0 or not result.stdout:
        raise ClipboardImageUnavailable(f"{backend.tool} exposed no {target} data")
    return result.stdout


def _single_image_path(uri_list: str) -> str:
    entries = [line.strip() for line in uri_list.splitlines() if line.strip() and not line.startswith("#")]
    if len(entries) != 1:
        raise ClipboardImageUnavailable(f"clipboard holds {len(entries)} file entries; attach local images with Alt+I")
    parsed = urlparse(entries[0])
    if parsed.scheme != "file":
        raise ClipboardImageUnavailable("clipboard URI is not a local file")
    if parsed.netloc not in ("", "localhost"):
        raise ClipboardImageUnavailable("clipboard URI names a remote file")
    path = unquote(parsed.path)
    if not path:
        raise ClipboardImageUnavailable("clipboard URI has no local path")
    return str(Path(path))


def _read_osascript_image(backend: _Backend) -> PendingImage:
    """Read PNG image data on macOS via ``osascript`` without coercing plain text."""
    with tempfile.TemporaryDirectory(prefix="voidcode-clip-") as tmp_dir:
        out_path = Path(tmp_dir) / "clipboard.png"
        result = _command((backend.tool, "-e", _APPLESCRIPT_READ_PNG, str(out_path)))
        if result.returncode != 0:
            raise ClipboardImageUnavailable("osascript exposes no PNG image target")
        raw = out_path.read_bytes() if out_path.is_file() else b""
    if not raw:
        raise ClipboardImageUnavailable("osascript exposed no PNG image data")
    return pending_image_from_bytes(raw, "image/png", "clipboard image")


def _read_powershell_image(backend: _Backend) -> PendingImage:
    """Read image or single file-drop image on Windows via PowerShell ``Clipboard`` APIs."""
    result = _command((backend.tool, "-NoProfile", "-NonInteractive", "-Sta", "-Command", _POWERSHELL_READ_IMAGE))
    if result.returncode != 0:
        raise ClipboardImageUnavailable(f"{backend.tool} failed reading the clipboard")
    text = result.stdout.decode("utf-8", errors="replace").strip()
    if text.startswith("PNG:"):
        try:
            raw = base64.b64decode(text[4:], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ClipboardImageUnavailable(f"{backend.tool} returned malformed PNG clipboard data") from exc
        if not raw:
            raise ClipboardImageUnavailable(f"{backend.tool} returned empty PNG clipboard data")
        return pending_image_from_bytes(raw, "image/png", "clipboard image")
    if text.startswith("FILE:"):
        path = text[5:].strip()
        if not path:
            raise ClipboardImageUnavailable(f"{backend.tool} clipboard file entry is empty")
        return load_image_file(path)
    if text.startswith("MULTI:"):
        count = text[6:].strip() or "multiple"
        raise ClipboardImageUnavailable(f"clipboard holds {count} file entries; attach local images with Alt+I")
    raise ClipboardImageUnavailable(f"{backend.tool} exposes no image target")


def read_clipboard_image() -> PendingImage:
    """Read one image from the desktop clipboard or fail with a typed reason."""
    backends = _backends()
    if not backends:
        raise ClipboardImageUnavailable(
            "no supported clipboard reader found (wl-paste, xclip, pngpaste, osascript, or pwsh/powershell); text is never read as an image path"
        )
    failures: list[str] = []
    for backend in backends:
        if backend.pngpaste:
            try:
                return pending_image_from_bytes(_read_target(backend, "image/png"), "image/png", "clipboard image")
            except ClipboardImageUnavailable as exc:
                failures.append(str(exc))
                continue
        if backend.kind == "osascript":
            try:
                return _read_osascript_image(backend)
            except ClipboardImageUnavailable as exc:
                failures.append(str(exc))
                continue
        if backend.kind == "powershell":
            try:
                return _read_powershell_image(backend)
            except ClipboardImageUnavailable as exc:
                failures.append(str(exc))
                continue
        try:
            targets = _targets(backend)
        except ClipboardImageUnavailable as exc:
            failures.append(str(exc))
            continue
        image_target = next((target for target in _IMAGE_TARGETS if target in targets), None)
        if image_target is not None:
            return pending_image_from_bytes(_read_target(backend, image_target), image_target, "clipboard image")
        if _URI_TARGET in targets:
            try:
                path = _single_image_path(_read_target(backend, _URI_TARGET).decode("utf-8", errors="replace"))
                return load_image_file(path)
            except ClipboardImageUnavailable as exc:
                failures.append(str(exc))
                continue
        failures.append(f"{backend.tool} exposes no image target")
    raise ClipboardImageUnavailable("; ".join(failures) or "clipboard holds no image data")


__all__ = ["ClipboardImageUnavailable", "read_clipboard_image"]
