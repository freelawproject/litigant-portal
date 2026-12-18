from __future__ import annotations

from typing import NotRequired, TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils.datastructures import MultiValueDict
from django.utils.translation import gettext as _

from litigant_portal.agents.message_schema import UserMessage
from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    ChatTurn,
    UserIdentity,
)
from litigant_portal.app.models.chat_engine import USER_CHAT_THREAD_TYPE
from litigant_portal.app.selectors.upload import user_upload_list
from litigant_portal.workers import services as workers
from litigant_portal.workers.types import ChatIntent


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


def _message(fields: MultiValueDict[str, str]) -> UserMessage | None:
    intent = fields.get("intent", ChatIntent.MESSAGE)
    text = fields.get("message", "").strip()
    attachments = fields.getlist("attachment_ids")
    if intent == ChatIntent.OPEN and not text and not attachments:
        return None
    if intent != ChatIntent.MESSAGE:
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
) -> ChatTurn:
    # The first submission has no thread to lock. Lock the identity first,
    # in the same order used by account merge and reset.
    identity = UserIdentity.objects.select_for_update().get(pk=identity_id)
    existing = ChatTurn.objects.filter(
        submitted_by=identity,
        submission_id=submission_id,
        thread__identity=identity,
        thread__thread_type=USER_CHAT_THREAD_TYPE,
    ).first()
    intent = ChatIntent.OPEN if message is None else ChatIntent.MESSAGE
    if existing is not None:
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
        thread = ChatThread.objects.create(
            identity=identity, thread_type=USER_CHAT_THREAD_TYPE
        )
        sequence = 1
    else:
        thread = ChatThread.objects.select_for_update().get(
            pk=thread_id, identity=identity, thread_type=USER_CHAT_THREAD_TYPE
        )
        if (
            message is None
            and workers.outstanding(thread_id=thread.pk).exists()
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
    workers.enqueue(turn=turn)
    return turn


def status(*, identity: UserIdentity, turn_id: UUID) -> TurnResult:
    try:
        return _result(
            workers.status(identity_id=identity.pk, turn_id=turn_id)
        )
    except ChatTurn.DoesNotExist as error:
        raise NotFound(_("Turn not found")) from error


def stop(*, identity: UserIdentity, turn_id: UUID) -> TurnResult:
    try:
        return _result(workers.stop(identity_id=identity.pk, turn_id=turn_id))
    except ChatTurn.DoesNotExist as error:
        raise NotFound(_("Turn not found")) from error
    except workers.StopConflict as error:
        raise Conflict(_("Unable to stop this turn.")) from error


def outstanding(*, thread: ChatThread) -> list[TurnResult]:
    return [_result(turn) for turn in workers.outstanding(thread_id=thread.pk)]
