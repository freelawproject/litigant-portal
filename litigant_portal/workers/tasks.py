from contextlib import closing
from uuid import UUID

from django.db import connections, transaction
from django.utils import timezone
from procrastinate import JobContext
from procrastinate.contrib.django import app
from procrastinate.exceptions import JobAborted
from procrastinate.job_context import AbortReason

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
async def chat(context: JobContext, *, turn_id: str) -> None:
    """
    Only the turn ID crosses the queue. The worker supplies the runtime
    and chooses a chat thread for the blocking work.
    """
    runtime: ChatRuntime = context.additional_context["runtime"]
    await runtime.run_in_thread(lambda: _run_turn(runtime, context, turn_id))


def _run_turn(runtime: ChatRuntime, context: JobContext, turn_id: str) -> None:
    turns = ChatTurn.objects.filter(pk=turn_id, job_id=context.job.id)
    with runtime.register(UUID(turn_id)) as flow:
        outcome = None

        def should_stop() -> bool:
            return flow.stop_requested.is_set() or context.should_abort()

        def finish(status: ChatTurnStatus) -> ChatTurnStatus:
            nonlocal outcome
            if (
                status == ChatTurnStatus.STOPPED
                and context.abort_reason() == AbortReason.SHUTDOWN
            ):
                status = ChatTurnStatus.INTERRUPTED
            outcome = _finish(
                turn_id=flow.turn_id,
                worker_id=runtime.worker_id,
                status=status,
            )
            return outcome

        try:
            claimed = turns.filter(status=ChatTurnStatus.QUEUED).update(
                status=ChatTurnStatus.RUNNING,
                worker_host=worker_host(),
                worker_id=runtime.worker_id,
                updated_at=timezone.now(),
            )
            if not claimed:
                # Stop or deletion may have won the race with the claim.
                raise JobAborted
            lp_logger(
                source="worker", type=EVENTS.info, msg="Chat turn started"
            )
            release_idle_db_connection()
            flow.attached.wait(ATTACH_SECONDS)
            turn = turns.select_related("thread").get(
                worker_id=runtime.worker_id
            )
            if turn.status == ChatTurnStatus.STOPPING:
                # The HTTP Stop can reach the database before its queue
                # notification reaches this process.
                flow.stop_requested.set()
            with closing(runtime.execute(turn, should_stop, finish)) as events:
                for event in events:
                    if event["type"] == "error":
                        finish(ChatTurnStatus.FAILED)
                    runtime.publish(flow, event)
            if outcome not in (
                ChatTurnStatus.COMPLETED,
                ChatTurnStatus.STOPPED,
                ChatTurnStatus.INTERRUPTED,
            ):
                raise RuntimeError("Chat ended without committing a result")
        except JobAborted:
            raise
        except Exception:
            # A failed final save rolls the status back too. Only clean up
            # a route that still belongs to this worker.
            turns.filter(worker_id=runtime.worker_id).update(
                status=ChatTurnStatus.FAILED,
                worker_id=None,
                worker_host="",
                updated_at=timezone.now(),
            )
            raise
        finally:
            connections.close_all()

        if outcome == ChatTurnStatus.INTERRUPTED:
            raise JobAborted
        if outcome == ChatTurnStatus.STOPPED:
            lp_logger(
                source="worker", type=EVENTS.info, msg="Chat turn stopped"
            )
            runtime.publish(flow, {"type": "stopped"})
        else:
            lp_logger(
                source="worker", type=EVENTS.info, msg="Chat turn completed"
            )
        runtime.publish(flow, {"type": "done"})
    if outcome == ChatTurnStatus.STOPPED:
        raise JobAborted
