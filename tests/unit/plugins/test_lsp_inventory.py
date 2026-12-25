"""Language-server browsing must never start a server."""

from pathlib import Path

from tests.fixtures.fake_services import FakeServices
from voidcode.plugins.lsp.contracts import ResolvedLspServerConfig
from voidcode.plugins.lsp.inventory import create_lsp_inventory_command
from voidcode.plugins.lsp.lsp_manager import DisabledLspManager
from voidcode.plugins.lsp.manager_state import LspConfigState, LspManagerState, LspServerState
from voidcode.sdk.commands import CommandInvocation, CommandPresentation, CommandResult
from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.views import ChoicesViewData, FieldsViewData, NoticeViewData, choices_dispatch


class _InventoryManager(DisabledLspManager):
    """Report one scripted failed ``python`` server whose enabled flag can flip."""

    def __init__(self) -> None:
        super().__init__()
        self.configured_enabled = True

    def _scripted_configuration(self) -> LspConfigState:
        return LspConfigState(
            configured_enabled=self.configured_enabled,
            servers={"python": ResolvedLspServerConfig(id="python", command=("unused",), extensions=(".py",), languages=("python",))},
        )

    def configuration_for(self, workspace: Path) -> LspConfigState:
        _ = workspace
        return self._scripted_configuration()

    def current_state(self) -> LspManagerState:
        return LspManagerState(
            mode="managed",
            configuration=self._scripted_configuration(),
            servers={"python": LspServerState(name="python", status="failed", last_error="startup failed")},
        )


def _presentation(result: CommandResult) -> CommandPresentation:
    assert result.presentation is not None, result
    return result.presentation


def test_lsp_selector_retains_failure_and_configuration(tmp_path: Path) -> None:
    manager = _InventoryManager()
    command = create_lsp_inventory_command(manager)
    services = FakeServices()
    context = ToolContext(workspace=tmp_path, session_id="session", run_id="run", invocation_id="inv", revision_id="rev", actor="client")
    listed = command.invoke(CommandInvocation(context=context, name="lsp"), services)
    action, arguments = choices_dispatch(ChoicesViewData.from_payload(_presentation(listed).data), "python")
    result = command.invoke(CommandInvocation(context=context, name=action, arguments=arguments), services)
    rows = {row.label: row.value for row in FieldsViewData.from_payload(_presentation(result).data).rows}
    assert rows["Status"] == "failed"
    assert rows["Last error"] == "startup failed"
    assert rows["Languages"] == "python"
    assert rows["Extensions"] == ".py"
    assert command.invoke(CommandInvocation(context=context, name="lsp", arguments={"server": "missing"}), services).status == "error"
    manager.configured_enabled = False
    disabled = command.invoke(CommandInvocation(context=context, name="lsp"), services)
    disabled_view = _presentation(disabled)
    assert disabled_view.view_type == "notice"
    assert "disabled" in NoticeViewData.from_payload(disabled_view.data).message
