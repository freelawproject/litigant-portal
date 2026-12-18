from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from threading import Event
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict
from uuid import UUID

from django.db.models import TextChoices
from pydantic import JsonValue

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection

    from litigant_portal.workers.models import ChatTurn


class ChatIntent(TextChoices):
    MESSAGE = "message"
    OPEN = "open"


class ChatTurnStatus(TextChoices):
    QUEUED = "queued"
    RUNNING = "running"
    STOPPING = "stopping"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


@dataclass(slots=True, eq=False)
class ChatFlow:
    """
    One turn in a worker process. The event loop owns the socket and the
    visible draft. The worker thread checks the Stop signal between reads.
    """

    turn_id: UUID
    draft: list[str] = field(default_factory=list, init=False, repr=False)
    attached: Event = field(default_factory=Event, init=False)
    stop_requested: Event = field(default_factory=Event, init=False)
    socket: ServerConnection | None = field(
        default=None, init=False, repr=False
    )


class ThreadEventType(TypedDict):
    type: Literal["thread"]
    thread_id: str
    client_timezone_invalid: NotRequired[bool]


class StateEventType(TypedDict):
    type: Literal["state"]
    state: dict[str, JsonValue]


class ContentDeltaEventType(TypedDict):
    type: Literal["content_delta"]
    content: str
    review_warning: NotRequired[bool]


class _ToolEventType(TypedDict):
    id: str
    name: str
    render_mode: Literal["custom", "skip"]
    render_html: NotRequired[str]


class ToolCallEventType(_ToolEventType):
    type: Literal["tool_call"]
    args: dict[str, JsonValue]
    after_reply: bool


class ToolResponseEventType(_ToolEventType):
    type: Literal["tool_response"]
    render_data: dict[str, JsonValue] | None


class DescriptionEventType(TypedDict):
    type: Literal["description"]
    description: str


class ErrorEventType(TypedDict):
    type: Literal["error"]
    message: str
    fallback_url: str
    fallback_label: str


class SignalEventType(TypedDict):
    type: Literal[
        "heartbeat", "judging", "briefcase_changed", "stopped", "done"
    ]


type ChatEventType = (
    ThreadEventType
    | StateEventType
    | ContentDeltaEventType
    | ToolCallEventType
    | ToolResponseEventType
    | DescriptionEventType
    | ErrorEventType
    | SignalEventType
)

type FinishTurn = Callable[[ChatTurnStatus], ChatTurnStatus]
type RunTurn = Callable[
    [ChatTurn, Callable[[], bool], FinishTurn], Generator[ChatEventType]
]
