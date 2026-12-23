from __future__ import annotations

from collections.abc import Callable, Generator, Iterator
from contextlib import nullcontext
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import litellm
from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils.datastructures import MultiValueDict
from django.utils.translation import gettext as _
from django.utils.translation import override

from litigant_portal.agents import engine
from litigant_portal.agents.assistant import LitigantAssistant
from litigant_portal.agents.base import Agent, Tool, ToolOutput
from litigant_portal.agents.bedrock import ResolvedBedrockModel
from litigant_portal.agents.message_schema import UserMessage
from litigant_portal.agents.tools.load_topic_flow import (
    topic_flow_from_path,
    topic_flow_path,
)
from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    ChatTurn,
    UserIdentity,
)
from litigant_portal.app.models.chat_engine import USER_CHAT_THREAD_TYPE
from litigant_portal.app.selectors.site import site_get
from litigant_portal.app.selectors.upload import user_upload_list
from litigant_portal.app.services import chat_engine
from litigant_portal.app.services.bedrock import (
    bedrock_catalog_invalidate_on_error,
)
from litigant_portal.app.services.utils import is_pool_timeout
from litigant_portal.lp_logger import lp_logger
from litigant_portal.workers import interface as workers


class TurnResult(TypedDict):
    turn_id: str
    thread_id: str
    sequence: int
    intent: str
    status: str
    client_timezone_invalid: NotRequired[bool]


class InvalidInput(ValueError):
    pass


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


Unavailable = workers.QueueUnavailable


def _result(turn: ChatTurn) -> TurnResult:
    return {
        "turn_id": str(turn.pk),
        "thread_id": str(turn.thread_id),
        "sequence": turn.sequence,
        "intent": turn.intent,
        "status": turn.status,
    }


def _chat_thread_create(
    *, identity: UserIdentity, thread_type: str, topic_flow: str
) -> ChatThread:
    """A new thread, started on ``topic_flow`` when it names an enabled flow."""
    flow = (
        topic_flow_from_path(topic_flow, graph=False) if topic_flow else None
    )
    state = {"active_topic_flow": topic_flow_path(flow)} if flow else {}
    return ChatThread.objects.create(
        identity=identity, thread_type=thread_type, state=state
    )


def _message(fields: MultiValueDict[str, str]) -> UserMessage | None:
    intent = fields.get("intent", workers.ChatIntent.MESSAGE)
    text = fields.get("message", "").strip()
    attachments = fields.getlist("attachment_ids")
    if intent == workers.ChatIntent.OPEN and not text and not attachments:
        return None
    if intent != workers.ChatIntent.MESSAGE:
        raise InvalidInput(_("Invalid chat request"))
    if not text and not attachments:
        raise InvalidInput(_("Message is required"))

    message: UserMessage = {"role": "user", "content": text}
    if attachments:
        try:
            message["attachments"] = list(
                dict.fromkeys(str(UUID(value)) for value in attachments)
            )
        except ValueError as error:
            raise InvalidInput(_("Invalid attachment")) from error
    return message


def submit(
    *,
    identity: UserIdentity,
    fields: MultiValueDict[str, str],
    language: str | None,
) -> TurnResult:
    """
    Submit a message or open a conversation. Retrying the same submission
    returns the original turn, even if the first request created the thread.
    """
    try:
        submission_id = UUID(fields.get("submission_id", ""))
        raw_thread_id = fields.get("thread_id")
        thread_id = UUID(raw_thread_id) if raw_thread_id else None
    except ValueError as error:
        raise InvalidInput(_("Invalid chat request")) from error
    message = _message(fields)
    timezone_name = fields.get("client_timezone", "")
    if timezone_name:
        try:
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            timezone_name = ""

    # Resolve the lazy identity before the transaction. A failed enqueue
    # must not roll back creation of the visitor's Django session.
    try:
        turn = _submit(
            identity_id=identity.pk,
            submission_id=submission_id,
            thread_id=thread_id,
            message=message,
            client_timezone=timezone_name,
            language=language or settings.LANGUAGE_CODE,
            topic_flow=fields.get("topic_flow", ""),
        )
    except (UserIdentity.DoesNotExist, ChatThread.DoesNotExist) as error:
        raise NotFound(_("Thread not found")) from error
    result = _result(turn)
    if fields.get("client_timezone") and not timezone_name:
        result["client_timezone_invalid"] = True
    return result


@transaction.atomic
def _submit(
    *,
    identity_id: int,
    submission_id: UUID,
    thread_id: UUID | None,
    message: UserMessage | None,
    client_timezone: str,
    language: str,
    topic_flow: str,
) -> ChatTurn:
    # The first submission has no thread to lock. Lock the identity first,
    # in the same order used by account merge and reset.
    identity = UserIdentity.objects.select_for_update().get(pk=identity_id)
    intent = (
        workers.ChatIntent.OPEN
        if message is None
        else workers.ChatIntent.MESSAGE
    )

    # Keeping an anonymous chat transfers its thread and clears submitted_by.
    try:
        existing = workers.chat_turn_list(identity_id=identity.pk).get(
            submission_id=submission_id
        )
    except ChatTurn.DoesNotExist:
        pass
    except ChatTurn.MultipleObjectsReturned as error:
        # Both identities could have used the same ID before the merge.
        raise Conflict(
            _("Reload this conversation before sending again.")
        ) from error
    else:
        same_thread = thread_id is None or existing.thread_id == thread_id
        same_input = (
            message is None
            or ChatMessage.objects.filter(
                turn=existing, data=message, hidden=False, meta=False
            ).exists()
        )
        if same_thread and existing.intent == intent and same_input:
            return existing
        raise Conflict(_("Reload this conversation before sending again."))

    # Retrying an accepted message still works after an upload is deleted.
    attachments = message.get("attachments") if message else None
    if attachments:
        owned = user_upload_list(identity=identity).filter(id__in=attachments)
        if owned.count() != len(attachments):
            raise InvalidInput(_("Invalid attachment"))

    if thread_id is None:
        thread = _chat_thread_create(
            identity=identity,
            thread_type=USER_CHAT_THREAD_TYPE,
            topic_flow=topic_flow,
        )
        sequence = 1
    else:
        thread = ChatThread.objects.select_for_update().get(
            pk=thread_id, identity=identity, thread_type=USER_CHAT_THREAD_TYPE
        )
        if (
            message is None
            and workers.chat_turn_outstanding_list(
                thread_id=thread.pk
            ).exists()
        ):
            raise Conflict(_("A reply is already in progress."))
        last = ChatTurn.objects.filter(thread=thread).aggregate(
            last=Max("sequence", default=0)
        )
        sequence = last["last"] + 1
        thread.save(update_fields=["updated_at"])

    turn = ChatTurn.objects.create(
        thread=thread,
        sequence=sequence,
        submitted_by=identity,
        submission_id=submission_id,
        intent=intent,
        client_timezone=client_timezone,
        language=language,
    )
    if message is not None:
        # Count tokens at execution time, once the model is known.
        ChatMessage.objects.create(
            thread=thread, turn=turn, data=message, git_sha=settings.GIT_SHA
        )
    workers.chat_turn_enqueue(turn=turn)
    return turn


def status(*, identity: UserIdentity, turn_id: UUID) -> TurnResult:
    try:
        return _result(
            workers.chat_turn_get(identity_id=identity.pk, turn_id=turn_id)
        )
    except ChatTurn.DoesNotExist as error:
        raise NotFound(_("Turn not found")) from error


def stop(*, identity: UserIdentity, turn_id: UUID) -> TurnResult:
    try:
        return _result(
            workers.chat_turn_stop(identity_id=identity.pk, turn_id=turn_id)
        )
    except ChatTurn.DoesNotExist as error:
        raise NotFound(_("Turn not found")) from error
    except workers.StopConflict as error:
        raise Conflict(_("Unable to stop this turn.")) from error


def outstanding(*, thread: ChatThread) -> list[TurnResult]:
    return [
        _result(turn)
        for turn in workers.chat_turn_outstanding_list(thread_id=thread.pk)
    ]


def run(
    *,
    identity: UserIdentity,
    message: str,
    agent_class: type[Agent],
    thread_type: str,
    model: str | None = None,
    thread_id: str | None = None,
    attachment_ids: list[str] | None = None,
    client_timezone: ZoneInfo | None = None,
    intent: Literal["message", "open"] = "message",
    topic_flow: str = "",
) -> Iterator[workers.ChatEventType]:
    """
    Run the agent inline for evaluations.
    Resolve the model before creating a thread or returning the stream.
    """
    if intent not in {"message", "open"} or (
        intent == "open" and (message or attachment_ids)
    ):
        raise ValueError("Invalid chat intent or opening payload")
    thread = (
        chat_engine.chat_thread_get(
            identity=identity, thread_id=thread_id, thread_type=thread_type
        )
        if thread_id
        else None
    )
    agent = agent_class()
    target = chat_engine.model_target(agent, model)
    thread = thread or _chat_thread_create(
        identity=identity, thread_type=thread_type, topic_flow=topic_flow
    )
    agent.prepare_thread(thread_id=thread.id)
    user_message = None
    if intent == "message":
        data: dict[str, Any] = {"role": "user", "content": message}
        if attachment_ids:
            data["attachments"] = [str(i) for i in attachment_ids]
        user_message = chat_engine.chat_message_create(
            thread_id=thread.id, data=data, model=target.model
        )

    def events() -> Iterator[workers.ChatEventType]:
        yield {
            "type": "thread",
            "thread_id": str(thread.id),
        }
        try:
            yield from _execute(
                thread=thread,
                user_message=user_message,
                agent=agent,
                target=target,
                client_timezone=client_timezone,
            )
        except Exception as error:
            lp_logger(
                type=error,
                msg="Chat execution failed",
                context={"status_code": getattr(error, "status_code", None)},
            )
            yield _failure(error, thread)
        yield {"type": "done"}

    return events()


def run_turn(
    turn: ChatTurn, should_stop: Callable[[], bool], finish: workers.FinishTurn
) -> Generator[workers.ChatEventType]:
    """
    Build the agent after claiming the job so a queued follow-up sees
    the preceding reply and the facts its tools saved.
    """
    with override(turn.language):
        thread = turn.thread
        try:
            if should_stop():
                finish(workers.ChatTurnStatus.STOPPED)
                return
            agent = LitigantAssistant()
            target = chat_engine.model_target(agent, None)
            agent.prepare_thread(thread_id=thread.id)
            user_message = None
            if turn.intent == workers.ChatIntent.MESSAGE:
                user_message = ChatMessage.objects.get(
                    thread=thread, turn=turn, data__role="user", hidden=False
                )
                user_message.num_tokens = litellm.token_counter(
                    model=target.model, text=user_message.data["content"]
                )
                user_message.save(update_fields=["num_tokens"])
            yield from _execute(
                thread=thread,
                turn=turn,
                user_message=user_message,
                agent=agent,
                target=target,
                client_timezone=ZoneInfo(turn.client_timezone)
                if turn.client_timezone
                else None,
                should_stop=should_stop,
                finish=finish,
            )
        except Exception as error:
            # Procrastinate reports the re-raised exception through lp_logger.
            yield _failure(error, thread)
            raise


def _failure(error: Exception, thread: ChatThread) -> workers.ChatEventType:
    bedrock_catalog_invalidate_on_error(error)
    return chat_engine._stream_error_event(
        None if is_pool_timeout(error) else thread
    )


def _save(
    thread: ChatThread, turn: ChatTurn | None, message: engine.Message
) -> None:
    prompt = message.prompt
    artifact = None
    if prompt:
        artifact = chat_engine.prompt_artifact_get_or_create(
            system_prompt=prompt.shared, tool_schemas=prompt.tools
        )
    chat_engine.chat_message_create(
        thread_id=thread.id,
        turn=turn,
        data=message.data,
        model=message.model,
        num_tokens=message.num_tokens,
        cost=message.cost,
        meta=message.meta,
        prompt_artifact=artifact,
        identity_prompt=prompt.identity if prompt else None,
    )


def _turn_context(
    *,
    thread: ChatThread,
    turn: ChatTurn | None,
    user_message: ChatMessage | None,
    tools: dict[str, type[Tool]],
    target: ResolvedBedrockModel,
    client_timezone: ZoneInfo | None,
) -> engine.TurnContext:
    messages = chat_engine.conversation_messages(thread, turn=turn)
    cache: dict[str, Any] = {}

    def build_messages(
        prompt: str, history: engine.History
    ) -> tuple[engine.History, set[str]]:
        outgoing = chat_engine._messages_for_llm(
            prompt,
            history,
            attachment_cache=cache,
            capabilities=target.capabilities,
            allow_tools=user_message is not None,
        )
        return outgoing, chat_engine._supplied_citation_ids(
            prompt, outgoing[1:]
        )

    def execute_tool(name: str, args: dict[str, Any]) -> ToolOutput:
        return chat_engine._execute_tool(
            tool_class=tools.get(name),
            args=args,
            thread_id=thread.id,
            name=name,
        )

    judge_model = site_get().judge_model or ""
    return engine.TurnContext(
        thread_id=thread.id,
        time=chat_engine.turn_time(
            messages, user_message, client_timezone, turn
        ),
        history=[dict(m.data) for m in messages],
        state=thread.state,
        target=target,
        api_key=settings.BEDROCK_API_KEY,
        judge_model=judge_model,
        timeout=engine.MODEL_TIMEOUT_SECONDS if turn or judge_model else None,
        resolve_judge=lambda: chat_engine.bedrock_model_target(
            model=judge_model
        ),
        build_messages=build_messages,
        execute_tool=execute_tool,
    )


def _save_reply(
    thread: ChatThread,
    turn: ChatTurn | None,
    reply: engine.Message,
    finish: workers.FinishTurn | None,
    *,
    stopped: bool,
    buffered: bool,
) -> workers.ChatTurnStatus:
    status = (
        workers.ChatTurnStatus.STOPPED
        if stopped
        else workers.ChatTurnStatus.COMPLETED
    )
    with transaction.atomic() if turn else nullcontext():
        if finish:
            # Keeping an anonymous chat locks the thread, then its turns.
            # Match that order before finish() locks the turn to check for Stop.
            ChatThread.objects.select_for_update().only("pk").get(pk=thread.pk)
            status = finish(status)
        if status == workers.ChatTurnStatus.COMPLETED or not buffered:
            _save(thread, turn, reply)
            thread.save(update_fields=["updated_at"])
        elif usage := engine.discarded_usage(reply):
            _save(thread, turn, usage)
    return status


def _execute(
    *,
    thread: ChatThread,
    user_message: ChatMessage | None,
    agent: Agent,
    target: ResolvedBedrockModel,
    client_timezone: ZoneInfo | None,
    turn: ChatTurn | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    finish: workers.FinishTurn | None = None,
) -> Iterator[workers.ChatEventType]:
    thread.refresh_from_db(fields=["state"])
    yield {"type": "state", "state": thread.state}
    tools = agent.tools_by_name
    context = _turn_context(
        thread=thread,
        turn=turn,
        user_message=user_message,
        tools=tools,
        target=target,
        client_timezone=client_timezone,
    )
    for event in engine.run(
        agent=agent, context=context, should_stop=should_stop
    ):
        if isinstance(event, engine.Text):
            yield {"type": "content_delta", "content": event.content}
        elif isinstance(event, engine.ToolRequest):
            yield chat_engine.tool_call_event(
                tools.get(event.name), event.id, event.name, event.args
            )
        elif isinstance(event, engine.Message):
            data = event.data
            if event.meta:
                _save(thread, turn, event)
                continue
            if data["role"] == "tool":
                _save(thread, turn, event)
                yield chat_engine.tool_response_event(
                    tools.get(data["name"]), data
                )
                continue
            final = not data.get("tool_calls")
            if final:
                status = _save_reply(
                    thread,
                    turn,
                    event,
                    finish,
                    stopped=should_stop(),
                    buffered=bool(context.judge_model),
                )
                if status != workers.ChatTurnStatus.COMPLETED:
                    return
            else:
                _save(thread, turn, event)
            if context.judge_model and data.get("content"):
                delta: workers.ContentDeltaEventType = {
                    "type": "content_delta",
                    "content": data["content"],
                }
                if data.get("review_warning"):
                    delta["review_warning"] = True
                yield delta
            if final:
                break
        elif event == "state":
            thread.refresh_from_db(fields=["state"])
            context.state = thread.state
            yield {"type": "state", "state": thread.state}
        else:
            yield {"type": event}
    else:
        if finish:
            finish(workers.ChatTurnStatus.STOPPED)
        return

    if user_message and not thread.description and not should_stop():
        try:
            description = chat_engine.chat_thread_generate_description(
                thread=thread, turn=turn
            )
            if description:
                yield {"type": "description", "description": description}
        except Exception as error:
            if turn is None and is_pool_timeout(error):
                raise
            bedrock_catalog_invalidate_on_error(error)
            lp_logger(
                source="worker" if turn else "server",
                type=error,
                msg="Chat description generation failed",
                context={"status_code": getattr(error, "status_code", None)},
            )
