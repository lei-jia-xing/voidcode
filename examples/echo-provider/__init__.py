"""A runnable deterministic third-party provider; no credentials or network."""

from collections.abc import Iterator
from typing import ClassVar

from voidcode.sdk import (
    Plugin,
    ProviderConfigurationMode,
    ProviderDelta,
    ProviderDone,
    ProviderExecutionError,
    ProviderStreamEvent,
    ProviderTurnRequest,
    ProviderTurnResult,
)


class EchoProvider:
    name = "echo"
    configuration_mode: ClassVar[ProviderConfigurationMode] = "independent"

    @staticmethod
    def _reply(request: ProviderTurnRequest) -> str:
        if request.abort_signal is not None and request.abort_signal.cancelled:
            raise ProviderExecutionError(
                kind="cancelled",
                provider_name=request.provider_name or "echo",
                model_name=request.model_name or "demo",
                message="Echo request cancelled",
                retryable=False,
            )
        content = next((message.content for message in reversed(request.messages) if message.role == "user"), None)
        return f"Echo: {content or ''}"

    def propose_turn(self, request: ProviderTurnRequest) -> ProviderTurnResult:
        return ProviderTurnResult(output=self._reply(request))

    def stream_turn(self, request: ProviderTurnRequest) -> Iterator[ProviderStreamEvent]:
        yield ProviderDelta(self._reply(request))
        yield ProviderDone()


def create_plugin(config=None) -> Plugin:
    del config
    return Plugin(providers=(EchoProvider(),))
