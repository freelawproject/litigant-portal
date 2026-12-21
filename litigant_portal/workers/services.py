from uuid import UUID

from django.db import transaction
from procrastinate.contrib.django import app
from procrastinate.exceptions import ProcrastinateException

from litigant_portal.lp_logger import lp_logger
from litigant_portal.workers.models import ChatTurn
from litigant_portal.workers.selectors import chat_turn_list
from litigant_portal.workers.tasks import chat
from litigant_portal.workers.types import ChatTurnStatus


class QueueUnavailable(Exception):
    """
    The queue could not accept a submission or cancellation.
    """


class StopConflict(Exception):
    """
    The turn is still active but the queue could not cancel its job.
    """


def chat_turn_enqueue(*, turn: ChatTurn) -> None:
    """
    Enqueue inside the caller's transaction, in conversation order.
    """
    try:
        turn.job_id = chat.configure(
            lock=f"chat:{turn.thread_id}", lock_mode="ordered"
        ).defer(turn_id=str(turn.pk))
    except ProcrastinateException as error:
        lp_logger(source="worker", type=error, msg="Chat enqueue failed")
        raise QueueUnavailable from error
    turn.save(update_fields=["job_id"])


@transaction.atomic
def chat_turn_stop(*, identity_id: int, turn_id: UUID) -> ChatTurn:
    """
    Cancel a queued job or ask its running thread to stop between reads.
    Repeated requests return the current status.
    """
    turn = (
        chat_turn_list(identity_id=identity_id)
        .select_for_update(of=("self",))
        .get(pk=turn_id)
    )
    if turn.status not in (ChatTurnStatus.QUEUED, ChatTurnStatus.RUNNING):
        return turn
    try:
        if turn.job_id is None or not app.job_manager.cancel_job_by_id(
            turn.job_id, abort=True
        ):
            raise StopConflict
    except ProcrastinateException as error:
        lp_logger(source="worker", type=error, msg="Chat cancellation failed")
        raise QueueUnavailable from error
    turn.status = (
        ChatTurnStatus.STOPPED
        if turn.status == ChatTurnStatus.QUEUED
        else ChatTurnStatus.STOPPING
    )
    turn.save(update_fields=["status", "updated_at"])
    return turn
