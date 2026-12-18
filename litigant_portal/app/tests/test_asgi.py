import asyncio
import runpy
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.testing import ApplicationCommunicator
from django.test import AsyncRequestFactory, override_settings


@pytest.mark.parametrize(
    ("debug", "use_s3", "serve_locally"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_asgi_serves_static_files_only_in_local_debug_mode(
    debug: bool, use_s3: bool, serve_locally: bool
) -> None:
    async def get_asset() -> None:
        request = AsyncRequestFactory().get("/static/js/theme.js", secure=True)
        client = ApplicationCommunicator(application, request.scope)
        await client.send_input({"type": "http.request", "body": b""})
        await client.wait()
        if serve_locally:
            django_app.assert_not_awaited()
            assert (await client.receive_output())["status"] == 200
        else:
            django_app.assert_awaited_once()

    django_app = AsyncMock()
    with (
        override_settings(DEBUG=debug, USE_S3=use_s3),
        patch(
            "django.core.asgi.get_asgi_application", return_value=django_app
        ),
    ):
        application = runpy.run_module("litigant_portal.asgi")["application"]
        asyncio.run(get_asset())
