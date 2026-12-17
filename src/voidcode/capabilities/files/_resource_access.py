"""Translate resource outcomes into the files tools' diagnostics."""

from collections.abc import Callable
from concurrent.futures import CancelledError
from typing import Never

from voidcode.sdk.invocation import ToolContext
from voidcode.sdk.resources import (
    ResourceContractError,
    ResourceDependencyUnavailable,
    ResourceEnumPage,
    ResourcePage,
    ResourceSearchPage,
    ResourceUnavailable,
    ResourceUnsupported,
)
from voidcode.sdk.services import QueryContractError, QueryUnavailable
from voidcode.sdk.tools import CONFIRMED_CANCELLED_STOP, ToolDiagnosticKind, ToolFailure

from ..tool_errors import ToolDiagnosticError, ToolDiagnosticReason, raise_tool_diagnostic


def resource_page[Page: (ResourcePage, ResourceEnumPage, ResourceSearchPage)](
    tool: str, uri: str, context: ToolContext, fetch: Callable[[], Page | None]
) -> Page | ToolFailure:
    def fail(reason: ToolDiagnosticReason, message: str, guidance: str, kind: ToolDiagnosticKind = "tool_input_mismatch") -> Never:
        raise_tool_diagnostic(message=message, error_kind=kind, reason=reason, retry_guidance=guidance, details={"uri": uri})

    signal = context.abort_signal
    try:
        if signal is not None and signal.cancelled:
            raise CancelledError
        page = fetch()
        if signal is not None and signal.cancelled:
            raise CancelledError
    except CancelledError:
        return ToolFailure(tool, error=f"{tool} cancelled", execution=CONFIRMED_CANCELLED_STOP)
    except ResourceDependencyUnavailable as exc:
        fail("resource_dependency_unavailable", str(exc), "Check the reader's dependencies before retrying.", "tool_environment_error")
    except ResourceUnavailable:
        fail("unsupported_resource_uri", f"unsupported resource URI: {uri}", "Check info://resources for admitted schemes.")
    except ResourceUnsupported as exc:
        fail("resource_operation_unsupported", f"{tool} cannot use {uri}: {exc}", "Check info://resources for supported operations and paging.")
    except ResourceContractError as exc:
        fail(
            "resource_contract_violation",
            f"{tool} received an invalid page for {uri}: {exc}",
            "Fix the reader before retrying.",
            "tool_execution_error",
        )
    except PermissionError as exc:
        fail("resource_access_denied", f"{tool} was denied {uri}: {exc}", "Choose a resource this session may access.")
    except OSError as exc:
        fail("resource_io_error", f"{tool} failed to access {uri}: {exc}", "Check the resource backend.", "tool_environment_error")
    except QueryContractError, QueryUnavailable, ToolDiagnosticError:
        raise
    except ValueError as exc:
        fail("invalid_arguments", f"{tool} rejected resource URI {uri}: {exc}", "Check the URI and paging arguments.")
    if page is None:
        fail("target_not_found", f"{tool} cannot resolve {uri}: no such resource", "Check the resource id or name.")
    return page
