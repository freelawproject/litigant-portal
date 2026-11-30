"""The human confirmation endpoint: POST /facts/confirm/ -> reviewed=True.

Only a person, through this session-authenticated page endpoint, may mark
an answer reviewed; no agent tool can (see test_assistant_tools_cannot_confirm).
The routing tests are DB-free; the rest need postgres because they read and
write VariableAnswer rows.
"""

import pytest
from django.test import Client
from django.urls import resolve, reverse
from django.utils import timezone

from litigant_portal.app.models import UserIdentity
from litigant_portal.app.views import topic_flow as topic_flow_views
from litigant_portal.state.models import (
    Topic,
    TopicFlow,
    TopicFlowInterviewPage,
    TopicFlowInterviewVariable,
    Variable,
    VariableAnswer,
    VariableDataType,
)
from litigant_portal.state.services import variable_answer_set

URL = "/facts/confirm/"
FLOW = {"court": "test-court", "topic": "name-change", "role": "standard"}


@pytest.fixture
def flow(db, settings):
    settings.CORPUS_COURT = None
    topic = Topic.objects.create(
        court=FLOW["court"], slug=FLOW["topic"], title="Name change"
    )
    flow = TopicFlow.objects.create(
        topic=topic, slug=FLOW["role"], name="Standard", enabled=True
    )
    for order, name in enumerate(("first_name", "county")):
        variable = Variable.objects.create(name=name)
        page = TopicFlowInterviewPage.objects.create(
            flow=flow, title=name, order=order
        )
        TopicFlowInterviewVariable.objects.create(page=page, variable=variable)
    Variable.objects.create(
        name="old_field", data_type=VariableDataType.TEXT, in_schema=False
    )
    return flow


def _identity(client):
    identity, _ = UserIdentity.objects.get_or_create(
        user=None, session_key=client.session.session_key
    )
    return identity


def _store(client, name, value, reviewed=False):
    variable_answer_set(
        identity=_identity(client),
        variable=Variable.objects.get(name=name),
        value=value,
        reviewed=reviewed,
    )


def _reviewed(client, name):
    return VariableAnswer.objects.get(
        identity=_identity(client), variable__name=name
    ).reviewed


def _session_client(**kwargs):
    client = Client(**kwargs)
    client.session.save()
    return client


def _post(client, names, as_of=None, flow_context=None):
    # As the card posts: its flow, names, and when it read them.
    as_of = (as_of or timezone.now()).isoformat()
    return client.post(
        URL,
        {
            "names": names,
            "as_of": as_of,
            **(FLOW if flow_context is None else flow_context),
        },
    )


# --- routing (DB-free) ------------------------------------------------------


def test_confirm_url_resolves_to_the_confirm_view():
    assert resolve(URL).func is topic_flow_views.topic_flow_confirm


def test_confirm_url_is_a_page_route_not_an_agent_route():
    assert reverse("pages:topic_flow_confirm") == URL


# --- behavior (needs DB) ----------------------------------------------------


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_visitor_confirms_their_own_answers(flow):
    client = _session_client()
    _store(client, "first_name", "Sandra")
    _store(client, "county", "Cass")
    response = _post(client, ["first_name", "county"])
    assert response.status_code == 200
    assert response.json() == {"confirmed": 2, "pending": []}
    assert _reviewed(client, "first_name") is True
    assert _reviewed(client, "county") is True


@pytest.mark.postgres
@pytest.mark.django_db
def test_only_the_named_answers_are_confirmed(flow):
    client = _session_client()
    _store(client, "first_name", "Sandra")
    _store(client, "county", "Cass")
    _post(client, ["county"])
    assert _reviewed(client, "first_name") is False
    assert _reviewed(client, "county") is True


@pytest.mark.postgres
@pytest.mark.django_db
def test_named_answers_outside_the_cards_flow_stay_unconfirmed(flow):
    Variable.objects.create(name="rent")
    client = _session_client()
    _store(client, "rent", "900")
    _store(client, "county", "Cass")
    response = _post(client, ["county", "rent"])
    assert response.json() == {"confirmed": 1, "pending": ["rent"]}
    assert _reviewed(client, "rent") is False
    assert _reviewed(client, "county") is True


@pytest.mark.postgres
@pytest.mark.django_db
def test_an_answer_changed_after_the_card_was_shown_is_not_confirmed(
    flow,
):
    # The card showed "Cass"; the assistant then re-saved "Burleigh". The
    # click confirms what the person saw, never the newer value.
    client = _session_client()
    _store(client, "first_name", "Sandra")
    _store(client, "county", "Cass")
    shown_at = timezone.now()
    _store(client, "county", "Burleigh")
    response = _post(client, ["first_name", "county"], as_of=shown_at)
    assert response.json() == {"confirmed": 1, "pending": ["county"]}
    assert _reviewed(client, "first_name") is True
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize("gate", ["fact", "page"])
def test_a_now_hidden_answer_keeps_its_old_card_from_claiming_confirmation(
    flow, gate
):
    condition = {"variable": "first_name", "value": "Sandra"}
    if gate == "fact":
        Variable.objects.filter(name="county").update(asked_when=condition)
    else:
        flow.interview_pages.filter(title="county").update(when=condition)
    client = _session_client()
    _store(client, "first_name", "Sandra")
    _store(client, "county", "Cass")
    shown_at = timezone.now()
    _store(client, "first_name", "Jane")
    response = _post(client, ["county"], as_of=shown_at)
    assert response.json() == {"confirmed": 0, "pending": ["county"]}
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "invalid", ["missing", "unknown", "disabled", "other-court"]
)
def test_an_unavailable_flow_requires_a_fresh_review(flow, settings, invalid):
    client = _session_client()
    _store(client, "county", "Cass")
    context = dict(FLOW)
    if invalid == "missing":
        context = {}
    elif invalid == "unknown":
        context["role"] = "missing"
    elif invalid == "disabled":
        flow.enabled = False
        flow.save(update_fields=["enabled"])
    else:
        settings.CORPUS_COURT = "another-court"
    response = _post(client, ["county"], flow_context=context)
    assert response.status_code == 409
    assert "review" in response.json()["error"]
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_visitor_without_a_session_is_forbidden_and_mints_no_identity(
    flow,
):
    response = _post(Client(), ["county"])
    assert response.status_code == 403
    assert UserIdentity.objects.count() == 0


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "names",
    [None, [], ""],
    ids=["no-names", "empty-list", "blank-name"],
)
def test_a_body_without_names_is_rejected_and_writes_nothing(flow, names):
    client = _session_client()
    _store(client, "county", "Cass")
    body = {"as_of": timezone.now().isoformat(), **FLOW}
    if names is not None:
        body["names"] = names
    response = client.post(URL, body)
    assert response.status_code == 400
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "as_of",
    [
        None,
        "",
        "yesterday",
        "2026-09-29T12:00:00",
        "2026-02-30T12:00:00Z",
        "9999-01-01T00:00:00Z",
    ],
    ids=["missing", "blank", "not-a-date", "naive", "invalid-date", "future"],
)
def test_a_body_without_a_usable_as_of_is_rejected_and_writes_nothing(
    flow, as_of
):
    client = _session_client()
    _store(client, "county", "Cass")
    body = {"names": ["county"], **FLOW}
    if as_of is not None:
        body["as_of"] = as_of
    response = client.post(URL, body)
    assert response.status_code == 400
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_json_body_is_treated_as_having_no_names(flow):
    client = _session_client()
    _store(client, "county", "Cass")
    response = client.post(
        URL, '{"names": ["county"]}', content_type="application/json"
    )
    assert response.status_code == 400
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
def test_an_unanswered_name_confirms_nothing_without_error(flow):
    client = _session_client()
    response = _post(client, ["county", "no_such_variable"])
    assert response.status_code == 200
    assert response.json() == {"confirmed": 0, "pending": []}


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_cleared_answer_cannot_be_confirmed(flow):
    client = _session_client()
    _store(client, "county", "Cass")
    _store(client, "county", None)
    assert _post(client, ["county"]).json() == {"confirmed": 0, "pending": []}
    assert _reviewed(client, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
def test_an_out_of_schema_answer_cannot_be_confirmed(flow):
    client = _session_client()
    _store(client, "old_field", "kept for migration")
    assert _post(client, ["old_field"]).json() == {
        "confirmed": 0,
        "pending": [],
    }
    assert _reviewed(client, "old_field") is False


@pytest.mark.postgres
@pytest.mark.django_db
def test_another_visitors_answers_are_untouched(flow):
    other = _session_client()
    _store(other, "county", "Burleigh")
    client = _session_client()
    _store(client, "county", "Cass")
    assert _post(client, ["county"]).json() == {"confirmed": 1, "pending": []}
    assert _reviewed(other, "county") is False


@pytest.mark.postgres
@pytest.mark.django_db
def test_confirming_twice_is_idempotent(flow):
    client = _session_client()
    _store(client, "county", "Cass")
    _post(client, ["county"])
    # Zero confirmed but nothing pending: the card treats this as done.
    assert _post(client, ["county"]).json() == {"confirmed": 0, "pending": []}
    assert _reviewed(client, "county") is True


@pytest.mark.postgres
@pytest.mark.django_db
def test_get_is_rejected(flow):
    assert _session_client().get(URL).status_code == 405


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_post_without_the_csrf_token_is_rejected_and_writes_nothing(
    flow,
):
    client = _session_client(enforce_csrf_checks=True)
    _store(client, "county", "Cass")
    response = _post(client, ["county"])
    assert response.status_code == 403
    assert _reviewed(client, "county") is False
