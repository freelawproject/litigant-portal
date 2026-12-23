import asyncio
from uuid import UUID

from asgiref.sync import sync_to_async
from asgiref.typing import (
    ASGIReceiveCallable,
    ASGISendCallable,
    WebSocketScope,
)
from django.core.exceptions import DisallowedHost
from django.db import DatabaseError, connections
from websockets.asyncio.client import ClientConnection, unix_connect
from websockets.exceptions import WebSocketException

from litigant_portal.app.chat_socket import socket_identity
from litigant_portal.lp_logger import lp_logger
from litigant_portal.workers import interface as workers
from litigant_portal.workers.models import ChatTurn
from litigant_portal.workers.runtime import socket_path, worker_host

SEND_TIMEOUT_SECONDS = 5


@sync_to_async(thread_sensitive=False)
def _authorized_turn(
    scope: WebSocketScope, turn_id: UUID, *, stop: bool = False
) -> ChatTurn | None:
    try:
        identity = socket_identity(scope)
        if identity is None:
            return None
        if stop:
            return workers.chat_turn_stop(
                identity_id=identity.pk, turn_id=turn_id
            )
        return workers.chat_turn_get(identity_id=identity.pk, turn_id=turn_id)
    finally:
        # No Django request_finished signal on this path.
        connections.close_all()


async def _relay(
    upstream: ClientConnection,
    receive: ASGIReceiveCallable,
    send: ASGISendCallable,
) -> None:
    async def controls() -> None:
        while True:
            message = await receive()
            if message["type"] == "websocket.disconnect":
                return
            if (
                message["type"] != "websocket.receive"
                or message["text"] != "stop"
            ):
                raise ValueError("Invalid chat control")
            await upstream.send("stop")

    async def stream() -> None:
        async for text in upstream:
            if not isinstance(text, str):
                raise ValueError("Expected chat text")
            async with asyncio.timeout(SEND_TIMEOUT_SECONDS):
                await send(
                    {"type": "websocket.send", "text": text, "bytes": None}
                )

    tasks = {asyncio.create_task(controls()), asyncio.create_task(stream())}
    try:
        done, _ = await asyncio.wait(
            tasks, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def chat_socket(
    scope: WebSocketScope,
    receive: ASGIReceiveCallable,
    send: ASGISendCallable,
) -> None:
    if (await receive())["type"] != "websocket.connect":
        return
    code = 1008
    try:
        turn_id = UUID(scope["path"].removeprefix("/ws/chat/"))
        if scope["path"] != f"/ws/chat/{turn_id}" or scope["query_string"]:
            return
        turn = await _authorized_turn(scope, turn_id)
        if turn is None or turn.status not in (
            workers.ChatTurnStatus.QUEUED,
            workers.ChatTurnStatus.RUNNING,
        ):
            return

        await send(
            {"type": "websocket.accept", "subprotocol": None, "headers": []}
        )
        # Check quickly for an idle worker, then back off while queued.
        delay = 0.1
        while turn.status == workers.ChatTurnStatus.QUEUED:
            try:
                event = await asyncio.wait_for(receive(), delay)
            except TimeoutError:
                delay = min(1, delay * 2)
                turn = await _authorized_turn(scope, turn_id)
                if turn is None:
                    return
                continue
            # Before attachment there is no upstream socket for Stop.
            if event["type"] != "websocket.receive" or event["text"] != "stop":
                return
            stopped = await _authorized_turn(scope, turn_id, stop=True)
            if stopped is not None:
                code = 1000
            return

        # Closing without a terminal event lets the browser follow the same
        # turn over HTTP and load the saved reply.
        if (
            turn.status != workers.ChatTurnStatus.RUNNING
            or turn.worker_host != worker_host()
        ):
            code = 1000
            return
        if turn.worker_id is None:
            return

        async with unix_connect(
            socket_path(turn.worker_id),
            uri=f"ws://localhost{scope['path']}",
            compression=None,
            close_timeout=1,
        ) as upstream:
            await _relay(upstream, receive, send)
            code = 1000
    except (DisallowedHost, ValueError, ChatTurn.DoesNotExist):
        pass
    except (workers.StopConflict, workers.QueueUnavailable):
        code = 1011
    except (OSError, DatabaseError, WebSocketException) as error:
        code = 1011
        lp_logger(type=error, msg="Chat stream unavailable")
    finally:
        await send({"type": "websocket.close", "code": code, "reason": ""})
