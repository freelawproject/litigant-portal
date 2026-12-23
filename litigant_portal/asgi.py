import os
from typing import cast

from asgiref.typing import (
    ASGI3Application,
    ASGIReceiveCallable,
    ASGISendCallable,
    Scope,
)
from django.conf import settings
from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "litigant_portal.settings")

django = get_asgi_application()

if settings.DEBUG and not settings.USE_S3:
    django = ASGIStaticFilesHandler(django)


async def application(
    scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable
) -> None:
    if scope["type"] == "websocket":
        from litigant_portal.workers.sockets import chat_socket

        await chat_socket(scope, receive, send)
    else:
        await cast(ASGI3Application, django)(scope, receive, send)
