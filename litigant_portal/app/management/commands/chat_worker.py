import asyncio
import logging
from contextlib import ExitStack
from typing import Any

from django.core.management.base import (
    BaseCommand,
    CommandError,
    CommandParser,
)
from procrastinate.contrib.django import app
from procrastinate.contrib.django.django_connector import DjangoConnector

from litigant_portal.app.services import chat
from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.workers.runtime import ChatRuntime


def _library_event(record: logging.LogRecord) -> bool:
    # LP reports the lifecycle directly. Library messages can include
    # queue arguments and socket frames, so never forward the raw record.
    error = record.exc_info[1] if record.exc_info else None
    if isinstance(error, Exception):
        if getattr(record, "action", None) == "job_error":
            lp_logger(source="worker", type=error, msg="Chat turn failed")
        else:
            lp_logger(source="worker", type=error, msg="Chat worker error")
    elif record.levelno >= logging.ERROR:
        lp_logger(source="worker", type=EVENTS.error, msg="Chat worker error")
    elif record.levelno >= logging.WARNING:
        lp_logger(
            source="worker", type=EVENTS.warning, msg="Chat worker warning"
        )
    return False


class Command(BaseCommand):
    help = "Run the chat queue and its private WebSocket listener."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--concurrency", type=int, default=2)

    def handle(self, *args: Any, **options: Any) -> None:
        concurrency = options["concurrency"]
        if concurrency < 1:
            raise CommandError("--concurrency must be positive")
        connector = app.connector
        if not isinstance(connector, DjangoConnector):
            raise CommandError("Chat requires the Django queue connector")
        with ExitStack() as stack:
            for name in (
                "procrastinate.worker",
                "procrastinate.worker.worker",
                "websockets.server",
            ):
                library = logging.getLogger(name)
                library.addFilter(_library_event)
                stack.callback(library.removeFilter, _library_event)
            try:
                with app.replace_connector(connector.get_worker_connector()):
                    asyncio.run(self._run(concurrency))
            except Exception as error:
                lp_logger(
                    source="worker", type=error, msg="Chat worker failed"
                )
                raise CommandError("Chat worker failed") from None

    async def _run(self, concurrency: int) -> None:
        await ChatRuntime(chat.run_turn).run(concurrency)
