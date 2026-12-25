"""Concise progress from a recorded retry event, without raw provider error text."""

from collections.abc import Mapping


def provider_retry_text(payload: Mapping[str, object]) -> str | None:
    failed, maximum = payload.get("attempt"), payload.get("max_attempts")
    if type(failed) is not int or type(maximum) is not int or not 1 <= failed < maximum:
        return None
    delay = payload.get("delay_ms")
    wait = ""
    if type(delay) is int and delay > 0:
        wait = f" in {delay / 1000:g}s"
    provider, model = payload.get("provider"), payload.get("model")
    target = f"{provider}/{model}" if isinstance(provider, str) and isinstance(model, str) else "provider request"
    kind = payload.get("error_kind")
    reason = f", {kind.replace('_', ' ')}" if isinstance(kind, str) and kind != "provider_error" else ""
    text = f"Retrying {target}{wait} (attempt {failed + 1}/{maximum}{reason})"
    return text if text.isprintable() else repr(text)[1:-1]
