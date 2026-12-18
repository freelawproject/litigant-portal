from uuid import UUID

from django.utils import timezone
from procrastinate import JobContext
from procrastinate.contrib.django import app

from litigant_portal.app.services.utils import release_idle_db_connection
from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.workers.models import ChatTurn
from litigant_portal.workers.runtime import (
    ATTACH_SECONDS,
    ChatRuntime,
    worker_host,
)
from litigant_portal.workers.types import ChatTurnStatus


@app.task(queue="chat", pass_context=True)
def chat_probe(context: JobContext, *, turn_id: str) -> None:
    """
    Exercise the queue and socket with synthetic turns only. No public
    submission calls this task.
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
            raise RuntimeError("Cannot claim queued chat turn")
        lp_logger(source="worker", type=EVENTS.info, msg="Chat turn started")
        owned = turn.filter(worker_id=runtime.worker_id)
        status = ChatTurnStatus.FAILED
        try:
            release_idle_db_connection()
            flow.attached.wait(ATTACH_SECONDS)

            # A blocking read per chunk, with time to observe two jobs
            # running while a third waits for a thread.
            for index in range(50):
                if flow.stop_requested.wait(0.1):
                    status = ChatTurnStatus.STOPPED
                    break
                runtime.publish(
                    flow,
                    {"type": "content_delta", "content": f"{index} "},
                )
            else:
                status = ChatTurnStatus.COMPLETED
        finally:
            saved = owned.update(
                status=status,
                worker_host="",
                worker_id=None,
                updated_at=timezone.now(),
            )
        if not saved:
            raise RuntimeError("Lost chat turn ownership")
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
