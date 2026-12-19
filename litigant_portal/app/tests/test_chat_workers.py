"""
Exercise the HTTP contract and drain the real Postgres queue without a
running daemon. Model responses are synthetic.
"""

import asyncio
from threading import Event
from time import time
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from asgiref.testing import ApplicationCommunicator
from django.db import connection
from django.test import Client
from procrastinate.contrib.django import app
from procrastinate.contrib.django.django_connector import DjangoConnector
from procrastinate.contrib.django.models import ProcrastinateJob
from procrastinate.exceptions import ProcrastinateException
from procrastinate.jobs import Status

from litigant_portal.agents.assistant import LitigantAssistant
from litigant_portal.agents.bedrock import ResolvedBedrockModel
from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    ChatTurn,
    Topic,
    TopicFlow,
    TopicFlowSection,
)
from litigant_portal.app.selectors.chat_engine import chat_thread_export_data
from litigant_portal.app.services import chat, chat_engine
from litigant_portal.app.session import LAST_ACTIVITY_KEY
from litigant_portal.app.tests.test_prompt_artifacts import _chunk
from litigant_portal.workers import runtime, scaling, tasks
from litigant_portal.workers.sockets import chat_socket
from litigant_portal.workers.types import (
    ChatEventType,
    ChatFlow,
    ChatTurnStatus,
)

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]
BASE = "/api/agents/assistant/"
TURNS = BASE + "turns/"


def submit(client, **fields):
    response = client.post(TURNS, {"submission_id": uuid4(), **fields})
    assert response.status_code == 202
    return response.json()


@pytest.mark.django_db(transaction=True)
def test_scaling_ignores_follow_ups_locked_by_a_running_turn(client):
    first = submit(client, message="First")
    submit(client, message="Next", thread_id=first["thread_id"])
    submit(client, message="Independent")

    async def check_demand():
        with app.replace_connector(DjangoConnector().get_worker_connector()):
            async with app.open_async():
                worker_id = await app.job_manager.register_worker()
                try:
                    # One independent chat is runnable after the first claim.
                    await app.job_manager.fetch_job(["chat"], worker_id)
                    assert await scaling._has_waiting_chat()
                    await app.job_manager.fetch_job(["chat"], worker_id)
                    assert not await scaling._has_waiting_chat()
                finally:
                    await app.job_manager.unregister_worker(worker_id)

    asyncio.run(check_demand())


def test_retry_reuses_the_original_thread_message_and_job(client):
    fields = {"message": "Help", "submission_id": uuid4()}
    receipt = submit(client, **fields)
    assert submit(client, **fields) == receipt
    assert (
        client.post(TURNS, {**fields, "message": "Changed"}).status_code == 409
    )
    assert client.post(TURNS, {"message": "Missing ID"}).status_code == 400
    assert ChatThread.objects.count() == 1
    turn = ChatTurn.objects.get()
    assert ChatMessage.objects.get().turn_id == turn.id
    job = ProcrastinateJob.objects.get(pk=turn.job_id)
    assert job.args == {"turn_id": receipt["turn_id"]}
    assert job.queue_name == "chat"
    assert job.lock == f"chat:{turn.thread_id}"
    assert job.lock_mode == "ordered"


def test_enqueue_failure_rolls_back_the_entire_submission(client):
    with patch.object(
        tasks.chat,
        "configure",
        side_effect=ProcrastinateException("private detail"),
    ):
        response = client.post(
            TURNS, {"submission_id": uuid4(), "message": "Help"}
        )
    assert response.status_code == 503
    assert response.json() == {
        "error": "The assistant is temporarily unavailable."
    }
    assert not ChatThread.objects.exists()
    assert not ChatTurn.objects.exists()
    assert not ChatMessage.objects.exists()
    assert not ProcrastinateJob.objects.filter(status="todo").exists()


def test_only_the_owner_can_check_or_cancel_a_queued_turn(client):
    receipt = submit(client, intent="open")
    assert not ChatMessage.objects.exists()
    url = TURNS + receipt["turn_id"] + "/"
    other = Client()
    other.get(BASE + "threads/")
    assert other.get(url).status_code == 404
    assert other.post(url + "stop/").status_code == 404
    assert client.get(url).json() == receipt
    assert client.get(url + "stop/").status_code == 405
    for _ in range(2):
        assert client.post(url + "stop/").json()["status"] == "stopped"
    job_id = ChatTurn.objects.get().job_id
    assert ProcrastinateJob.objects.get(pk=job_id).status == "cancelled"
    assert client.get(url).json()["status"] == "stopped"


def test_incomplete_tool_calls_remain_in_audit_only(client):
    submit(client, message="Help")
    turn = ChatTurn.objects.select_related("thread").get()
    calls = [
        {
            "id": key,
            "type": "function",
            "function": {"name": "Lookup", "arguments": "{}"},
        }
        for key in ["finished", "interrupted"]
    ]
    ChatMessage.objects.create(
        turn=turn,
        thread=turn.thread,
        data={"role": "assistant", "content": "", "tool_calls": calls},
    )
    ChatMessage.objects.create(
        turn=turn,
        thread=turn.thread,
        data={
            "role": "tool",
            "name": "Lookup",
            "tool_call_id": "finished",
            "content": "Result",
        },
    )
    turn.status = ChatTurnStatus.INTERRUPTED
    turn.save()
    history = chat_engine.conversation_messages(turn.thread)
    assert history[1].data["tool_calls"] == calls[:1]
    assert history[2].data["content"] == "Result"
    items = chat_engine.chat_thread_render_items(
        thread=turn.thread, agent_class=LitigantAssistant
    )
    assert [item["kind"] for item in items] == ["user", "tool"]
    audit = chat_thread_export_data(thread=turn.thread)
    assert audit["messages"][1]["data"]["tool_calls"] == calls


def test_both_writes_require_csrf_protection():
    client = Client(enforce_csrf_checks=True)
    client.get("/chat/")
    fields = {"submission_id": uuid4(), "message": "Help"}
    assert client.post(TURNS, fields).status_code == 403
    receipt = submit(
        client, **fields, csrfmiddlewaretoken=client.cookies["csrftoken"].value
    )
    url = TURNS + receipt["turn_id"] + "/stop/"
    assert client.post(url).status_code == 403
    assert ChatTurn.objects.get().status == "queued"


@pytest.mark.django_db(transaction=True)
def test_socket_checks_access_and_disconnect_leaves_the_job_queued(
    client, settings
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 600
    receipt = submit(client, message="Help")
    turn_id = receipt["turn_id"]
    other = Client()
    other.get(BASE + "threads/")

    def socket(visitor, *, origin=b"https://testserver", extra=()):
        cookie = visitor.cookies.output(header="", sep=";").strip().encode()
        return ApplicationCommunicator(
            chat_socket,
            {
                "type": "websocket",
                "scheme": "wss",
                "path": f"/ws/chat/{turn_id}",
                "query_string": b"",
                "headers": [
                    (b"host", b"testserver"),
                    (b"origin", origin),
                    (b"cookie", cookie),
                    *extra,
                ],
            },
        )

    async def exchange(ws, control=None):
        await ws.send_input({"type": "websocket.connect"})
        if control:
            assert (await ws.receive_output())["type"] == "websocket.accept"
            await ws.send_input(control)
        closed = await ws.receive_output()
        assert closed["type"] == "websocket.close"
        await ws.wait()
        return closed["code"]

    assert asyncio.run(exchange(socket(other))) == 1008
    assert (
        asyncio.run(exchange(socket(client, origin=b"https://elsewhere.test")))
        == 1008
    )
    assert (
        asyncio.run(
            exchange(socket(client, extra=[(b"x-lp-chat-route", b"invalid")]))
        )
        == 1008
    )
    session = client.session
    session[LAST_ACTIVITY_KEY] = int(time()) - 601
    session.save()
    assert asyncio.run(exchange(socket(client))) == 1008

    last = int(time()) - 60
    session[LAST_ACTIVITY_KEY] = last
    session.save()
    asyncio.run(
        exchange(
            socket(client), {"type": "websocket.disconnect", "code": 1000}
        )
    )
    assert client.get(TURNS + turn_id + "/").json()["status"] == "queued"
    assert client.session[LAST_ACTIVITY_KEY] == last
    result = asyncio.run(
        exchange(socket(client), {"type": "websocket.receive", "text": "stop"})
    )
    assert result == 1000
    assert ChatTurn.objects.get().status == "stopped"


@pytest.fixture
def completion(monkeypatch):
    target = ResolvedBedrockModel("test-model", "us-east-1")
    monkeypatch.setattr(
        chat_engine, "site_get_model_target", lambda **kwargs: target
    )
    monkeypatch.setattr(
        chat_engine, "chat_thread_generate_description", lambda **kwargs: None
    )
    monkeypatch.setattr(
        chat_engine.litellm, "token_counter", lambda **kwargs: 1
    )
    complete = Mock(return_value=iter([_chunk(content="Welcome.")]))
    monkeypatch.setattr(chat_engine.litellm, "completion", complete)
    monkeypatch.setattr(tasks, "ATTACH_SECONDS", 0)
    monkeypatch.setattr(tasks, "worker_host", lambda: "127.0.0.1")
    return complete


async def drain_queue(*, stop_on: str | None = None) -> list[ChatEventType]:
    worker = runtime.ChatRuntime(chat.run_turn)
    events: list[ChatEventType] = []
    publish = worker.publish

    def observe(flow: ChatFlow, event: ChatEventType) -> None:
        publish(flow, event)
        events.append(event)
        if event["type"] == stop_on:
            flow.stop_requested.set()

    with (
        patch.object(worker, "publish", observe),
        app.replace_connector(DjangoConnector().get_worker_connector()),
    ):
        async with app.open_async():
            await app.run_worker_async(
                queues=["chat"],
                # wait=False exits as soon as there is no unlocked job.
                # Finish each turn before asking for the next one.
                concurrency=1,
                wait=False,
                install_signal_handlers=False,
                listen_notify=False,
                additional_context={"runtime": worker},
            )
    assert not worker.flows
    return events


@pytest.mark.django_db(transaction=True)
def test_queued_follow_up_sees_the_first_reply_in_conversation_order(
    client, completion
):
    first = submit(client, message="First")
    thread_id = first["thread_id"]
    second = submit(client, message="Second", thread_id=thread_id)
    completion.assert_not_called()
    url = BASE + f"threads/{thread_id}/"
    assert client.get(url).json()["outstanding_turns"] == [first, second]
    conflict = client.post(
        TURNS,
        {"intent": "open", "submission_id": uuid4(), "thread_id": thread_id},
    )
    assert conflict.status_code == 409

    completion.side_effect = [
        iter([_chunk(content="One")]),
        iter([_chunk(content="Two")]),
    ]

    events = asyncio.run(drain_queue())
    assert [event["type"] for event in events] == [
        "state",
        "content_delta",
        "done",
    ] * 2
    assert list(ChatTurn.objects.values_list("status", flat=True)) == [
        "completed",
        "completed",
    ]
    prompts = [call.kwargs["messages"] for call in completion.call_args_list]
    assert [m["content"] for m in prompts[0][1:]] == ["First"]
    assert [m["content"] for m in prompts[1][1:]] == ["First", "One", "Second"]
    data = client.get(url).json()
    assert data["outstanding_turns"] == []
    assert [i["content"] for i in data["items"]] == [
        "First",
        "One",
        "Second",
        "Two",
    ]


@pytest.mark.django_db(transaction=True)
def test_asgi_serves_guide_while_worker_waits_without_a_db_connection(
    client,
    async_client,
    completion,
    settings,
):
    settings.CORPUS_COURT = None
    settings.SITE_PASSWORD = ""
    flow = TopicFlow.objects.create(
        topic=Topic.objects.create(court="test", slug="test", title="Test"),
        slug="standard",
        name="Test guide",
        enabled=True,
        layout=["overview"],
    )
    TopicFlowSection.objects.create(
        flow=flow, key="overview", heading="Overview", content="Guide text"
    )
    submit(client, intent="open")
    waiting, release = Event(), Event()
    connections_at_inference = []

    def blocked(**kwargs):
        connections_at_inference.append(connection.connection)
        waiting.set()
        release.wait(timeout=10)
        waiting.clear()
        return iter([_chunk(content="Welcome.")])

    completion.side_effect = blocked

    async def run():
        task = asyncio.create_task(drain_queue())
        try:
            assert await asyncio.to_thread(waiting.wait, timeout=5)
            guide = await async_client.get("/t/test/test/standard/")
            assert guide.status_code == 200
            assert b"Guide text" in guide.content
            assert waiting.is_set()
        finally:
            release.set()
            await task

    # Keep the async client’s Django queries on the test thread so pytest
    # can close its connection when the test ends.
    async_to_sync(run)()
    assert connections_at_inference == [None]
    assert ChatMessage.objects.get().data == {
        "role": "assistant",
        "content": "Welcome.",
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("review", [False, True])
def test_stop_only_saves_text_already_visible_to_the_user(
    client, completion, monkeypatch, review
):
    submit(client, message="Help")
    if review:
        monkeypatch.setattr(
            chat, "site_get", Mock(return_value=Mock(judge_model="review"))
        )
    completion.return_value = iter(
        [_chunk(content="Partial"), _chunk(content=" draft")]
    )
    stop_on = "judging" if review else "content_delta"
    events = asyncio.run(drain_queue(stop_on=stop_on))
    turn = ChatTurn.objects.get()
    assert turn.status == "stopped"
    assert turn.worker_id is None and not turn.worker_host
    assert ProcrastinateJob.objects.get(pk=turn.job_id).status == "aborted"
    assert events[-2:] == [{"type": "stopped"}, {"type": "done"}]
    replies = ChatMessage.objects.filter(data__role="assistant")
    if review:
        assert not replies.exists()
        assert not any(e["type"] == "content_delta" for e in events)
    else:
        assert replies.get().data["content"] == "Partial"
    completion.assert_called_once()


@pytest.mark.django_db(transaction=True)
def test_failed_reply_write_cannot_commit_success(
    client, completion, monkeypatch
):
    submit(client, message="Help")
    monkeypatch.setattr(
        chat_engine,
        "chat_message_create",
        Mock(side_effect=RuntimeError("private detail")),
    )
    events = asyncio.run(drain_queue())
    turn = ChatTurn.objects.get()
    assert turn.status == "failed"
    assert turn.worker_id is None and not turn.worker_host
    assert ProcrastinateJob.objects.get(pk=turn.job_id).status == "failed"
    assert ChatMessage.objects.get().data["role"] == "user"
    assert [e["type"] for e in events] == ["state", "content_delta", "error"]
    assert "private detail" not in str(events)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("committed", [False, True])
def test_worker_loss_never_replays_a_turn(client, committed):
    submit(client, message="Help")
    turn = ChatTurn.objects.get()
    if committed:
        turn.status = ChatTurnStatus.COMPLETED
        ChatMessage.objects.create(
            thread=turn.thread,
            turn=turn,
            data={"role": "assistant", "content": "Saved"},
        )
    else:
        turn.status = ChatTurnStatus.RUNNING
        turn.worker_id = uuid4()
        turn.worker_host = "127.0.0.1"
    turn.save()

    async def lose_worker():
        with app.replace_connector(DjangoConnector().get_worker_connector()):
            async with app.open_async():
                worker_id = await app.job_manager.register_worker()
                job = await app.job_manager.fetch_job(["chat"], worker_id)
                assert job is not None and job.id is not None
                assert job.id == turn.job_id
                await app.job_manager.unregister_worker(worker_id)
                await runtime._recover_job(job.id)
                return await app.job_manager.get_job_status_async(job.id)

    result = asyncio.run(lose_worker())
    turn.refresh_from_db()
    assert result == (Status.SUCCEEDED if committed else Status.FAILED)
    assert turn.status == ("completed" if committed else "interrupted")
    assert turn.worker_id is None and not turn.worker_host
    assert ChatMessage.objects.filter(data__role="assistant").count() == int(
        committed
    )
    assert (
        ProcrastinateJob.objects.filter(args={"turn_id": str(turn.pk)}).count()
        == 1
    )
