"""One bounded GET transport for forge resources, independent of their rendering."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Generator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException, parse_headers
from io import BytesIO
from urllib.parse import quote

import httpx

from voidcode.capabilities.http_body import (
    BodyCancelledError,
    BodyTimeoutError,
    BodyTooLargeError,
    CorruptedCompressedBodyError,
    TruncatedCompressedBodyError,
    UnsupportedEncodingError,
    read_bounded_http_bytes,
)
from voidcode.capabilities.network import PinnedPublicTransport
from voidcode.sdk.provider import subscribe_abort
from voidcode.sdk.resources import ResourceDependencyUnavailable, ResourceReadCaller, raise_if_cancelled

from .config import ForgeConfig, resolve_repo_slug, resolve_token

_MAX_RESPONSE = 4 * 1024 * 1024
_MAX_TRANSFER = 16 * 1024 * 1024


class NotFound(FileNotFoundError):
    """An API resource returned 404."""


def _check_status(status: int) -> None:
    if status == 404:
        raise NotFound("forge resource not found (404)")
    if status in (401, 403):
        raise PermissionError(f"forge access denied (HTTP {status}). Check credentials and repository permissions.")
    if not 200 <= status < 300:
        raise OSError(f"forge request failed with HTTP {status}")


@dataclass(frozen=True, slots=True)
class Response:
    data: bytes
    more: bool = False


def _gh(path: str, accept: str, token: str | None, caller: ResourceReadCaller, timeout: float, limit: int) -> Response:
    """Use the same REST endpoints and schemas for gh as for the HTTP backend."""
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    if token:
        env["GH_TOKEN"] = token
    cmd = ["gh", "api", "--hostname", "github.com", "--method", "GET", "--include", "-H", f"Accept: {accept}", path]
    with subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        unsubscribe = subscribe_abort(caller.abort_signal, proc.kill)
        try:
            raw = proc.stdout.read(limit + 1)
            if len(raw) > limit:
                proc.kill()
                raise BodyTooLargeError
            code = proc.wait()
        finally:
            unsubscribe()
            timer.cancel()
        raise_if_cancelled(caller)
        if time.monotonic() >= deadline:
            raise TimeoutError("forge request timed out")
    stream = BytesIO(raw)
    status = stream.readline().split()
    if len(status) < 2 or not status[0].startswith(b"HTTP/") or not status[1].isdigit():
        raise OSError("gh api returned no HTTP status. Check gh authentication and connectivity.")
    _check_status(int(status[1]))
    if code:
        raise OSError(f"gh api failed with exit code {code}")
    try:
        headers = parse_headers(stream)
    except HTTPException:
        raise OSError("invalid response headers from gh api") from None
    return Response(stream.read(), 'rel="next"' in headers.get("Link", ""))


class ForgeClient:
    def __init__(self, cfg: ForgeConfig, caller: ResourceReadCaller, client: httpx.Client) -> None:
        self.caller = caller
        self.deadline = time.monotonic() + cfg.timeout_seconds
        self.remaining = _MAX_TRANSFER
        self.repo = resolve_repo_slug(caller.workspace, cfg)
        self.github = cfg.provider == "github"
        self.base = cfg.api_base_url or ("https://api.github.com" if self.github else "https://gitlab.com/api/v4")
        self.prefix = f"/repos/{self.repo}" if self.github else f"/projects/{quote(self.repo, safe='')}"
        self.client = client
        credential = resolve_token(cfg)
        self.token = credential[1] if credential else None
        self.headers: dict[str, str] = {}
        if credential:
            name, token = credential
            if self.github:
                self.headers["Authorization"] = f"Bearer {token}"
            else:
                self.headers["JOB-TOKEN" if name == "CI_JOB_TOKEN" else "PRIVATE-TOKEN"] = token
        self.cli = cfg.backend == "cli"
        if self.cli and not shutil.which("gh"):
            raise ResourceDependencyUnavailable("forge requires gh for backend='cli'. Install gh or set backend='http'.")
        if cfg.backend == "auto" and self.github and cfg.api_base_url is None and credential is None:
            self.cli = shutil.which("gh") is not None

    def _timeout(self) -> float:
        raise_if_cancelled(self.caller)
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("forge request timed out")
        return remaining

    def _read(self, response: httpx.Response, limit: int) -> Response:
        _check_status(response.status_code)
        signal = self.caller.abort_signal
        data = read_bounded_http_bytes(
            response, max_bytes=limit, is_cancelled=lambda: signal is not None and signal.cancelled, deadline=self.deadline
        )
        more = "next" in response.links or bool(response.headers.get("X-Next-Page"))
        return Response(data, more)

    def _http(self, path: str, accept: str, limit: int, *, job_log: bool) -> Response:
        headers = {**self.headers, "Accept": accept, "Accept-Encoding": "gzip, deflate"}
        with self.client.stream("GET", self.base + path, headers=headers, timeout=self._timeout()) as response:
            if not (job_log and self.github and response.status_code == 302):
                return self._read(response, limit)
            # Only GitHub job logs redirect. Signed storage URLs must never inherit API credentials or cookies.
            location = httpx.URL(response.headers.get("Location", ""))
        if location.scheme != "https" or not location.host or location.userinfo:
            raise OSError("invalid forge job log download URL")
        with httpx.Client(transport=PinnedPublicTransport(), trust_env=False) as download:
            with download.stream("GET", location, timeout=self._timeout(), headers={"Accept-Encoding": "gzip, deflate"}) as response:
                return self._read(response, limit)

    def get(self, endpoint: str, *, accept: str = "application/json", job_log: bool = False) -> Response:
        path = self.prefix + endpoint
        limit = min(self.remaining, _MAX_RESPONSE)
        if limit <= 0:
            raise OSError("forge read exceeded the transfer limit")
        try:
            if self.cli:
                response = _gh(path, accept, self.token, self.caller, self._timeout(), limit)
            else:
                response = self._http(path, accept, limit, job_log=job_log)
        except BodyCancelledError:
            raise CancelledError("forge read cancelled") from None
        except BodyTooLargeError:
            raise OSError(f"forge response exceeds the {limit}-byte limit") from None
        except BodyTimeoutError, httpx.TimeoutException:
            raise TimeoutError("forge request timed out") from None
        except CorruptedCompressedBodyError, TruncatedCompressedBodyError, UnsupportedEncodingError:
            raise OSError("forge returned an invalid or unsupported encoded response") from None
        except httpx.HTTPError, httpx.InvalidURL, ValueError:
            raise OSError("forge request failed. Check the API URL and network connection.") from None
        self.remaining -= len(response.data)
        return response

    def redact(self, text: str) -> str:
        """Remove echoed credentials from decoded output without rewriting JSON keys."""
        return text.replace(self.token, "[redacted]") if self.token else text


@contextmanager
def connect(cfg: ForgeConfig, caller: ResourceReadCaller) -> Generator[ForgeClient]:
    raise_if_cancelled(caller)
    with httpx.Client(trust_env=False) as client:
        yield ForgeClient(cfg, caller, client)
