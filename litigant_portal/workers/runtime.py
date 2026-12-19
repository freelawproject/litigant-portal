import asyncio
import json
import socket
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from contextvars import copy_context
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from asgiref.sync import sync_to_async
from django.db import connections
from django.utils import timezone
from procrastinate.contrib.django import app
from procrastinate.exceptions import ProcrastinateException
from procrastinate.jobs import Status
from websockets.asyncio.server import ServerConnection, unix_serve
from websockets.exceptions import ConnectionClosed

from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.workers.models import ChatTurn
from litigant_portal.workers.types import (
    ChatEventType,
    ChatFlow,
    ChatTurnStatus,
    RunTurn,
)

# The proxy checks for a route while the turn is queued. Don't keep a
# worker thread waiting indefinitely if the browser has already gone away.
ATTACH_SECONDS = 2
RECOVERY_INTERVAL_SECONDS = 30
SOCKET_DIR = Path.home() / ".lp-chat"


@cache
def worker_host() -> str:
    return socket.gethostbyname(socket.gethostname())


def socket_path(worker_id: UUID) -> Path:
    return SOCKET_DIR / f"{worker_id}.sock"


@sync_to_async(thread_sensitive=False)
def _reconcile(job_id: int) -> Status:
    try:
        turns = ChatTurn.objects.filter(job_id=job_id)
        turns.filter(
            status__in=[
                ChatTurnStatus.QUEUED,
                ChatTurnStatus.RUNNING,
                ChatTurnStatus.STOPPING,
            ]
        ).update(
            status=ChatTurnStatus.INTERRUPTED,
            worker_id=None,
            worker_host="",
            updated_at=timezone.now(),
        )
        # The process can die after the reply commits and before the
        # queue acknowledges the job. Never repeat the model or tools.
        status = turns.values_list("status", flat=True).first()
        if status == ChatTurnStatus.COMPLETED:
            return Status.SUCCEEDED
        if status == ChatTurnStatus.STOPPED:
            return Status.ABORTED
        return Status.FAILED
    finally:
        connections.close_all()


async def _recover_job(job_id: int) -> None:
    # Resolve the turn before releasing its place in the conversation.
    status = await _reconcile(job_id)
    try:
        await app.job_manager.finish_job_by_id_async(
            job_id, status, delete_job=False
        )
    except ProcrastinateException:
        # Another replica may have handled the same stale job.
        if await app.job_manager.get_job_status_async(job_id) == Status.DOING:
            raise
    else:
        lp_logger(
            source="worker",
            type=EVENTS.warning,
            msg="Recovered stalled chat job",
        )


async def _recover_stalled() -> None:
    """
    Check worker heartbeats regardless of how long inference takes.
    """
    while True:
        try:
            stalled = await app.job_manager.get_stalled_jobs(queue="chat")
        except Exception as error:
            lp_logger(source="worker", type=error, msg="Chat recovery failed")
        else:
            for job in stalled:
                if job.id is None:
                    continue
                try:
                    await _recover_job(job.id)
                except Exception as error:
                    lp_logger(
                        source="worker",
                        type=error,
                        msg="Chat job recovery failed",
                    )
        await asyncio.sleep(RECOVERY_INTERVAL_SECONDS)


async def _wait_for_turn(turn: asyncio.Future[None]) -> None:
    # Procrastinate sets the abort reason before cancelling the task.
    # Keep the conversation lock until the thread observes Stop, saves
    # the reply and releases the socket, even if cancelled again.
    cancelled = False
    while not turn.done():
        try:
            await asyncio.shield(turn)
        except asyncio.CancelledError:
            cancelled = True
    turn.result()
    if cancelled:
        raise asyncio.CancelledError


class ChatRuntime:
    """
    The event loop owns the threads, flow registry, sockets and drafts.
    Chat threads call register and publish while executing their turns.
    """

    def __init__(self, execute: RunTurn) -> None:
        self.execute = execute
        self.worker_id = uuid4()
        self.loop = asyncio.get_running_loop()
        self.flows: dict[UUID, ChatFlow] = {}
        self._warm_thread: ThreadPoolExecutor | None = None
        self._warm_jobs = 0

    async def run_in_thread(self, work: Callable[[], None]) -> None:
        """
        Procrastinate limits concurrent jobs. Give the first job the warm
        thread and retire each additional thread when its turn finishes.
        """
        context = copy_context()
        warm = self._warm_thread
        if warm is None or self._warm_jobs:
            extra = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="chat-extra"
            )
            try:
                turn = self.loop.run_in_executor(extra, context.run, work)
            except RuntimeError as error:
                if warm is None:
                    raise
                # The queue already handed us this turn. If the OS refuses
                # another thread, let the warm thread take it when free.
                lp_logger(
                    source="worker",
                    type=error,
                    msg="Chat thread unavailable, waiting for warm thread",
                )
            else:
                await _wait_for_turn(turn)
                return
            finally:
                extra.shutdown(wait=False)

        self._warm_jobs += 1
        try:
            await _wait_for_turn(
                self.loop.run_in_executor(warm, context.run, work)
            )
        finally:
            self._warm_jobs -= 1

    def _on_loop(self, operation: Coroutine[Any, Any, None]) -> None:
        asyncio.run_coroutine_threadsafe(operation, self.loop).result()

    @contextmanager
    def register(self, turn_id: UUID) -> Generator[ChatFlow]:
        flow = ChatFlow(turn_id)
        self._on_loop(self._add(flow))
        code = 1011
        try:
            yield flow
            code = 1000
        finally:
            self._on_loop(self._remove(flow, code))

    async def _add(self, flow: ChatFlow) -> None:
        if flow.turn_id in self.flows:
            raise RuntimeError("Turn already active")
        self.flows[flow.turn_id] = flow

    async def _remove(self, flow: ChatFlow, code: int) -> None:
        del self.flows[flow.turn_id]
        if flow.socket is not None:
            await flow.socket.close(code)

    def publish(self, flow: ChatFlow, event: ChatEventType) -> None:
        # At most one outstanding event per thread. A slow reader gets
        # detached at the first blocked write, never a backlog of tokens.
        self._on_loop(self._publish(flow, event))

    async def _publish(self, flow: ChatFlow, event: ChatEventType) -> None:
        if event["type"] == "content_delta":
            flow.draft.append(event["content"])
        client = flow.socket
        if client is None:
            return
        try:
            async with asyncio.timeout(0.25):
                await client.send(json.dumps(event))
        except ConnectionClosed:
            flow.socket = None
        except TimeoutError:
            flow.socket = None
            client.transport.abort()
            lp_logger(
                source="worker",
                type=EVENTS.warning,
                msg="Detached slow chat stream",
            )

    async def attach(self, client: ServerConnection) -> None:
        assert client.request is not None
        try:
            turn_id = UUID(client.request.path.removeprefix("/ws/chat/"))
        except ValueError:
            await client.close(1008)
            return
        flow = self.flows.get(turn_id)
        if flow is None or flow.attached.is_set() or flow.draft:
            await client.close(1008)
            return

        flow.socket = client
        flow.attached.set()
        lp_logger(
            source="worker", type=EVENTS.debug, msg="Chat stream attached"
        )
        try:
            async for message in client:
                if message != "stop":
                    await client.close(1008)
                    break
                flow.stop_requested.set()
        except ConnectionClosed:
            pass
        finally:
            flow.socket = None
            lp_logger(
                source="worker", type=EVENTS.debug, msg="Chat stream detached"
            )

    @asynccontextmanager
    async def serve(self, *, recover: bool) -> AsyncGenerator[None]:
        """
        Keep the chat thread and listener alive until the queue drains.
        The warm process handles stalled jobs for the whole replica.
        """
        SOCKET_DIR.mkdir(mode=0o700, exist_ok=True)
        path = socket_path(self.worker_id)
        warm = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="chat-warm"
        )
        try:
            # Executors start threads lazily. Start this one before claiming jobs.
            await self.loop.run_in_executor(warm, lambda: None)
            self._warm_thread = warm
            async with (
                unix_serve(
                    self.attach, path, compression=None, close_timeout=1
                ),
                app.open_async(),
                asyncio.TaskGroup() as tasks,
            ):
                lp_logger(
                    source="worker",
                    type=EVENTS.info,
                    msg="Chat worker started",
                )
                recovery = (
                    tasks.create_task(_recover_stalled()) if recover else None
                )
                try:
                    yield
                finally:
                    if recovery:
                        recovery.cancel()
        finally:
            self._warm_thread = None
            warm.shutdown(wait=False)
            path.unlink(missing_ok=True)
            lp_logger(
                source="worker", type=EVENTS.info, msg="Chat worker stopped"
            )
