import json
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache

from litigant_portal.agents.assistant import LitigantAssistant
from litigant_portal.agents.base import TurnTimeContext
from litigant_portal.app.cache import SITE_CACHE_KEY
from litigant_portal.app.models import (
    ChatThread,
    Site,
    Topic,
    TopicFlow,
    TopicFlowDeadline,
    TopicFlowInterviewPage,
    TopicFlowInterviewVariable,
    TopicFlowSection,
    UserIdentity,
    Variable,
)
from litigant_portal.app.services import chat_engine
from litigant_portal.state.services import variable_answer_set


@pytest.fixture
def chat_flow(db, client):
    gate = Variable.objects.create(name="has_record", data_type="boolean")
    started = Variable.objects.create(
        name="started_on", data_type="date", required=True
    )
    when = {"variable": gate.name, "value": True}
    flow = TopicFlow.objects.create(
        topic=Topic.objects.create(court="test", slug="test", title="Test"),
        slug="standard",
        name="Test flow",
        enabled=True,
    )
    for order, (title, variable, condition) in enumerate(
        [
            ("Your situation", gate, None),
            ("Record details", started, when),
        ]
    ):
        page = TopicFlowInterviewPage.objects.create(
            flow=flow, title=title, when=condition, order=order
        )
        TopicFlowInterviewVariable.objects.create(page=page, variable=variable)
    TopicFlowSection.objects.create(
        flow=flow,
        key="record",
        heading="Record guidance",
        content="Conditional instructions.",
        when=when,
    )
    TopicFlowDeadline.objects.create(
        flow=flow,
        key="due",
        label="Due",
        offset_from=started,
        offset_days=10,
        when=when,
    )
    user = get_user_model().objects.create_user(username="state-chat")
    client.force_login(user)
    identity = UserIdentity.objects.create(user=user)
    thread = ChatThread.objects.create(
        identity=identity, state={"active_topic_flow": "test/standard"}
    )

    def store_answers(gate_value, *, reviewed=False):
        for variable, value in ((gate, gate_value), (started, "2026-11-25")):
            variable_answer_set(
                identity=identity,
                variable=variable,
                value=value,
                reviewed=reviewed,
            )

    return thread, gate, started, store_answers


@pytest.mark.postgres
def test_chat_uses_its_limit_and_preserves_it_when_privacy_adds_candidates(
    chat_flow,
):
    thread, _gate, started, store_answers = chat_flow
    cache.set(
        SITE_CACHE_KEY,
        Site(chat_projection_limit=3, guided_projection_limit=1),
    )
    store_answers(True, reviewed=True)
    prompt = LitigantAssistant().generate_identity_prompt(thread_id=thread.id)
    assert prompt is not None
    progress = json.loads(prompt.text.split("## Current flow progress\n")[1])
    assert [c["component_id"] for c in progress["candidates"]] == [
        "record",
        "calendar",
    ]
    # Saving the audit snapshot must use this turn's limit even if an admin
    # changed it after the model inputs were built.
    cache.set(SITE_CACHE_KEY, Site(chat_projection_limit=1))
    Variable.objects.filter(pk=started.pk).update(is_private=True)
    stored = prompt.for_storage()
    progress = json.loads(
        stored["text"].split("## Current flow progress\n")[1]
    )
    assert [c["component_id"] for c in progress["candidates"]] == [
        "record",
        "interview-2",
        "calendar",
    ]


@pytest.mark.postgres
def test_chat_projection_refreshes_applicability_and_masks_private_dates(
    chat_flow,
):
    thread, gate, started, store_answers = chat_flow
    agent = LitigantAssistant()
    timing = TurnTimeContext(
        datetime(2026, 11, 26, 1, tzinfo=UTC),
        None,
        ZoneInfo("America/Los_Angeles"),
    )
    store_answers(True)
    prompt = agent.generate_identity_prompt(
        thread_id=thread.id, time_context=timing
    )
    assert prompt is not None
    assert "Conditional instructions." in prompt.text
    assert "2026-12-05" in prompt.text
    progress = json.loads(prompt.text.split("## Current flow progress\n")[1])
    assert progress["as_of"] == "2026-11-25"
    Variable.objects.filter(pk=started.pk).update(is_private=True)
    stored = prompt.for_storage()
    assert "2026-12-05" not in stored["text"]
    assert 'value: "2026-11-25"' not in stored["text"]
    assert started.name not in stored["values"]
    store_answers(False)
    refreshed = agent.generate_identity_prompt(
        thread_id=thread.id, time_context=timing
    )
    assert refreshed is not None
    assert "Conditional instructions." not in refreshed.text
    assert "Record details" not in refreshed.text
    assert started.name not in refreshed.values
    Variable.objects.filter(pk=gate.pk).update(is_private=True)
    Variable.objects.filter(pk=started.pk).update(is_private=False)
    assert prompt.for_storage() == refreshed.for_storage()
    assert "Conditional instructions." not in prompt.for_storage()["text"]
    assert started.name not in prompt.for_storage()["values"]


@pytest.mark.postgres
@pytest.mark.parametrize(
    "owned", [True, False], ids=["owned", "other-identity"]
)
def test_briefcase_uses_only_the_owned_threads_applicable_facts(
    chat_flow, client, owned
):
    thread, gate, _started, store_answers = chat_flow
    store_answers(False)
    if not owned:
        thread.identity = UserIdentity.objects.create(
            session_key="other-identity"
        )
        thread.save(update_fields=["identity"])
    response = client.get("/chat/briefcase/", {"thread_id": str(thread.pk)})
    assert response.status_code == (200 if owned else 404)
    if owned:
        assert [
            answer.variable.name
            for group in response.context["briefcase_groups"]
            for answer in group["answers"]
        ] == [gate.name]


def test_outgoing_flow_history_is_replaced_without_changing_stored_history(
    monkeypatch,
):
    history = [
        {
            "role": "tool",
            "name": "LoadTopicFlow",
            "tool_call_id": "loaded",
            "content": "Old instructions [source:test/standard/old]",
        },
        {
            "role": "tool",
            "name": "LoadTopicFlow",
            "tool_call_id": "failed",
            "content": "Error: no such flow",
        },
        {"role": "user", "content": "Help."},
    ]
    original = deepcopy(history)
    outgoing = LitigantAssistant().history_for_model(history)
    assert "Old instructions" not in outgoing[0]["content"]
    assert outgoing[0]["tool_call_id"] == "loaded"
    assert outgoing[1:] == history[1:]
    assert history == original
    monkeypatch.setattr(
        chat_engine, "user_upload_llm_parts", Mock(return_value={})
    )
    messages = chat_engine._messages_for_llm(
        "Current guidance [source:test/standard/current]",
        outgoing,
        attachment_cache={},
        capabilities=frozenset(),
    )
    assert chat_engine._supplied_citation_ids(
        messages[0]["content"], messages[1:]
    ) == {"test/standard/current"}
