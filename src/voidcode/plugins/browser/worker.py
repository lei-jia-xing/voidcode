"""One headless Chromium context for the lifetime of a supervised service."""

from __future__ import annotations

import asyncio
import base64
import os
import sys
from typing import Literal

from voidcode.capabilities.network import safe_log_url
from voidcode.sdk.tools import clip_utf8_bytes

from .network import browser_proxy
from .protocol import (
    ACTIONS,
    LOG_LIMIT_MARKER,
    MAX_FRAME_BYTES,
    MAX_LOG_BYTES,
    Action,
    BrowserConfig,
    Failure,
    Fill,
    Locate,
    Navigate,
    PageInfo,
    Press,
    Reply,
    Screenshot,
    validate_url,
)

_INSTALL = "Install the browser extra and run 'python -m playwright install chromium --only-shell'."


def _reply(result: Reply) -> None:
    frame = result.model_dump_json().encode()
    if len(frame) > MAX_FRAME_BYTES:
        frame = Failure(error="Browser reply exceeds the frame limit.").model_dump_json().encode()
    sys.stdout.buffer.write(frame + b"\n")
    sys.stdout.buffer.flush()


try:
    from playwright.async_api import Error, Page, async_playwright
    from playwright.async_api import TimeoutError as PlaywrightTimeout
except ImportError:
    if __name__ == "__main__":
        _reply(Failure(error=_INSTALL, fatal=True))
        raise SystemExit from None
    raise


class _Logs:
    size = 0

    def write(self, stream: Literal["console", "netlog"], text: str) -> None:
        if self.size >= MAX_LOG_BYTES:
            return
        line, clipped = clip_utf8_bytes("".join(c if c.isprintable() else " " for c in text[:2049]), 2048)
        record = f"{stream}\t{line}{'…' if clipped else ''}\n".encode()
        if self.size + len(record) + len(LOG_LIMIT_MARKER) > MAX_LOG_BYTES:
            self.size = MAX_LOG_BYTES
            record = LOG_LIMIT_MARKER
        else:
            self.size += len(record)
        sys.stderr.buffer.write(record)
        sys.stderr.buffer.flush()


async def _act(page: Page, action: Action, config: BrowserConfig) -> Reply:
    text = f"Completed {action.action}."
    truncated = False
    if isinstance(action, Navigate):
        url = validate_url(action.url, allow_loopback=config.allow_loopback)
        response = await page.goto(url, wait_until="domcontentloaded")
        if response is not None:
            text = f"HTTP {response.status}"
    elif isinstance(action, Locate):
        target = page.locator(action.selector)
        if action.action == "click":
            await target.click()
        else:
            await target.wait_for(state="visible")
    elif isinstance(action, Fill):
        await page.locator(action.selector).fill(action.text)
    elif isinstance(action, Press):
        await page.locator(action.selector).press(action.key)
    elif action.action == "snapshot":
        text, truncated = clip_utf8_bytes(await page.locator("body").aria_snapshot(), 32 * 1024)
    elif action.action == "screenshot":
        data = await page.screenshot(type="png")
        return Screenshot(url=safe_log_url(page.url), png=base64.b64encode(data).decode("ascii"))
    return PageInfo(url=safe_log_url(page.url), text=text, truncated=truncated)


async def _serve(config: BrowserConfig) -> None:
    logs = _Logs()
    proxy = browser_proxy(allow_loopback=config.allow_loopback, blocked=lambda host: logs.write("netlog", f"BLOCKED {host}"))
    async with proxy as endpoint, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            chromium_sandbox=True,
            timeout=config.timeout_seconds * 1000,
            proxy={"server": endpoint, "bypass": "<-loopback>"},
            args=["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
        )
        try:
            context = await browser.new_context(accept_downloads=False, service_workers="block")
            page = await context.new_page()
            page.set_default_timeout(config.timeout_seconds * 1000)
            page.on("popup", lambda popup: popup.close())
            page.on("console", lambda message: logs.write("console", f"{message.type} {message.text}"))
            page.on("pageerror", lambda error: logs.write("console", f"error {error.message}"))
            page.on("response", lambda res: logs.write("netlog", f"{res.status} {res.request.method} {safe_log_url(res.url)}"))
            page.on("requestfailed", lambda req: logs.write("netlog", f"FAILED {req.method} {safe_log_url(req.url)}"))
            while True:
                frame = await asyncio.to_thread(sys.stdin.buffer.readline, 65536)
                if not frame:
                    return
                if not frame.endswith(b"\n"):
                    raise ValueError("incomplete action")
                action = ACTIONS.validate_json(frame)
                if action.action == "close":
                    break
                try:
                    async with asyncio.timeout(config.timeout_seconds):
                        result = await _act(page, action, config)
                except PlaywrightTimeout, TimeoutError:
                    result = Failure(error=f"Browser {action.action} timed out after {config.timeout_seconds}s. Check snapshot and netlog://.")
                except Error, ValueError:
                    result = Failure(error=f"Browser {action.action} failed. Check the URL or selector, console:// and netlog://.")
                _reply(result)
                if page.is_closed():
                    return
        finally:
            await browser.close()
    _reply(PageInfo(url="", text="Browser closed."))


if __name__ == "__main__":
    # The Playwright driver and its descendants have no need for host credentials.
    for key in tuple(os.environ):
        if key not in {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "XDG_CACHE_HOME", "PLAYWRIGHT_BROWSERS_PATH"}:
            del os.environ[key]
    try:
        asyncio.run(_serve(BrowserConfig.model_validate_json(sys.argv[1])))
    except Error, OSError, ValueError:
        _reply(Failure(fatal=True, error=f"Could not start or maintain sandboxed Chromium. {_INSTALL} Check host sandbox support."))
