"""Guards that a litigant's answer values never reach the logs.

Each test saves or rejects a canary value through a normal save path and then
reads everything logged. All tests are postgres-marked.
"""

from unittest import mock

import pytest

from litigant_portal.agents.tools.record_fact import RecordFact
from litigant_portal.app.models import (
    ChatThread,
    UserIdentity,
    Variable,
    VariableAnswer,
)
from litigant_portal.app.services import corpus as services
from litigant_portal.app.services.corpus import corpus_sync
from litigant_portal.app.tests.test_topic_flow_rows_view import _corpus, _post
from litigant_portal.state.models import VariableDataType

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

CANARY = "CANARY-123-45-6789"


@pytest.fixture
def guided_page(settings, tmp_path):
    settings.CORPUS_COURT = None
    corpus = _corpus()
    for slug in corpus.forms:
        (tmp_path / f"{slug}.pdf").write_bytes(b"%PDF-stand-in")
    with (
        mock.patch.object(services, "corpus_load", return_value=corpus),
        mock.patch.object(services, "FORMS_DIR", tmp_path),
    ):
        corpus_sync()


@pytest.fixture
def thread():
    identity = UserIdentity.objects.create(session_key="canary-facts")
    return ChatThread.objects.create(
        identity=identity, thread_type="user_chat"
    )


def test_guided_page_save_keeps_a_private_answer_out_of_logs(
    client, guided_page, log_output
):
    response = _post(
        client,
        "interview-1",
        {"first_name": CANARY, "full_name": "Pat Doe"},
    )

    assert response.status_code == 302
    assert VariableAnswer.objects.get(variable__name="first_name").value == (
        CANARY
    )
    assert CANARY not in log_output()


def test_record_fact_save_keeps_a_private_answer_out_of_logs(
    thread, log_output
):
    Variable.objects.create(
        name="first_name", label="First name", is_private=True
    )

    RecordFact(facts={"first_name": CANARY})(thread_id=thread.id)

    assert VariableAnswer.objects.get(variable__name="first_name").value == (
        CANARY
    )
    assert CANARY not in log_output()


def test_record_fact_rejection_keeps_the_value_out_of_result_and_logs(
    thread, log_output
):
    Variable.objects.create(
        name="license_date",
        label="Date licensed",
        data_type=VariableDataType.DATE,
    )

    output = RecordFact(facts={"license_date": CANARY})(thread_id=thread.id)

    assert "license_date: must be an ISO date string" in output.result
    assert CANARY not in output.result
    assert not VariableAnswer.objects.exists()
    assert CANARY not in log_output()
