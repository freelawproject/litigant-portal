import asyncio
from typing import Any

from django.core.management.base import (
    BaseCommand,
    CommandError,
    CommandParser,
)
from procrastinate.contrib.django import app
from procrastinate.contrib.django.django_connector import DjangoConnector

from litigant_portal.workers.runtime import ChatRuntime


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
        with app.replace_connector(connector.get_worker_connector()):
            asyncio.run(self._run(concurrency))

    async def _run(self, concurrency: int) -> None:
        await ChatRuntime().run(concurrency)
