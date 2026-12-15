import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock
from zoneinfo import ZoneInfo

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.http import StreamingHttpResponse
from django.test import AsyncClient, Client

from litigant_portal.agents.assistant import LitigantAssistant
from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    UserIdentity,
    Variable,
)
from litigant_portal.app.selectors.chat_engine import chat_thread_list
from litigant_portal.app.services import chat_engine
from litigant_portal.app.tests.test_prompt_artifacts import _chunk
from litigant_portal.state.services import variable_answer_set

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.django_db,
    pytest.mark.usefixtures("resolved_bedrock_model"),
]


@pytest.fixture
def opening(monkeypatch):
    completion = Mock(return_value=iter([_chunk(content="Welcome.")]))
    monkeypatch.setattr(chat_engine.litellm, "completion", completion)
    monkeypatch.setattr(chat_engine.litellm, "token_counter", lambda **kw: 0)
    description = Mock(return_value="Conversation")
    monkeypatch.setattr(
        chat_engine, "chat_thread_generate_description", description
    )
    identity = UserIdentity.objects.create(session_key="opening")

    def run(thread=None):
        response = chat_engine.chat_stream(
            identity=identity,
            message="",
            intent="open",
            agent_class=LitigantAssistant,
            thread_type="user_chat",
            model="test-model",
            thread_id=str(thread.id) if thread else None,
            client_timezone=ZoneInfo("America/New_York"),
        )
        events = [
            json.loads(frame.decode().removeprefix("data: "))
            for frame in response.streaming_content
        ]
        return events

    return identity, completion, description, run


def test_greeting_then_user_reply_preserves_history_and_defers_title(opening):
    identity, completion, description, run = opening
    events = run()
    assert events[-1]["type"] == "done"
    message = ChatMessage.objects.get(thread__identity=identity)
    assert message.data == {"role": "assistant", "content": "Welcome."}
    assert "Starting a new conversation" in message.identity_prompt["text"]
    assert "Starting a new conversation" not in (
        message.prompt_artifact.system_prompt
    )
    assert message.prompt_artifact.tool_schemas == []
    args = completion.call_args.kwargs
    assert "tools" not in args
    assert "Application event" in args["messages"][-1]["content"]
    description.assert_not_called()

    thread = ChatThread.objects.get(identity=identity)
    assert not chat_thread_list(identity=identity, thread_type="user_chat")
    completion.return_value = iter([_chunk(content="How can I help?")])
    response = chat_engine.chat_stream(
        identity=identity,
        message="Help",
        thread_id=str(thread.id),
        agent_class=LitigantAssistant,
        thread_type="user_chat",
        model="test-model",
    )
    list(response.streaming_content)
    messages = completion.call_args.kwargs["messages"]
    assert messages[1]["role"] == "user"
    assert "Application event" in messages[1]["content"]
    assert messages[2] == {"role": "assistant", "content": "Welcome."}
    assert messages[-1] == {"role": "user", "content": "Help"}
    assert thread.messages.filter(data__role="user").count() == 1
    assert list(
        chat_thread_list(identity=identity, thread_type="user_chat")
    ) == [thread]
    assert "Conversation opening" not in messages[0]["content"]
    assert completion.call_args.kwargs["tools"]
    description.assert_called_once()


def test_first_user_message_starts_chat_even_if_the_model_fails(opening):
    identity, completion, _, run = opening
    run()
    thread = identity.chat_threads.get()
    completion.side_effect = RuntimeError("Unavailable")
    response = chat_engine.chat_stream(
        identity=identity,
        message="Help",
        thread_id=str(thread.id),
        agent_class=LitigantAssistant,
        thread_type="user_chat",
        model="test-model",
    )
    events = list(response.streaming_content)
    assert any(b'"type": "error"' in event for event in events)
    assert list(
        chat_thread_list(identity=identity, thread_type="user_chat")
    ) == [thread]


def test_resume_timing_uses_last_visible_message_not_internal_records(
    opening, monkeypatch
):
    identity, completion, _, run = opening
    thread = ChatThread.objects.create(identity=identity)
    now = datetime(2026, 12, 2, 18, tzinfo=UTC)
    for role, minutes, hidden, meta in (
        ("user", 60, False, False),
        ("assistant", 30, False, False),
        ("user", 20, True, False),
        ("assistant", 10, False, True),
        ("tool", 5, False, False),
    ):
        message = ChatMessage.objects.create(
            thread=thread,
            data={"role": role, "content": "Earlier message"},
            hidden=hidden,
            meta=meta,
        )
        ChatMessage.objects.filter(pk=message.pk).update(
            created_at=now - timedelta(minutes=minutes)
        )
    monkeypatch.setattr(chat_engine.timezone, "now", lambda: now)
    run(thread)
    prompt = completion.call_args.kwargs["messages"][0]["content"]
    assert "Resuming an existing conversation" in prompt
    assert "Elapsed since last conversation message: 0:30:00" in prompt
    assert "Elapsed since previous user message: 1:00:00" in prompt
    assert "2026-12-02T13:00:00-05:00" in prompt
    assert thread.messages.filter(data__role="user").count() == 2


def test_opening_rejects_unrequested_tool_execution(opening, monkeypatch):
    _, completion, _, run = opening

    completion.return_value = iter(
        [
            _chunk(
                tool_calls=[
                    SimpleNamespace(
                        index=0,
                        id="call-1",
                        function=SimpleNamespace(
                            name="RecordFact", arguments="{}"
                        ),
                    )
                ]
            )
        ]
    )
    execute = Mock()
    monkeypatch.setattr(chat_engine, "_execute_tool", execute)
    events = run()
    execute.assert_not_called()
    assert any(event["type"] == "error" for event in events)
    assert not ChatMessage.objects.exists()


def test_opening_reads_tool_history_without_enabling_tools(opening):
    identity, completion, _, run = opening
    thread = ChatThread.objects.create(identity=identity)
    call = {
        "id": "old-call",
        "type": "function",
        "function": {
            "name": "RecordFact",
            "arguments": '{"facts": {}}',
        },
    }
    assistant = ChatMessage.objects.create(
        thread=thread,
        data={"role": "assistant", "content": "", "tool_calls": [call]},
    )
    result = ChatMessage.objects.create(
        thread=thread,
        data={
            "role": "tool",
            "name": "RecordFact",
            "tool_call_id": "old-call",
            "content": "Earlier fact saved",
        },
    )
    run(thread)
    messages = completion.call_args.kwargs["messages"]
    assert messages[1]["role"] == "user"
    assert all(m["role"] != "tool" and "tool_calls" not in m for m in messages)
    assert any("Earlier fact saved" in m["content"] for m in messages)
    assistant.refresh_from_db()
    result.refresh_from_db()
    assert assistant.data["tool_calls"] == [call]
    assert result.data["role"] == "tool"


def test_resume_reads_newly_saved_answers_and_preserves_snapshot_privacy(
    opening,
):
    identity, completion, _, run = opening
    run()
    thread = ChatThread.objects.get(identity=identity)
    public = Variable.objects.create(name="county", data_type="text")
    private = Variable.objects.create(
        name="legal_name", data_type="text", is_private=True
    )
    variable_answer_set(
        identity=identity, variable=public, value="New county", reviewed=True
    )
    answer = variable_answer_set(
        identity=identity,
        variable=private,
        value="Private name",
        reviewed=True,
    )
    completion.return_value = iter([_chunk(content="Next question.")])
    run(thread)
    prompt = completion.call_args.kwargs["messages"][0]["content"]
    assert "New county" in prompt
    assert "Private name" in prompt
    stored = thread.messages.order_by("created_at").last()
    assert stored.identity_prompt["values"] == {
        "county": 'value: "New county", display_value: "New county"'
    }
    assert "Private name" not in stored.identity_prompt["text"]
    assert "New county" not in stored.prompt_artifact.system_prompt
    answer.refresh_from_db()
    assert answer.reviewed


@pytest.fixture
def opening_completion(opening, monkeypatch) -> Mock:
    _, completion, _, _ = opening
    monkeypatch.setattr(
        chat_engine,
        "site_get_model_target",
        lambda **kw: chat_engine.bedrock_model_target(model="test-model"),
    )
    return completion


def _event_type(frame: bytes) -> str:
    return json.loads(frame.removeprefix(b"data: "))["type"]


def test_wsgi_streams_thread_before_model_call(
    opening_completion: Mock,
) -> None:
    response = Client().post(
        "/api/agents/assistant/stream/", {"intent": "open"}
    )
    assert response.status_code == 200
    assert isinstance(response, StreamingHttpResponse)
    frames = iter(response)
    assert _event_type(next(frames)) == "thread"
    opening_completion.assert_not_called()
    remaining = [_event_type(frame) for frame in frames]
    assert remaining == ["state", "content_delta", "done"]
    opening_completion.assert_called_once()
    assert not ChatMessage.objects.filter(data__role="user").exists()


@pytest.mark.django_db(transaction=True)
def test_asgi_streams_thread_before_model_call(
    opening_completion: Mock, async_client: AsyncClient
) -> None:
    connections_at_inference: list[object] = []

    def complete(**kwargs: object) -> object:
        # Django connections are local to the thread running inference.
        connections_at_inference.append(connection.connection)
        return DEFAULT

    opening_completion.side_effect = complete

    async def read_stream() -> list[str]:
        response = await async_client.post(
            "/api/agents/assistant/stream/", {"intent": "open"}
        )
        assert response.status_code == 200
        assert isinstance(response, StreamingHttpResponse)
        frames = aiter(response)
        assert _event_type(await anext(frames)) == "thread"
        opening_completion.assert_not_called()
        return [_event_type(frame) async for frame in frames]

    assert async_to_sync(read_stream)() == ["state", "content_delta", "done"]
    assert connections_at_inference == [None]
    assert ChatMessage.objects.get().data["content"] == "Welcome."


def test_failed_opening_preserves_conversation_without_inventing_a_message(
    opening,
):
    identity, completion, _, run = opening
    thread = ChatThread.objects.create(identity=identity)
    earlier = ChatMessage.objects.create(
        thread=thread, data={"role": "user", "content": "Earlier question"}
    )
    completion.side_effect = RuntimeError("Unavailable")
    events = run(thread)
    assert any(event["type"] == "error" for event in events)
    assert events[-1]["type"] == "done"
    assert list(thread.messages.values_list("pk", flat=True)) == [earlier.pk]
    completion.assert_called_once()


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"intent": "unknown"},
        {"intent": "open", "message": "Unexpected text"},
        {"intent": "open", "attachment_ids": ["not-an-attachment"]},
    ],
)
def test_stream_rejects_invalid_opening_requests(data):
    assert (
        Client().post("/api/agents/assistant/stream/", data).status_code == 400
    )


@pytest.mark.parametrize("other_type", [False, True])
def test_opening_cannot_access_another_identity_or_surface(other_type):
    client = Client()
    client.get("/api/agents/assistant/threads/")
    identity = UserIdentity.objects.get(session_key=client.session.session_key)
    if not other_type:
        identity = UserIdentity.objects.create(session_key="stranger")
    thread = ChatThread.objects.create(
        identity=identity, thread_type="other" if other_type else "user_chat"
    )
    response = client.post(
        "/api/agents/assistant/stream/",
        {"intent": "open", "thread_id": str(thread.id)},
    )
    assert response.status_code == 404
    assert not ChatMessage.objects.exists()
