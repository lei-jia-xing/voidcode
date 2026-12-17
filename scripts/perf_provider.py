"""Local provider fixture for two governed read turns. Never contacts a model."""

from collections.abc import Mapping

from voidcode.sdk import Plugin, ProviderTurnRequest, ProviderTurnResult, ToolCall


class ReadProvider:
    name = "perf"

    def __init__(self) -> None:
        self.calls = 0

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        self.calls += 1
        step = (self.calls + 1) // 2
        if self.calls % 2:
            call = ToolCall("read", {"path": f"input-{step}.txt"}, f"read-{step}")
            return ProviderTurnResult(tool_calls=(call,))
        marker = f"verified-{step}"
        if not any(msg.role == "tool" and msg.tool_name == "read" and not msg.is_error and marker in (msg.content or "") for msg in request.messages):
            raise RuntimeError("Expected read result missing from provider context")
        return ProviderTurnResult(output=marker)


def create_plugin(config: Mapping[str, object]) -> Plugin:
    del config
    return Plugin(providers=(ReadProvider(),))
