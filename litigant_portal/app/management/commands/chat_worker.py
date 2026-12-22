import asyncio
import logging
import os
from argparse import SUPPRESS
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
from litigant_portal.workers.scaling import WorkerPool


def _library_event(record: logging.LogRecord) -> bool:
    # LP reports the lifecycle directly. Library messages can include
    # queue arguments and socket frames, so never forward the raw record.
    error = record.exc_info[1] if record.exc_info else None
    if isinstance(error, Exception):
        if getattr(record, "action", None) == "job_error":
            lp_logger(
                source="worker",
                type=error,
                msg="Chat turn failed",
                context={"status_code": getattr(error, "status_code", None)},
            )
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
        parser.add_argument(
            "--concurrency",
            type=int,
            default=os.environ.get("CHAT_WORKER_MAX_THREADS", "24"),
            help="Maximum simultaneous chat turns per worker process.",
        )
        parser.add_argument(
            "--max-processes",
            type=int,
            default=os.environ.get("CHAT_WORKER_MAX_PROCESSES", "2"),
            help="Maximum local chat processes, including the warm worker.",
        )
        parser.add_argument(
            "--idle-seconds",
            type=int,
            default=os.environ.get("CHAT_WORKER_IDLE_SECONDS", "30"),
            help="Retire extra processes after this many idle seconds.",
        )
        parser.add_argument("--parent-fd", type=int, help=SUPPRESS)

    def handle(self, *args: Any, **options: Any) -> None:
        for name in ("concurrency", "max_processes", "idle_seconds"):
            if options[name] < 1:
                raise CommandError(
                    f"--{name.replace('_', '-')} must be positive"
                )
        if options["parent_fd"] is not None and (
            options["parent_fd"] < 3 or options["max_processes"] != 1
        ):
            raise CommandError("Invalid chat worker parent configuration")
        pool = WorkerPool(
            concurrency=options["concurrency"],
            max_processes=options["max_processes"],
            idle_seconds=options["idle_seconds"],
            parent_fd=options["parent_fd"],
        )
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
                    asyncio.run(self._run(pool))
            except Exception as error:
                lp_logger(
                    source="worker", type=error, msg="Chat worker failed"
                )
                raise CommandError("Chat worker failed") from None

    async def _run(self, pool: WorkerPool) -> None:
        await pool.run(ChatRuntime(chat.run_turn))
