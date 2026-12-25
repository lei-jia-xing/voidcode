"""Local provider fixture for governed read turns. Never contacts a model."""

from collections.abc import Mapping
from typing import ClassVar

from voidcode.sdk import Plugin, ProviderConfigurationMode, ProviderTokenUsage, ProviderTurnRequest, ProviderTurnResult, ToolCall


class ReadProvider:
    configuration_mode: ClassVar[ProviderConfigurationMode] = "independent"
    name = "perf"

    def __init__(self, *, report_usage: bool) -> None:
        self.calls = 0
        self.report_usage = report_usage

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        self.calls += 1
        step = (self.calls + 1) // 2
        usage = ProviderTokenUsage(input_tokens=1000 + step * 50, output_tokens=60) if self.report_usage else None
        if self.calls % 2:
            call = ToolCall("read", {"path": f"input-{step}.txt"}, f"read-{step}")
            return ProviderTurnResult(tool_calls=(call,), usage=usage)
        marker = f"verified-{step}"
        if not any(msg.role == "tool" and msg.tool_name == "read" and not msg.is_error and marker in (msg.content or "") for msg in request.messages):
            raise RuntimeError("Expected read result missing from provider context")
        return ProviderTurnResult(output=marker, usage=usage)


def create_plugin(config: Mapping[str, object]) -> Plugin:
    report_usage = config.get("report_usage", False)
    if not isinstance(report_usage, bool):
        raise ValueError("report_usage must be a boolean")
    return Plugin(providers=(ReadProvider(report_usage=report_usage),))
