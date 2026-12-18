import json
import time
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, Response, WebSocket

TURNS_PATH = "/api/agents/assistant/turns/"
STREAM_TIMEOUT_SECONDS = 120
# The portal caches a failed Bedrock catalog discovery for 60 seconds.
DISCOVERY_FAILURE_CACHE_SECONDS = 60


@pytest.mark.flaky(reruns=1, reruns_delay=DISCOVERY_FAILURE_CACHE_SECONDS + 5)
def test_chat_streams_reply(page: Page) -> None:
    events: dict[str, list[str]] = {}

    def observe(socket: WebSocket) -> None:
        path = urlsplit(socket.url).path
        if path.startswith("/ws/chat/"):
            types = events.setdefault(path, [])
            socket.on(
                "framereceived",
                lambda data: types.append(json.loads(data)["type"]),
            )

    # Listen before navigation so even a fast opening cannot outrun us.
    page.on("websocket", observe)
    with page.expect_response(is_submission) as opening:
        page.goto("/chat/")
    check_reply(page, opening.value, events)

    page.get_by_role("textbox", name="Type your message...").fill("Hello")
    with page.expect_response(is_submission) as message:
        page.get_by_role("button", name="Send", exact=True).click()
    check_reply(page, message.value, events)


def is_submission(response: Response) -> bool:
    return (
        response.request.method == "POST"
        and urlsplit(response.url).path == TURNS_PATH
    )


def check_reply(
    page: Page, receipt: Response, events: dict[str, list[str]]
) -> None:
    assert receipt.status == 202
    path = "/ws/chat/" + receipt.json()["turn_id"]
    deadline = time.monotonic() + STREAM_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        types = events.get(path, [])
        assert "error" not in types, types
        if "done" in types:
            assert "content_delta" in types, types
            return
        page.wait_for_timeout(250)
    pytest.fail(f"Chat stream did not finish. Received {events.get(path, [])}")
