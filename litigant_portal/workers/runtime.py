import asyncio
import json
import socket
from collections.abc import Coroutine, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from procrastinate.contrib.django import app
from websockets.asyncio.server import ServerConnection, unix_serve
from websockets.exceptions import ConnectionClosed

from litigant_portal.workers.types import ChatEventType, ChatFlow

# The proxy checks for a route while the turn is queued. Don't keep a
# worker thread waiting indefinitely if the browser has already gone away.
ATTACH_SECONDS = 2
SOCKET_DIR = Path.home() / ".lp-chat"


@cache
def worker_host() -> str:
    return socket.gethostbyname(socket.gethostname())


def socket_path(worker_id: UUID) -> Path:
    return SOCKET_DIR / f"{worker_id}.sock"


class ChatRuntime:
    """
    One registry per process. Only the listener loop touches the registry,
    sockets and drafts. Procrastinate calls register and publish from threads.
    """

    def __init__(self) -> None:
        self.worker_id = uuid4()
        self.loop = asyncio.get_running_loop()
        self.flows: dict[UUID, ChatFlow] = {}

    def _on_loop(self, operation: Coroutine[Any, Any, None]) -> None:
        asyncio.run_coroutine_threadsafe(operation, self.loop).result()

    @contextmanager
    def register(self, turn_id: UUID) -> Iterator[ChatFlow]:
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
        except (ConnectionClosed, TimeoutError):
            flow.socket = None
            client.transport.abort()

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

    async def run(self, concurrency: int) -> None:
        SOCKET_DIR.mkdir(mode=0o700, exist_ok=True)
        path = socket_path(self.worker_id)
        try:
            async with (
                unix_serve(
                    self.attach, path, compression=None, close_timeout=1
                ),
                app.open_async(),
            ):
                await app.run_worker_async(
                    queues=["chat"],
                    concurrency=concurrency,
                    additional_context={"runtime": self},
                )
        finally:
            path.unlink(missing_ok=True)
