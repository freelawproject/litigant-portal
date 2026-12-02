from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, ClassVar, Literal, TypedDict
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from pydantic import Field as PydanticField

Field = PydanticField


@dataclass(frozen=True)
class TurnTimeContext:
    """
    UTC timing for one turn, with an optional presentation timezone.
    """

    current_time: datetime
    elapsed_since_previous_user_message: timedelta | None
    client_timezone: ZoneInfo | None = None
    turn_kind: Literal["message", "start", "resume"] = "message"
    elapsed_since_last_message: timedelta | None = None


class IdentityPromptSnapshot(TypedDict):
    text: str
    values: dict[str, str]


@dataclass(frozen=True)
class IdentityPrompt:
    """The per-identity part of a system prompt.

    ``text`` is the rendered section exactly as sent to the model.
    ``values`` maps each variable name to the personal value as it appears
    in ``text``. For facts subject to privacy rules, supply
    ``render_snapshot`` to apply those rules when the message is saved.
    """

    text: str
    values: dict[str, str] = field(default_factory=dict)
    render_snapshot: Callable[[], IdentityPromptSnapshot] | None = field(
        default=None, kw_only=True
    )

    def for_storage(self) -> IdentityPromptSnapshot:
        """Return an independent payload for a message's JSON field."""
        if self.render_snapshot is None:
            return {"text": self.text, "values": self.values.copy()}
        snapshot = self.render_snapshot()
        return {
            "text": snapshot["text"],
            "values": snapshot["values"].copy(),
        }


class AgentState(BaseModel):
    """Base for an agent's per-thread state model."""

    model_config = ConfigDict(extra="allow")


class ToolOutput(BaseModel):
    """Result of running a tool."""

    # Returned to the model as the tool message content.
    result: str
    # Arbitrary structured data streamed to the frontend for rendering.
    render_data: dict[str, Any] | None = None
    # When True, the agent regenerates its system prompt before the next
    # step (instead of only when a new user message is submitted).
    refresh_system_prompt: bool = False
    # LLM spend the tool incurred itself (e.g. a sub-model call); the
    # engine books it on the tool response message so thread usage
    # reflects the true total.
    cost: float = 0.0


class Tool(BaseModel):
    """Base class for agent tools."""

    model_config = ConfigDict(extra="allow")

    tool_call_template: ClassVar[str | bool | None] = None
    tool_result_template: ClassVar[str | bool | None] = None
    # A card the person acts on (a review step, a next action) belongs below
    # the reply that explains it, not above it where it streamed in (#1091).
    render_after_reply: ClassVar[bool] = False

    def __call__(self, *, thread_id) -> ToolOutput:
        """Run the tool against ``thread_id`` and return its output."""
        raise NotImplementedError

    @classmethod
    def get_schema(cls) -> dict:
        """Export the tool schema for LLM function calling."""
        return {
            "type": "function",
            "function": {
                "name": cls.__name__,
                "description": cls.__doc__ or "",
                "parameters": cls.model_json_schema(),
            },
        }


class Agent:
    """A configuration object for a tool-calling agent."""

    completion_args: ClassVar[dict[str, Any]] = {}
    state_schema: ClassVar[type[AgentState]] = AgentState
    tools: ClassVar[list[type[Tool]]] = []

    def prepare_thread(self, *, thread_id) -> None:
        """Reconcile thread state before a turn starts.

        The engine calls this once per turn, including openings, after the
        thread is resolved and before the message is stored or the first model call
        is made. Override it to bring state in line with the current
        world.
        """

    def generate_system_prompt(self, *, thread_id) -> str:
        """Build the shared system prompt for ``thread_id`` from its state.

        Keep anything about the person out of it: this text is hashed and
        stored in a PromptArtifact shared across threads and identities.
        """
        raise NotImplementedError

    def generate_identity_prompt(
        self, *, thread_id, time_context: TurnTimeContext | None = None
    ) -> IdentityPrompt | None:
        """
        Build the per-identity part of the system prompt, or None.

        The engine appends ``text`` to the shared prompt for the model and
        saves the storage snapshot on the assistant message, where it is
        deleted with the thread. This is where the person's stored facts
        and conversation timing belong. Time context stays fixed through
        tool-driven prompt refreshes within the same turn.
        """
        return None

    def history_for_model(
        self, history: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """
        Adapt outgoing history without modifying the stored conversation.
        """
        return history

    @property
    def tools_by_name(self) -> dict[str, type[Tool]]:
        """Map tool name -> tool class for dispatching tool calls."""
        return {tool.__name__: tool for tool in self.tools}

    @property
    def tool_schemas(self) -> list[dict] | None:
        """Tool schemas for the LLM, or None when the agent has no tools."""
        return [tool.get_schema() for tool in self.tools] or None
