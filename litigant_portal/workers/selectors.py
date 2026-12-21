from uuid import UUID

from django.db.models import QuerySet

from litigant_portal.app.models.chat_engine import USER_CHAT_THREAD_TYPE
from litigant_portal.workers.models import ChatTurn
from litigant_portal.workers.types import ChatTurnStatus


def chat_turn_list(*, identity_id: int) -> QuerySet[ChatTurn]:
    """
    Access follows the thread's current owner when an anonymous chat is kept.
    """
    return ChatTurn.objects.filter(
        thread__identity_id=identity_id,
        thread__thread_type=USER_CHAT_THREAD_TYPE,
    )


def chat_turn_get(*, identity_id: int, turn_id: UUID) -> ChatTurn:
    return chat_turn_list(identity_id=identity_id).get(pk=turn_id)


def chat_turn_outstanding_list(*, thread_id: UUID) -> QuerySet[ChatTurn]:
    """
    List unfinished turns in order for an already authorized conversation.
    """
    return ChatTurn.objects.filter(
        thread_id=thread_id,
        status__in=[
            ChatTurnStatus.QUEUED,
            ChatTurnStatus.RUNNING,
            ChatTurnStatus.STOPPING,
        ],
    ).order_by("sequence")
