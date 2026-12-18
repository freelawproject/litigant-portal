from uuid import UUID

from django.db import transaction
from django.utils import timezone
from procrastinate import JobContext
from procrastinate.contrib.django import app
from procrastinate.exceptions import JobAborted

from litigant_portal.app.services.utils import release_idle_db_connection
from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.workers.models import ChatTurn
from litigant_portal.workers.runtime import (
    ATTACH_SECONDS,
    ChatRuntime,
    worker_host,
)
from litigant_portal.workers.types import ChatTurnStatus


@transaction.atomic
def _finish(
    *, turn_id: UUID, worker_id: UUID, status: ChatTurnStatus
) -> ChatTurnStatus:
    # Stop can commit while the last chunk is in flight. Take the same
    # lock as stop() before deciding which status to send to the browser.
    turn = ChatTurn.objects.select_for_update().get(
        pk=turn_id, worker_id=worker_id
    )
    if (
        turn.status == ChatTurnStatus.STOPPING
        and status == ChatTurnStatus.COMPLETED
    ):
        status = ChatTurnStatus.STOPPED
    turn.status = status
    turn.worker_id = None
    turn.worker_host = ""
    turn.save(
        update_fields=["status", "worker_id", "worker_host", "updated_at"]
    )
    return status


@app.task(queue="chat", pass_context=True)
def chat(context: JobContext, *, turn_id: str) -> None:
    """
    Claim a submitted turn. The prototype still emits synthetic text.
    """
    runtime: ChatRuntime = context.additional_context["runtime"]
    turn = ChatTurn.objects.filter(pk=turn_id, job_id=context.job.id)
    with runtime.register(UUID(turn_id)) as flow:
        claimed = turn.filter(status=ChatTurnStatus.QUEUED).update(
            status=ChatTurnStatus.RUNNING,
            worker_host=worker_host(),
            worker_id=runtime.worker_id,
            updated_at=timezone.now(),
        )
        if not claimed:
            # The queue may have fetched this job just before Stop.
            if turn.filter(status=ChatTurnStatus.STOPPED).exists():
                raise JobAborted
            raise RuntimeError("Cannot claim queued chat turn")
        lp_logger(source="worker", type=EVENTS.info, msg="Chat turn started")
        status = ChatTurnStatus.FAILED
        try:
            release_idle_db_connection()
            flow.attached.wait(ATTACH_SECONDS)

            # A blocking read per chunk, with time to observe two jobs
            # running while a third waits for a thread.
            for index in range(50):
                if flow.stop_requested.wait(0.1) or context.should_abort():
                    status = ChatTurnStatus.STOPPED
                    break
                runtime.publish(
                    flow,
                    {"type": "content_delta", "content": f"{index} "},
                )
            else:
                status = ChatTurnStatus.COMPLETED
        finally:
            status = _finish(
                turn_id=flow.turn_id,
                worker_id=runtime.worker_id,
                status=status,
            )
        if status == ChatTurnStatus.STOPPED:
            lp_logger(
                source="worker", type=EVENTS.info, msg="Chat turn stopped"
            )
            runtime.publish(flow, {"type": "stopped"})
        else:
            lp_logger(
                source="worker", type=EVENTS.info, msg="Chat turn completed"
            )
        runtime.publish(flow, {"type": "done"})
    if status == ChatTurnStatus.STOPPED and context.should_abort():
        raise JobAborted
