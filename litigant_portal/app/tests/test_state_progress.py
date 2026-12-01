from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import OperationalError, connections, transaction
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from litigant_portal.app.models import (
    FlowViewState,
    Topic,
    TopicFlow,
    TopicFlowInterviewPage,
    TopicFlowInterviewVariable,
    TopicFlowSection,
    UserIdentity,
    Variable,
    VariableAnswer,
)
from litigant_portal.state import services
from litigant_portal.state.selectors import flow_state

pytestmark = pytest.mark.postgres


@pytest.fixture
def progress(db):
    identity = UserIdentity.objects.create(session_key="progress")
    flow = TopicFlow.objects.create(
        topic=Topic.objects.create(slug="progress", court="test"),
        slug="standard",
        layout=["overview", "interview", "finish"],
    )
    for key in ("overview", "finish"):
        TopicFlowSection.objects.create(flow=flow, key=key, content=key)
    page = TopicFlowInterviewPage.objects.create(flow=flow, title="Questions")
    for order, variable in enumerate(
        (
            Variable.objects.create(
                name="gate", data_type="boolean", required=True
            ),
            Variable.objects.create(name="note"),
            Variable.objects.create(
                name="detail", asked_when={"variable": "gate", "value": True}
            ),
        )
    ):
        TopicFlowInterviewVariable.objects.create(
            page=page, variable=variable, order=order
        )
    return identity, flow


def _submit(progress, component="interview-1", action="save", **kwargs):
    identity, flow = progress
    current = flow_state(identity=identity, flow=flow)
    signature = next(
        c.signature for c in current.projection.components if c.id == component
    )
    return services.topic_flow_submit(
        identity=identity,
        flow=flow,
        component_id=component,
        signature=kwargs.pop("signature", signature),
        action=action,
        **kwargs,
    )


@pytest.mark.parametrize("action", ["save", "continue"])
def test_stale_submission_cannot_write_facts_or_acknowledgments(
    progress, action
):
    result = _submit(
        progress,
        action=action,
        signature="a" * 64,
        values={"gate": False} if action == "save" else {},
    )
    assert result.status == "stale"
    assert not VariableAnswer.objects.exists()
    assert not FlowViewState.objects.exists()


def test_continue_requires_confirmed_answers_and_uses_fresh_state(progress):
    identity, flow = progress
    services.variable_answer_set_many(
        identity=identity, values={"gate": False}
    )
    blocked = _submit(progress, action="continue")
    assert blocked.status == "blocked"
    assert not FlowViewState.objects.exists()
    services.variable_answer_confirm(
        identity=identity, flow=flow, names=["gate"], as_of=timezone.now()
    )
    accepted = _submit(progress, action="continue")
    assert accepted.status == "accepted"
    assert accepted.next_component_id == "finish"
    assert not accepted.current.projection.unconfirmed


def test_save_revealing_questions_records_only_the_displayed_content(progress):
    result = _submit(progress, values={"gate": True, "note": "Saved"})
    assert result.status == "accepted"
    assert result.revealed_names == {"detail"}
    assert result.next_component_id == "interview-1"
    component = next(
        c
        for c in result.current.projection.components
        if c.id == "interview-1"
    )
    assert not component.complete
    assert result.current.state.viewed[component.id] != component.signature


def test_partial_save_keeps_errors_without_acknowledging_the_section(progress):
    result = _submit(progress, values={"gate": False}, invalid_names={"note"})
    assert result.status == "errors"
    assert result.invalid_names == {"note"}
    assert result.current.values == {"gate": False}
    assert not FlowViewState.objects.exists()


def test_save_hiding_an_invalid_answer_keeps_its_value_and_drops_its_error(
    progress,
):
    identity, _flow = progress
    services.variable_answer_set_many(
        identity=identity,
        values={"gate": True, "detail": "Retain me"},
        reviewed=True,
    )
    result = _submit(
        progress, values={"gate": False}, invalid_names={"detail"}
    )
    assert result.status == "accepted"
    assert not result.invalid_names
    assert result.current.state.facts["detail"].value == "Retain me"
    assert "detail" not in result.current.values


@pytest.mark.parametrize(
    "kwargs", [{"action": "unknown"}, {"values": {"detail": "hidden"}}]
)
def test_invalid_submissions_leave_state_unchanged(progress, kwargs):
    result = _submit(progress, **kwargs)
    assert result.status == "invalid"
    assert not VariableAnswer.objects.exists()
    assert not FlowViewState.objects.exists()


def test_an_inapplicable_component_cannot_be_acknowledged(progress):
    identity, flow = progress
    result = services.topic_flow_submit(
        identity=identity,
        flow=flow,
        component_id="missing",
        signature="a" * 64,
        action="continue",
    )
    assert result.status == "unavailable"
    assert not FlowViewState.objects.exists()


def test_navigation_wraps_and_finishes_using_shared_confirmations(progress):
    identity, flow = progress
    services.variable_answer_set_many(
        identity=identity, values={"gate": False, "note": "From chat"}
    )
    services.variable_answer_confirm(
        identity=identity,
        flow=flow,
        names=["gate", "note"],
        as_of=timezone.now(),
    )
    result = _submit(progress, component="finish", action="continue")
    assert result.next_component_id == "overview"
    assert next(
        c.complete
        for c in result.current.projection.components
        if c.id == "interview-1"
    )
    assert "interview-1" not in result.current.state.viewed
    result = _submit(progress, component="overview", action="continue")
    assert result.next_component_id is None
    assert not result.current.projection.candidates


@pytest.mark.django_db(transaction=True)
def test_submission_locks_the_identity_before_reading_eligibility(
    progress, monkeypatch
):
    identity, _flow = progress
    read_state = services.flow_state

    def try_other_writer():
        try:
            with transaction.atomic():
                UserIdentity.objects.select_for_update(nowait=True).get(
                    pk=identity.pk
                )
        except OperationalError as error:
            assert isinstance(error.__cause__, LockNotAvailable)
            return True
        finally:
            connections.close_all()
        return False

    with ThreadPoolExecutor(max_workers=1) as pool:

        def read_locked(**kwargs):
            assert pool.submit(try_other_writer).result(timeout=5)
            return read_state(**kwargs)

        monkeypatch.setattr(services, "flow_state", read_locked)
        result = _submit(progress, component="overview", action="continue")
    assert result.status == "accepted"


def test_failed_acknowledgment_rolls_back_the_answer_save(
    progress, monkeypatch
):
    def fail_save(*args, **kwargs):
        raise RuntimeError("acknowledgment failed")

    monkeypatch.setattr(FlowViewState, "save", fail_save)
    with pytest.raises(RuntimeError, match="acknowledgment failed"):
        _submit(progress, values={"gate": False})
    assert not VariableAnswer.objects.exists()
    assert not FlowViewState.objects.exists()
