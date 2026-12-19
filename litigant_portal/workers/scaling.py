"""
Scale the chat processes in one replica. Procrastinate still owns every job.
The parent and its children share only a private socket for capacity and EOF.
"""

import asyncio
import signal
import socket
import sys
from contextlib import closing, suppress
from typing import Any
from uuid import UUID

from procrastinate import JobContext
from procrastinate.contrib.django import app
from procrastinate.middleware import AsyncCallNext
from procrastinate.worker import Worker

from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.workers.runtime import ChatRuntime, socket_path

POLL_SECONDS = 0.25
STARTUP_SECONDS = 30
MAX_BACKOFF_SECONDS = 30


async def _has_waiting_chat() -> bool:
    # Chat jobs are immediately due and ordered by conversation. A waiting
    # follow-up cannot run while another worker holds its conversation lock.
    row = await app.connector.execute_query_one_async(
        """
        SELECT EXISTS (
            SELECT 1 FROM procrastinate_jobs AS waiting
            WHERE waiting.queue_name = 'chat' AND waiting.status = 'todo'
                AND (waiting.scheduled_at IS NULL OR waiting.scheduled_at <= now())
                AND NOT EXISTS (
                    SELECT 1 FROM procrastinate_jobs AS active
                    WHERE active.lock = waiting.lock AND active.status = 'doing'
                )
        ) AS waiting
        """
    )
    return bool(row["waiting"])


class WorkerPool:
    """
    The original process also runs turns. Each child reports idle, busy or
    full to that process. Only the parent can start another worker.
    """

    def __init__(
        self,
        concurrency: int,
        max_processes: int,
        idle_seconds: int,
        parent_fd: int | None,
    ) -> None:
        self.concurrency = concurrency
        self.max_processes = max_processes
        self.idle_seconds = idle_seconds
        self.parent_fd = parent_fd
        self._parent: asyncio.StreamWriter | None = None
        self._active = 0
        self._child_full: dict[asyncio.subprocess.Process, bool] = {}
        self._changed = asyncio.Event()
        self._stop = asyncio.Event()
        self._backoff = 0

    def _retry_later(self) -> None:
        self._backoff = min(MAX_BACKOFF_SECONDS, max(1, self._backoff * 2))

    async def _track_job(
        self, call_next: AsyncCallNext, context: JobContext, worker: Worker
    ) -> Any:
        # Worker middleware runs on the event loop and covers the entire
        # job, including waiting for a thread and closing the WebSocket.
        self._active += 1
        try:
            self._report_capacity()
            return await call_next()
        finally:
            self._active -= 1
            self._report_capacity()

    def _report_capacity(self) -> None:
        if self._stop.is_set():
            return
        if self._parent is None:
            self._changed.set()
            return
        if self._active == 0:
            state = b"idle\n"
        elif self._active >= self.concurrency:
            state = b"full\n"
        else:
            state = b"busy\n"
        self._parent.write(state)

    async def _wait_for_parent(self, reader: asyncio.StreamReader) -> None:
        # Closing the channel asks us to drain, even if the parent crashed.
        with suppress(ConnectionError):
            await reader.read(1)

    async def run(self, runtime: ChatRuntime) -> None:
        async with runtime.serve(recover=self.parent_fd is None):
            if self.max_processes == 1 and self.parent_fd is None:
                await self._consume(runtime, supervised=False)
            else:
                await self._supervise(runtime)

    async def _consume(
        self, runtime: ChatRuntime, *, supervised: bool
    ) -> None:
        await app.run_worker_async(
            queues=["chat"],
            concurrency=self.concurrency,
            additional_context={"runtime": runtime},
            install_signal_handlers=not supervised,
            worker_middleware=[self._track_job] if supervised else [],
        )

    async def _supervise(self, runtime: ChatRuntime) -> None:
        loop = asyncio.get_running_loop()
        signals = (signal.SIGINT, signal.SIGTERM)
        for sig in signals:
            loop.add_signal_handler(sig, self._stop.set)
        try:
            async with asyncio.TaskGroup() as tasks:
                if self.parent_fd is None:
                    control = tasks.create_task(self._scale())
                else:
                    reader, self._parent = await asyncio.open_connection(
                        sock=socket.socket(fileno=self.parent_fd)
                    )
                    # A child still loading Django when its parent exits
                    # must not claim a job on a closed control channel.
                    try:
                        self._parent.write(runtime.worker_id.bytes)
                        if not await reader.read(1):
                            return
                    except ConnectionError:
                        return
                    self._report_capacity()
                    control = tasks.create_task(self._wait_for_parent(reader))
                queue = tasks.create_task(
                    self._consume(runtime, supervised=True)
                )
                for task in (control, queue):
                    task.add_done_callback(lambda _: self._stop.set())
                await self._stop.wait()
                # Procrastinate stops fetching on cancellation and waits for
                # claimed jobs. Keep the listener alive until it has drained.
                control.cancel()
                queue.cancel()
        finally:
            if self._parent is not None:
                self._parent.close()
            for sig in signals:
                loop.remove_signal_handler(sig)

    def _saturated(self) -> bool:
        return (
            self._active >= self.concurrency
            and len(self._child_full) + 1 < self.max_processes
            and all(self._child_full.values())
            and not self._stop.is_set()
        )

    async def _scale(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            while not self._stop.is_set():
                self._changed.clear()
                if not self._saturated():
                    await self._changed.wait()
                    continue
                if self._backoff:
                    await asyncio.sleep(self._backoff)
                    if not self._saturated():
                        continue
                try:
                    # A thread might free up during the database round trip.
                    if await _has_waiting_chat() and self._saturated():
                        await self._start(tasks)
                        continue
                    self._backoff = 0
                except Exception as error:
                    self._retry_later()
                    lp_logger(
                        source="worker",
                        type=error,
                        msg="Chat worker scale-up failed",
                    )
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), POLL_SECONDS)

    async def _start(self, tasks: asyncio.TaskGroup) -> None:
        local, remote = socket.socketpair()
        try:
            with remote:
                # Pass the resolved limits so inherited environment values
                # cannot override the command line. Only the parent scales.
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "litigant_portal.manage",
                    "chat_worker",
                    "--concurrency",
                    str(self.concurrency),
                    "--max-processes",
                    "1",
                    "--idle-seconds",
                    str(self.idle_seconds),
                    "--parent-fd",
                    str(remote.fileno()),
                    pass_fds=(remote.fileno(),),
                )
        except BaseException:
            local.close()
            raise
        # Reserve the capacity while Django loads. Do not start another
        # process until this one has actually filled its slots.
        self._child_full[process] = False
        tasks.create_task(self._watch(process, local))
        lp_logger(
            source="worker", type=EVENTS.info, msg="Starting extra chat worker"
        )

    async def _read_capacity(
        self, process: asyncio.subprocess.Process, reader: asyncio.StreamReader
    ) -> None:
        timeout = None
        while True:
            try:
                async with asyncio.timeout(timeout):
                    state = await reader.readline()
            except TimeoutError:
                lp_logger(
                    source="worker",
                    type=EVENTS.info,
                    msg="Retiring idle chat worker",
                )
                return
            if not state:
                return
            self._child_full[process] = state == b"full\n"
            self._changed.set()
            timeout = self.idle_seconds if state == b"idle\n" else None

    async def _watch(
        self, process: asyncio.subprocess.Process, channel: socket.socket
    ) -> None:
        path = None
        try:
            reader, writer = await asyncio.open_connection(sock=channel)
            with closing(writer):
                async with asyncio.timeout(STARTUP_SECONDS):
                    worker_id = UUID(bytes=await reader.readexactly(16))
                path = socket_path(worker_id)
                self._backoff = 0
                writer.write(b"+")
                await self._read_capacity(process, reader)
        except (OSError, EOFError, TimeoutError) as error:
            lp_logger(
                source="worker",
                type=error,
                msg="Chat worker control channel failed",
            )
        finally:
            self._child_full[process] = False
            # Before the handshake the child cannot have claimed any work.
            if path is None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
            code = await process.wait()
            del self._child_full[process]
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError as error:
                    lp_logger(
                        source="worker",
                        type=error,
                        msg="Chat worker socket cleanup failed",
                    )
            if code and not self._stop.is_set():
                self._retry_later()
                lp_logger(
                    source="worker",
                    type=EVENTS.warning,
                    msg="Extra chat worker exited unexpectedly",
                )
            self._changed.set()
