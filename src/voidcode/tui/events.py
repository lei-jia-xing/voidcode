"""Typed frames exchanged between TUI workers and the UI thread."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from voidcode.capabilities.files.path_queries import PathCompletionResult
from voidcode.sdk._client_common import (
    HealthStatus,
    SessionRow,
    SessionSearchHit,
)
from voidcode.sdk._client_frames import (
    EventFrame,
    HeadFrame,
)
from voidcode.sdk._client_rewind_models import (
    RewindPlanReceipt,
    RewindPoint,
    RewindReceipt,
)
from voidcode.sdk._client_run_models import (
    ApprovalPolicyListReceipt,
    FollowupWithdrawReceipt,
    QueuedFollowup,
)
from voidcode.sdk.commands import (
    CommandCatalog,
    CommandPresentation,
    CommandResult,
    ConfirmationRequest,
)
from voidcode.sdk.provider import ImageAttachment
from voidcode.sdk.resources import ResourceCompletionResult, ResourcePreview
from voidcode.sdk.services import ArtifactPage, ArtifactReference
from voidcode.sdk.trace import SessionTraceReport
from voidcode.sdk.views import PluginViewDescriptor

from .artifact_viewer import ArtifactSource, InteractiveArtifactViewer
from .attachments import PendingImage
from .formatting import NoticeTone
from .gates import ApprovalGate
from .output_reuse import CopyableSnippet, InteractiveCopyPicker
from .picker import InteractivePalette
from .term import TerminalKittyReply
from .views import (
    InteractiveAsk,
    InteractiveChoices,
    InteractiveConfirmation,
    InteractiveForm,
    InteractiveMarkdown,
    InteractiveModelPicker,
    InteractiveThemePicker,
    InteractiveUiOverlay,
)


class AbortToken:
    """Single-flight invalidation for one async producer round."""

    __slots__ = ("aborted",)

    def __init__(self) -> None:
        self.aborted = False

    def abort(self) -> None:
        """Supersede this round; frames carrying the token must be dropped."""
        self.aborted = True


type InteractiveOverlay = (
    InteractiveChoices
    | InteractiveConfirmation
    | InteractiveForm
    | InteractiveAsk
    | InteractiveMarkdown
    | InteractiveUiOverlay
    | InteractiveThemePicker
    | InteractiveCopyPicker
    | InteractiveArtifactViewer
    | InteractivePalette
)


@dataclass(frozen=True, slots=True)
class LiveInput:
    """The one read-only overlay source currently armed for live refresh."""

    name: str
    arguments: Mapping[str, object]
    revision: str
    source: InteractiveOverlay | None
    refresh_after_ms: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "arguments", MappingProxyType(dict(self.arguments)))


@dataclass(frozen=True, slots=True, kw_only=True)
class TuiEvent:
    """Base event with the optional staleness guards applied at the drain boundary."""

    session_id: str | None = None
    generation: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class WakeEvent(TuiEvent):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class InputEvent(TuiEvent):
    chunk: bytes
    arrived_at: float


@dataclass(frozen=True, slots=True, kw_only=True)
class InputEofEvent(TuiEvent):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class KittyReplyEvent(TuiEvent):
    reply: TerminalKittyReply


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamHeadEvent(TuiEvent):
    frame: HeadFrame


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamEventEvent(TuiEvent):
    frame: EventFrame


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerRestartEvent(TuiEvent):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamErrorEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class HealthEvent(TuiEvent):
    health: HealthStatus
    token: AbortToken


@dataclass(frozen=True, slots=True)
class ReconcileFailure:
    """One optional read that failed during connection reconciliation."""

    stage: Literal["health", "catalog", "session_status"]
    detail: str

    def __str__(self) -> str:
        return f"{self.stage} ({self.detail})"


@dataclass(frozen=True, slots=True, kw_only=True)
class ReconciledEvent(TuiEvent):
    catalog: CommandCatalog | None
    session_status: str
    failures: tuple[ReconcileFailure, ...]
    token: AbortToken


@dataclass(frozen=True, slots=True, kw_only=True)
class NoticeEvent(TuiEvent):
    text: str
    tone: NoticeTone = "info"


@dataclass(frozen=True, slots=True, kw_only=True)
class CommandDoneEvent(TuiEvent):
    name: str
    status: str
    result: CommandResult | None


@dataclass(frozen=True, slots=True, kw_only=True)
class CommandInputReadyEvent(TuiEvent):
    token: AbortToken
    revision_id: str
    view: PluginViewDescriptor | None
    error: str | None
    refresh_after_ms: int | None
    action: str
    arguments: Mapping[str, object]


@dataclass(frozen=True, slots=True, kw_only=True)
class LiveInputReadyEvent(TuiEvent):
    token: AbortToken
    revision_id: str
    action: str
    arguments: Mapping[str, object]
    view: PluginViewDescriptor | None
    error: str | None
    refresh_after_ms: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class CommandPresentationEvent(TuiEvent):
    token: AbortToken
    view: PluginViewDescriptor
    revision_id: str
    refresh_after_ms: int | None = None
    action: str = ""
    arguments: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class ViewsInspectLoadedEvent(TuiEvent):
    views: tuple[PluginViewDescriptor, ...]
    target: str = ""
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class GateAcceptedEvent(TuiEvent):
    request_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class DecisionDoneEvent(TuiEvent):
    request_id: str
    submitted_status_line: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class InvokeAcceptedEvent(TuiEvent):
    request_id: str
    action: str
    revision_id: str
    overlay: InteractiveOverlay | None


@dataclass(frozen=True, slots=True)
class CompletionFailure:
    kind: Literal["unavailable", "contract", "error"]
    message: str


@dataclass(frozen=True, slots=True)
class SessionCompletionRequest:
    query: str
    include_archived: bool = False
    only_archived: bool = False


@dataclass(frozen=True, slots=True)
class SessionCompletionEntry:
    session_id: str
    detail: str


@dataclass(frozen=True, slots=True)
class SessionCompletionResult:
    query: str
    entries: tuple[SessionCompletionEntry, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class CompletionEvent(TuiEvent):
    """The token identifies the controller's original draft and replacement range."""

    token: AbortToken
    result: PathCompletionResult | ResourceCompletionResult | SessionCompletionResult | CompletionFailure


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourcePreviewEvent(TuiEvent):
    """One async detail-preview reply for a highlighted ``@`` resource candidate."""

    token: AbortToken
    uri: str
    preview: ResourcePreview | None
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RunStatusEvent(TuiEvent):
    status: str
    error: str | None = None
    run_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CancelDoneEvent(TuiEvent):
    pass


@dataclass(frozen=True, slots=True)
class CancelledFollowup:
    """A durable cancelled submission, with references rather than image bytes."""

    continuation_id: str
    prompt: str
    image_count: int
    images: tuple[ArtifactReference, ...]
    max_steps: int | None = None
    recalled: bool = False
    has_output_schema: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class CancelledFollowupRecallEvent(TuiEvent):
    followup: CancelledFollowup
    images: tuple[PendingImage, ...] = ()
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class FollowupQueuedEvent(TuiEvent):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class FollowupFailedEvent(TuiEvent):
    prompt: str
    error: str
    images: tuple[ImageAttachment, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class FollowupsLoadedEvent(TuiEvent):
    followups: tuple[QueuedFollowup, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class FollowupsLoadFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FollowupWithdrawnEvent(TuiEvent):
    receipt: FollowupWithdrawReceipt


@dataclass(frozen=True, slots=True, kw_only=True)
class FollowupWithdrawFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RunRejectedEvent(TuiEvent):
    prompt: str
    images: tuple[ImageAttachment, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ClipboardImageEvent(TuiEvent):
    image: PendingImage | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RunWaitingEvent(TuiEvent):
    gate: ApprovalGate


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfirmationEvent(TuiEvent):
    confirmation: ConfirmationRequest
    revision_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FormLoadEvent(TuiEvent):
    form: InteractiveForm
    data: Mapping[str, object] | None
    error: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionTargetCheckedEvent(TuiEvent):
    target: str
    request: int
    error: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionsLoadedEvent(TuiEvent):
    sessions: tuple[SessionRow, ...]
    include_archived: bool = False
    search_query: str | None = None
    search_hits: tuple[SessionSearchHit, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionsFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PermissionsLoadedEvent(TuiEvent):
    policy: ApprovalPolicyListReceipt


@dataclass(frozen=True, slots=True, kw_only=True)
class PermissionsFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class PermissionRevokedEvent(TuiEvent):
    rule_id: str
    revoked: bool
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionCreatedEvent(TuiEvent):
    new_session_id: str
    draft: str | None = None
    submit: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionCreateFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RewindPointsLoadedEvent(TuiEvent):
    points: tuple[RewindPoint, ...]
    turn_index: int | None = None
    carry_summary: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class RewindPointsFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RewindFilePreviewEvent(TuiEvent):
    before_sequence: int
    through_sequence: int
    preview_data: Mapping[str, object]
    presentation: CommandPresentation | None = None
    plan: RewindPlanReceipt | None = None
    carry_summary: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionRewoundEvent(TuiEvent):
    receipt: RewindReceipt
    file_restore: Mapping[str, object] | None = None
    file_restore_error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionRewindFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class LiveViewsLoadedEvent(TuiEvent):
    revision_id: str
    views: tuple[PluginViewDescriptor, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class LiveViewsFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TraceLoadedEvent(TuiEvent):
    report: SessionTraceReport


@dataclass(frozen=True, slots=True, kw_only=True)
class TraceFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CopySnippetsLoadedEvent(TuiEvent):
    snippets: tuple[CopyableSnippet, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class CopySnippetsFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True)
class ThinkingBlock:
    sequence: int
    reasoning: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ThinkingBlocksLoadedEvent(TuiEvent):
    blocks: tuple[ThinkingBlock, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ThinkingBlocksFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TranscriptExportedEvent(TuiEvent):
    path: str
    fmt: str
    entries_count: int
    byte_len: int


@dataclass(frozen=True, slots=True, kw_only=True)
class TranscriptExportFailedEvent(TuiEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelChoicesLoadedEvent(TuiEvent):
    picker: InteractiveModelPicker
    models: tuple[str, ...] = ()
    error: str | None = None
    warning: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelSwitchDoneEvent(TuiEvent):
    """Workspace configuration completion, not a session-scoped reply."""

    ok: bool
    revision: str = ""
    stage: str = ""
    error: str = ""
    field: Literal["", "model", "reasoning_effort"] = ""
    value: str = ""
    not_in_catalog: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ThemeSavedEvent(TuiEvent):
    """Local configuration completion, independent of the session being viewed."""

    theme: str
    ok: bool
    error: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class ResultOutputLoadedEvent(TuiEvent):
    title: str
    sources: tuple[ArtifactSource, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactEvent(TuiEvent):
    """Base for one artifact-viewer reply; each operation carries only its fields."""

    viewer: str
    request_id: int


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactPageEvent(ArtifactEvent):
    page: ArtifactPage


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactErrorEvent(ArtifactEvent):
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactOpenEvent(ArtifactEvent):
    message: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactImageProgressEvent(ArtifactEvent):
    sha256: str
    received: int


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactImageEvent(ArtifactEvent):
    sha256: str
    data: bytes


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactImageErrorEvent(ArtifactEvent):
    sha256: str
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactTransmittedEvent(ArtifactEvent):
    sha256: str


type TuiFrame = (
    WakeEvent
    | InputEvent
    | InputEofEvent
    | KittyReplyEvent
    | StreamHeadEvent
    | StreamEventEvent
    | ServerRestartEvent
    | StreamErrorEvent
    | HealthEvent
    | ReconciledEvent
    | NoticeEvent
    | CommandDoneEvent
    | CommandInputReadyEvent
    | LiveInputReadyEvent
    | CommandPresentationEvent
    | GateAcceptedEvent
    | DecisionDoneEvent
    | InvokeAcceptedEvent
    | CompletionEvent
    | ResourcePreviewEvent
    | RunStatusEvent
    | CancelDoneEvent
    | FollowupQueuedEvent
    | CancelledFollowupRecallEvent
    | FollowupFailedEvent
    | ClipboardImageEvent
    | FollowupsLoadedEvent
    | FollowupsLoadFailedEvent
    | FollowupWithdrawnEvent
    | FollowupWithdrawFailedEvent
    | RunRejectedEvent
    | RunWaitingEvent
    | ConfirmationEvent
    | FormLoadEvent
    | SessionTargetCheckedEvent
    | SessionsLoadedEvent
    | SessionsFailedEvent
    | PermissionsLoadedEvent
    | PermissionsFailedEvent
    | PermissionRevokedEvent
    | SessionCreatedEvent
    | SessionCreateFailedEvent
    | RewindPointsLoadedEvent
    | RewindFilePreviewEvent
    | RewindPointsFailedEvent
    | SessionRewoundEvent
    | SessionRewindFailedEvent
    | LiveViewsLoadedEvent
    | LiveViewsFailedEvent
    | ViewsInspectLoadedEvent
    | TraceLoadedEvent
    | TraceFailedEvent
    | CopySnippetsLoadedEvent
    | CopySnippetsFailedEvent
    | ThinkingBlocksLoadedEvent
    | ThinkingBlocksFailedEvent
    | TranscriptExportedEvent
    | TranscriptExportFailedEvent
    | ModelChoicesLoadedEvent
    | ModelSwitchDoneEvent
    | ThemeSavedEvent
    | ResultOutputLoadedEvent
    | ArtifactPageEvent
    | ArtifactErrorEvent
    | ArtifactOpenEvent
    | ArtifactImageProgressEvent
    | ArtifactImageEvent
    | ArtifactImageErrorEvent
    | ArtifactTransmittedEvent
)
