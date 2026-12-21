"""
Run one conversation turn. The caller supplies the current history and
persists each completed step before asking the engine for the next one.
"""

import json
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal, cast
from uuid import UUID

import litellm
from litellm.exceptions import Timeout

from litigant_portal.agents.base import (
    Agent,
    IdentityPrompt,
    ToolOutput,
    TurnTimeContext,
)
from litigant_portal.agents.bedrock import ResolvedBedrockModel
from litigant_portal.agents.citations import citation_ids_unknown
from litigant_portal.agents.judge import AgentJudge, JudgeVerdict
from litigant_portal.app.services.bedrock import (
    bedrock_catalog_invalidate_on_error,
)
from litigant_portal.app.services.utils import release_idle_db_connection
from litigant_portal.lp_logger import EVENTS, lp_logger

MAX_STEPS = 30
MAX_CORRECTIONS = 2
HEARTBEAT_INTERVAL_SECONDS = 10
MODEL_TIMEOUT_SECONDS = 45

type History = list[dict[str, Any]]


@dataclass(slots=True, repr=False)
class TurnContext:
    thread_id: UUID
    time: TurnTimeContext
    history: History
    state: dict[str, Any]
    target: ResolvedBedrockModel
    api_key: str
    judge_model: str
    timeout: float | None
    resolve_judge: Callable[[], ResolvedBedrockModel]
    build_messages: Callable[[str, History], tuple[History, set[str]]]
    execute_tool: Callable[[str, dict[str, Any]], ToolOutput]


@dataclass(frozen=True, slots=True)
class Prompt:
    shared: str
    identity: IdentityPrompt | None
    tools: list[dict[str, Any]]

    @property
    def text(self) -> str:
        if self.identity is None:
            return self.shared
        return f"{self.shared}\n\n{self.identity.text}"


@dataclass(frozen=True, slots=True)
class Message:
    data: dict[str, Any]
    model: str
    cost: float = 0.0
    num_tokens: int | None = None
    prompt: Prompt | None = None
    meta: bool = False


@dataclass(frozen=True, slots=True)
class ToolRequest:
    id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Text:
    content: str


type Event = (
    Message
    | ToolRequest
    | Text
    | Literal["heartbeat", "judging", "state", "briefcase_changed"]
)


def discarded_usage(reply: Message) -> Message | None:
    """
    Keep reported usage without retaining the discarded draft or its prompt.
    """
    if not reply.num_tokens and not reply.cost:
        return None
    return Message(
        {"role": "meta", "kind": "discarded_generation"},
        reply.model,
        cost=reply.cost,
        num_tokens=reply.num_tokens or 0,
        meta=True,
    )


def _judge(
    context: TurnContext, messages: History, candidate: str
) -> tuple[JudgeVerdict | None, Message]:
    """
    Account for a review even if the returned verdict cannot be parsed.
    """
    model = context.judge_model
    verdict = None
    cost, num_tokens = 0.0, 0
    audit: dict[str, Any] = {"role": "meta", "kind": "judge"}
    error_category = "provider_error"
    try:
        target = context.resolve_judge()
        model = target.model
        release_idle_db_connection()
        response = cast(
            litellm.ModelResponse,
            litellm.completion(
                **target.invocation_options(small_task=True),
                api_key=context.api_key,
                max_tokens=4096,
                messages=AgentJudge.request(
                    {"messages": messages, "state": context.state}, candidate
                ),
                stream=False,
                timeout=MODEL_TIMEOUT_SECONDS,
                num_retries=0,
            ),
        )
        error_category = "invalid_output"
        if usage := getattr(response, "usage", None):
            num_tokens = usage.completion_tokens or 0
            try:
                cost = target.completion_cost(usage)
            except Exception as error:
                lp_logger(type=error, msg="Judge cost extraction failed")
        if response.choices:
            audit["content"] = response.choices[0].message.content or ""
        verdict = AgentJudge.review(response)
        audit["verdict"] = verdict.model_dump(mode="json")
    except Exception as error:
        bedrock_catalog_invalidate_on_error(error)
        audit["error"] = "judge_failed"
        audit["error_category"] = (
            "timeout"
            if isinstance(error, (Timeout, TimeoutError))
            else error_category
        )
        lp_logger(type=error, msg="Chat judge failed")
    return verdict, Message(audit, model, cost, num_tokens, meta=True)


def _generate(
    context: TurnContext,
    prompt: Prompt,
    messages: History,
    options: dict[str, Any],
    should_stop: Callable[[], bool],
) -> Generator[Text | Literal["heartbeat"], None, Message]:
    parts: list[str] = []
    calls: list[dict[str, Any]] = []
    cost = 0.0
    tokens = None
    if prompt.tools:
        options["tools"] = prompt.tools
    last_heartbeat = monotonic()
    if context.judge_model:
        yield "heartbeat"
        if should_stop():
            return Message(
                {"role": "assistant", "content": ""}, context.target.model
            )

    release_idle_db_connection()
    stream = None
    try:
        stream = cast(
            Iterator[Any],
            litellm.completion(
                **options,
                messages=messages,
                stream=True,
                stream_options={"include_usage": True},
            ),
        )
        for chunk in stream:
            # Stop can arrive while the final usage chunk is in flight.
            if usage := getattr(chunk, "usage", None):
                try:
                    tokens = getattr(usage, "completion_tokens", tokens)
                    cost = context.target.completion_cost(usage)
                except Exception as error:
                    lp_logger(type=error, msg="Chat usage extraction failed")
            if should_stop():
                break
            if context.judge_model:
                now = monotonic()
                if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                    last_heartbeat = now
                    yield "heartbeat"
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                parts.append(delta.content)
                if not context.judge_model:
                    yield Text(delta.content)
            for call in delta.tool_calls or []:
                while call.index >= len(calls):
                    calls.append(
                        {
                            "id": None,
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
                    )
                slot = calls[call.index]
                if call.id:
                    slot["id"] = call.id
                if call.function and call.function.name:
                    slot["function"]["name"] = call.function.name
                if call.function and call.function.arguments:
                    slot["function"]["arguments"] += call.function.arguments
            if should_stop():
                break
    except (Timeout, TimeoutError):
        # A blocked read may time out after the user pressed Stop.
        if not should_stop():
            raise
    finally:
        if close := getattr(stream, "close", None):
            close()
    data: dict[str, Any] = {"role": "assistant", "content": "".join(parts)}
    if calls and not should_stop():
        data["tool_calls"] = calls
    return Message(data, context.target.model, cost, tokens, prompt)


def run(
    *, agent: Agent, context: TurnContext, should_stop: Callable[[], bool]
) -> Iterator[Event]:
    """
    Yield visible text as it arrives, or withhold it until review.
    A Stop only keeps text already released from the current model step.
    """
    opening = context.time.turn_kind != "message"
    prompt = _prompt(agent, context)
    history = context.history
    if opening:
        history.append(
            {
                "role": "user",
                "content": (
                    "Application event (not a message from the person): the "
                    "conversation was opened. Give the opening reply described "
                    "in the current context. Tools are unavailable for this turn."
                ),
            }
        )
    corrections = 0
    for step in range(MAX_STEPS):
        if should_stop():
            return
        messages, supplied_ids = context.build_messages(
            prompt.text, agent.history_for_model(history)
        )
        options = {
            **agent.completion_args,
            **context.target.invocation_options(),
            "api_key": context.api_key,
        }
        if context.timeout is not None:
            options.update(timeout=context.timeout, num_retries=0)
        if should_stop():
            return
        reply = yield from _generate(
            context, prompt, messages, options, should_stop
        )
        data = reply.data
        text = data["content"]
        if should_stop():
            if text and not context.judge_model:
                data.pop("tool_calls", None)
                yield reply
            elif usage := discarded_usage(reply):
                yield usage
            return
        calls = data.get("tool_calls", [])
        if not text and not calls:
            raise ValueError("Chat model returned an empty response")
        if opening and calls:
            raise ValueError("Tools are unavailable during chat opening")
        if unknown := citation_ids_unknown(text, supplied_ids):
            data["unknown_citations"] = unknown
            lp_logger(type=EVENTS.warning, msg="Unknown chat citation IDs")
        history.append(data)

        if context.judge_model and not calls:
            yield "judging"
            if should_stop():
                if usage := discarded_usage(reply):
                    yield usage
                return
            verdict, audit = _judge(context, messages, text)
            yield audit
            if should_stop():
                if usage := discarded_usage(reply):
                    yield usage
                return
            if verdict is not None and not verdict.approved:
                yield Message(
                    data,
                    reply.model,
                    reply.cost,
                    reply.num_tokens,
                    prompt,
                    meta=True,
                )
                if corrections < MAX_CORRECTIONS and step < MAX_STEPS - 1:
                    corrections += 1
                    history.append(AgentJudge.correction(verdict))
                    continue
                lp_logger(
                    type=EVENTS.warning, msg="Chat judge corrections exhausted"
                )
                # The audit row already owns this draft's usage.
                reply = Message(
                    dict(data), reply.model, num_tokens=0, prompt=prompt
                )
            if verdict is None or not verdict.approved:
                reply.data["review_warning"] = True
        yield reply
        if not calls:
            return

        refresh = False
        for call in calls:
            if should_stop():
                return
            fn = call.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            request = ToolRequest(call.get("id") or "", name, args)
            yield request
            if should_stop():
                return
            output = context.execute_tool(name, args)
            refresh = refresh or output.refresh_system_prompt
            tool: dict[str, Any] = {
                "role": "tool",
                "tool_call_id": request.id,
                "name": name,
                "content": output.result,
            }
            if output.render_data is not None:
                tool["data"] = output.render_data
            history.append(tool)
            yield Message(tool, reply.model, cost=output.cost)
        yield "state"
        if refresh:
            yield "briefcase_changed"
            prompt = _prompt(agent, context)
    raise RuntimeError("Chat reached the model step limit")


def _prompt(agent: Agent, context: TurnContext) -> Prompt:
    return Prompt(
        agent.generate_system_prompt(thread_id=context.thread_id),
        agent.generate_identity_prompt(
            thread_id=context.thread_id, time_context=context.time
        ),
        (agent.tool_schemas or [])
        if context.time.turn_kind == "message"
        else [],
    )
