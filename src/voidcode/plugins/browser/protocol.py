"""Strict, shared wire contract for the tool and its private Chromium service."""

from __future__ import annotations

import ipaddress
from typing import Annotated, Literal

import httpx
from pydantic import Field, TypeAdapter, field_validator

from voidcode.capabilities.network import resolve_public_ips
from voidcode.sdk.arguments import Arguments

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_LOG_BYTES = 1024 * 1024
LOG_LIMIT_MARKER = b"limit\n"


class BrowserConfig(Arguments):
    allow_loopback: bool = False
    timeout_seconds: int = Field(default=15, ge=1, le=120)


def validate_url(value: str, *, allow_loopback: bool) -> str:
    if any(ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("browser requires a valid HTTP(S) URL")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL, ValueError:
        raise ValueError("browser requires a valid HTTP(S) URL") from None
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
        raise ValueError("browser requires an HTTP(S) URL without credentials")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("browser requires a valid TCP port")
    # Resolve DNS names only at dial time inside the supervised service.
    try:
        ipaddress.ip_address(url.host)
    except ValueError:
        if url.host.rstrip(".") == "localhost" and not allow_loopback:
            raise ValueError("browser loopback access requires allow_loopback=true") from None
    else:
        resolve_public_ips(url.host, allow_loopback=allow_loopback)
    return str(url)


class Navigate(Arguments):
    action: Literal["navigate"]
    url: str = Field(min_length=1, max_length=8192, description="HTTP(S) page URL, without credentials.")


class _Target(Arguments):
    selector: str = Field(min_length=1, max_length=1024, description="Playwright locator, for example #submit or text=Save.")

    @field_validator("selector")
    @classmethod
    def _nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("selector may not be blank")
        return value


class Locate(_Target):
    action: Literal["click", "wait"]


class Fill(_Target):
    action: Literal["fill"]
    text: str = Field(max_length=8192, description="Text to enter. Never submit credentials or sensitive values.")


class Press(_Target):
    action: Literal["press"]
    key: str = Field(min_length=1, max_length=64, description="Key or chord on the target element, for example Enter.")


class PageAction(Arguments):
    action: Literal["snapshot", "screenshot", "close"]


Action = Annotated[Navigate | Locate | Fill | Press | PageAction, Field(discriminator="action")]
ACTIONS = TypeAdapter(Action)


class PageInfo(Arguments):
    kind: Literal["page"] = "page"
    url: str
    text: str
    truncated: bool = False


class Screenshot(Arguments):
    kind: Literal["screenshot"] = "screenshot"
    url: str
    png: str


class Failure(Arguments):
    fatal: bool = False
    kind: Literal["error"] = "error"
    error: str = Field(min_length=1, max_length=2048)


Reply = Annotated[PageInfo | Screenshot | Failure, Field(discriminator="kind")]
REPLIES = TypeAdapter(Reply)
