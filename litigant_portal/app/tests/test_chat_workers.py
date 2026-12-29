"""
Exercise the HTTP contract and drain the real Postgres queue without a
running daemon. Model responses are synthetic.
"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import time
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync
from asgiref.testing import ApplicationCommunicator
from django.core.management import call_command
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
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
from litigant_portal.app.selectors.chat_engine import (
    chat_thread_export_data,
    chat_thread_usage,
)
from litigant_portal.app.services import chat, chat_engine
from litigant_portal.app.session import LAST_ACTIVITY_KEY
from litigant_portal.app.tests.test_chat_judge import review
from litigant_portal.app.tests.test_prompt_artifacts import _chunk
from litigant_portal.workers import runtime, scaling, sockets, tasks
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


def _guide(*, enabled=True):
    return TopicFlow.objects.create(
        topic=Topic.objects.create(court="test", slug="test", title="Test"),
        slug="standard",
        name="Test guide",
        enabled=enabled,
        layout=["overview"],
    )


@pytest.mark.parametrize(
    ("path", "enabled", "active"),
    [
        ("test/standard", True, "test/standard"),
        ("test/standard", False, None),
        ("test/missing", True, None),
        ("not a path", True, None),
    ],
    ids=["enabled-flow", "disabled-flow", "unknown-flow", "malformed-path"],
)
def test_new_conversation_starts_on_the_guide_flow_it_names(
    client, path, enabled, active
):
    _guide(enabled=enabled)
    receipt = submit(client, intent="open", topic_flow=path)
    thread = ChatThread.objects.get(pk=receipt["thread_id"])
    assert thread.state.get("active_topic_flow") == active


def test_existing_conversation_ignores_a_guide_flow(client):
    _guide()
    first = submit(client, message="Help")
    submit(
        client,
        message="More",
        thread_id=first["thread_id"],
        topic_flow="test/standard",
    )
    assert ChatThread.objects.get().state == {}


@pytest.mark.parametrize("same_id_on_account", [False, True])
def test_retry_after_keeping_an_anonymous_chat(
    client, django_user_model, same_id_on_account
):
    user = django_user_model.objects.create_user(username="account")
    fields = {"message": "Help", "submission_id": uuid4()}
    if same_id_on_account:
        signed_in = Client()
        signed_in.force_login(user)
        submit(signed_in, **fields)

    receipt = submit(client, **fields)
    # The login page records the anonymous session key before login rotates it.
    client.get(reverse("account_login"))
    client.force_login(user)
    client.post(reverse("pages:anonymous_answers"), {"choice": "keep"})
    turn = ChatTurn.objects.get(pk=receipt["turn_id"])
    assert turn.thread.identity.user == user
    assert turn.submitted_by_id is None

    if same_id_on_account:
        assert client.post(TURNS, fields).status_code == 409
    else:
        assert submit(client, **fields) == receipt
    assert (
        client.post(TURNS, {**fields, "message": "Changed"}).status_code == 409
    )
    expected = 2 if same_id_on_account else 1
    assert ChatThread.objects.count() == expected
    assert ChatTurn.objects.count() == expected
    assert ChatMessage.objects.count() == expected
    assert (
        ProcrastinateJob.objects.filter(queue_name="chat").count() == expected
    )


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


@async_to_sync
async def socket_exchange(
    visitor: Client,
    turn_id: str,
    *,
    origin: bytes = b"https://testserver",
    extra: tuple[tuple[bytes, bytes], ...] = (),
    control: dict[str, str | int] | None = None,
) -> tuple[bool, int]:
    cookie = visitor.cookies.output(header="", sep=";").strip().encode()
    ws = ApplicationCommunicator(
        sockets.chat_socket,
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
    await ws.send_input({"type": "websocket.connect"})
    event = await ws.receive_output()
    accepted = event["type"] == "websocket.accept"
    if accepted:
        if control:
            await ws.send_input(control)
        event = await ws.receive_output()
    assert event["type"] == "websocket.close"
    await ws.wait()
    return accepted, event["code"]


@pytest.mark.django_db(transaction=True)
def test_socket_checks_owner_origin_and_session_expiry(client, settings):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 600
    turn_id = submit(client, message="Help")["turn_id"]
    other = Client()
    other.get(BASE + "threads/")
    assert socket_exchange(other, turn_id) == (False, 1008)
    assert socket_exchange(
        client, turn_id, origin=b"https://elsewhere.test"
    ) == (False, 1008)
    session = client.session
    session[LAST_ACTIVITY_KEY] = int(time()) - 601
    session.save()
    assert socket_exchange(client, turn_id) == (False, 1008)


@pytest.mark.django_db(transaction=True)
def test_socket_requires_current_terms_when_enabled(client, settings):
    # This session owns a queued turn from before the terms step was enabled.
    turn_id = submit(client, message="Help")["turn_id"]
    settings.DEPLOYMENT_ENV = "dev"
    disconnect: dict[str, str | int] = {
        "type": "websocket.disconnect",
        "code": 1000,
    }
    rejected = socket_exchange(client, turn_id, control=disconnect)
    assert rejected == (False, 1008)

    client.post(reverse("pages:before_you_start"))
    accepted, _ = socket_exchange(client, turn_id, control=disconnect)
    assert accepted


@pytest.mark.django_db(transaction=True)
def test_socket_requires_current_terms_when_signed_in(
    client, settings, django_user_model
):
    client.force_login(django_user_model.objects.create_user("ada"))
    turn_id = submit(client, message="Help")["turn_id"]
    settings.DEPLOYMENT_ENV = "dev"
    disconnect: dict[str, str | int] = {
        "type": "websocket.disconnect",
        "code": 1000,
    }
    rejected = socket_exchange(client, turn_id, control=disconnect)
    assert rejected == (False, 1008)

    client.post(reverse("pages:before_you_start"))
    accepted, _ = socket_exchange(client, turn_id, control=disconnect)
    assert accepted


@pytest.mark.django_db(transaction=True)
def test_socket_disconnect_preserves_queued_turn_until_stop(client, settings):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 600
    turn_id = submit(client, message="Help")["turn_id"]
    session = client.session
    last = int(time()) - 60
    session[LAST_ACTIVITY_KEY] = last
    session.save()
    accepted, _ = socket_exchange(
        client, turn_id, control={"type": "websocket.disconnect", "code": 1000}
    )
    assert accepted
    assert client.session[LAST_ACTIVITY_KEY] == last
    assert client.get(TURNS + turn_id + "/").json()["status"] == "queued"
    assert socket_exchange(
        client, turn_id, control={"type": "websocket.receive", "text": "stop"}
    ) == (True, 1000)
    assert ChatTurn.objects.get().status == "stopped"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("extra", [(), ((b"x-lp-chat-route", b"invalid"),)])
def test_remote_turn_checks_ownership_then_closes_normally(client, extra):
    turn_id = submit(client, message="Help")["turn_id"]
    worker_id = uuid4()
    ChatTurn.objects.filter(pk=turn_id).update(
        status=ChatTurnStatus.RUNNING,
        worker_host="192.0.2.2",
        worker_id=worker_id,
    )
    other = Client()
    other.get(BASE + "threads/")
    with (
        patch.object(sockets, "worker_host", return_value="192.0.2.1"),
        patch.object(sockets, "unix_connect") as connect,
    ):
        assert socket_exchange(other, turn_id, extra=extra) == (False, 1008)
        assert socket_exchange(client, turn_id, extra=extra) == (True, 1000)
    connect.assert_not_called()
    turn = ChatTurn.objects.get(pk=turn_id)
    assert turn.status == ChatTurnStatus.RUNNING
    assert turn.worker_id == worker_id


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


def drain_queue(*, stop_on: str | None = None) -> list[ChatEventType]:
    events: list[ChatEventType] = []

    async def run_once(worker: runtime.ChatRuntime) -> None:
        publish = worker.publish

        def observe(flow: ChatFlow, event: ChatEventType) -> None:
            publish(flow, event)
            events.append(event)
            if event["type"] == stop_on:
                flow.stop_requested.set()

        with patch.object(worker, "publish", observe):
            async with app.open_async():
                await app.run_worker_async(
                    queues=["chat"],
                    # wait=False exits when there is no unlocked job.
                    # Finish each turn before asking for the next one.
                    concurrency=1,
                    wait=False,
                    install_signal_handlers=False,
                    listen_notify=False,
                    additional_context={"runtime": worker},
                )
        assert not worker.flows

    # Keep the command's real queue connector and logging filters, but
    # exit when the queue empties instead of starting a long-lived pool.
    with patch.object(scaling.WorkerPool, "run", side_effect=run_once):
        call_command("chat_worker", skip_checks=True)
    return events


@pytest.mark.django_db(transaction=True)
def test_reply_locks_the_thread_before_the_turn_when_keeping_a_chat(
    client, completion, django_user_model, monkeypatch
):
    receipt = submit(client, message="Help")
    user = django_user_model.objects.create_user(username="account")
    client.get(reverse("account_login"))
    client.force_login(user)

    finishing, resume = Event(), Event()
    finish = tasks._finish

    def pause_before_turn_lock(**kwargs):
        finishing.set()
        assert resume.wait(timeout=10)
        return finish(**kwargs)

    monkeypatch.setattr(tasks, "_finish", pause_before_turn_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(drain_queue)
        try:
            assert finishing.wait(timeout=5)
            # Keep must wait for the thread. Stop can still lock the turn.
            with transaction.atomic():
                thread = ChatThread.objects.filter(pk=receipt["thread_id"])
                assert not thread.select_for_update(skip_locked=True).exists()
                ChatTurn.objects.select_for_update(nowait=True).get(
                    pk=receipt["turn_id"]
                )
        finally:
            resume.set()
        client.post(reverse("pages:anonymous_answers"), {"choice": "keep"})
        worker.result(timeout=5)

    turn = ChatTurn.objects.get(pk=receipt["turn_id"])
    assert turn.thread.identity.user == user
    assert turn.submitted_by_id is None
    assert turn.status == ChatTurnStatus.COMPLETED
    saved = client.get(BASE + f"threads/{turn.thread_id}/").json()
    assert [item["content"] for item in saved["items"]] == ["Help", "Welcome."]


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

    events = drain_queue()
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
        task = asyncio.create_task(asyncio.to_thread(drain_queue))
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
@pytest.mark.parametrize("stop_at", ["content_delta", "judging", "commit"])
def test_stop_only_saves_text_already_visible_to_the_user(
    client, completion, resolved_bedrock_model, monkeypatch, stop_at
):
    turn_id = submit(client, message="Help")["turn_id"]
    if stop_at != "content_delta":
        monkeypatch.setattr(
            chat, "site_get", Mock(return_value=Mock(judge_model="review"))
        )
    monkeypatch.setattr(
        chat_engine.litellm, "completion_cost", Mock(return_value=0.1)
    )

    def complete(*, stream, **kwargs):
        if stream:
            draft = _chunk(content=" draft")
            draft.usage = SimpleNamespace(completion_tokens=10)
            return iter([_chunk(content="Partial"), draft])
        # HTTP Stop committed while the judge was working. The queue has
        # not notified the worker, so only the final database check sees it.
        ChatTurn.objects.filter(pk=turn_id).update(
            status=ChatTurnStatus.STOPPING
        )
        return review(True)

    completion.side_effect = complete
    events = drain_queue(stop_on=None if stop_at == "commit" else stop_at)
    turn = ChatTurn.objects.get()
    assert turn.status == "stopped"
    assert turn.worker_id is None and not turn.worker_host
    assert ProcrastinateJob.objects.get(pk=turn.job_id).status == "aborted"
    assert events[-2:] == [{"type": "stopped"}, {"type": "done"}]
    replies = turn.messages.filter(data__role="assistant")
    if stop_at == "content_delta":
        assert replies.get().data["content"] == "Partial"
        completion.assert_called_once()
        return

    assert not replies.exists()
    assert not any(e["type"] == "content_delta" for e in events)
    usage = turn.messages.get(data__kind="discarded_generation")
    assert usage.meta and usage.data == {
        "role": "meta",
        "kind": "discarded_generation",
    }
    assert usage.prompt_artifact_id is None and not usage.identity_prompt
    assert usage.num_tokens == 10
    assert usage.cost == pytest.approx(0.1)
    judged = stop_at == "commit"
    assert completion.call_count == (2 if judged else 1)
    # One user token, ten generated tokens and five for a completed review.
    assert chat_thread_usage(thread=turn.thread) == {
        "total_tokens": 16 if judged else 11,
        "total_cost": pytest.approx(0.2 if judged else 0.1),
    }


def drain_failed_turn(caplog):
    with patch("litigant_portal.lp_logger._logger.handlers", [caplog.handler]):
        events = drain_queue()
    turn = ChatTurn.objects.get()
    assert turn.status == "failed"
    assert turn.worker_id is None and not turn.worker_host
    assert ProcrastinateJob.objects.get(pk=turn.job_id).status == "failed"
    assert ChatMessage.objects.get().data["role"] == "user"
    assert "private detail" not in str(events)
    (error,) = [
        record
        for record in caplog.records
        if record.name == "litigant_portal.lp_logger"
        and record.levelno >= logging.ERROR
    ]
    assert error.source == "worker"
    assert error.getMessage() == "Chat turn failed"
    assert error.exc_info is None
    assert "private detail" not in repr(vars(error))
    return events, error


@pytest.mark.django_db(transaction=True)
def test_failed_reply_write_cannot_commit_success(
    client, completion, monkeypatch, caplog
):
    submit(client, message="Help")
    monkeypatch.setattr(
        chat_engine,
        "chat_message_create",
        Mock(side_effect=ValueError("private detail")),
    )
    events, error = drain_failed_turn(caplog)
    assert [e["type"] for e in events] == ["state", "content_delta", "error"]
    assert error.event_type == "builtins.ValueError"
    assert error.context == {}


@pytest.mark.django_db(transaction=True)
def test_worker_logs_provider_status_once_without_error_text(
    client, completion, caplog
):
    class ProviderError(Exception):
        status_code = 503

    submit(client, message="Help")
    completion.side_effect = ProviderError("private detail")
    events, error = drain_failed_turn(caplog)
    assert [e["type"] for e in events] == ["state", "error"]
    assert error.context == {"status_code": 503}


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
