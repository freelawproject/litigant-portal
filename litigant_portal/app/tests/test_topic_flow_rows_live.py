"""The guided page built from rows, against the real corpus.

Postgres tests that sync ``litigant_portal/corpus/`` for real (no fake).
The first renders every enabled flow and saves one North Dakota page through
real glossary rows, so a corpus change the page cannot render fails here, in
CI, rather than on a partner's instance. The second builds the ND calendar
and contacts files (#1017). The Python-built corpus tests live in
``test_topic_flow_rows_view.py``.
"""

import re
from collections import Counter

import pytest

from litigant_portal.app.models import UserIdentity, Variable, VariableAnswer
from litigant_portal.app.selectors.corpus import corpus_load_topics
from litigant_portal.app.selectors.topic_flow import (
    topic_flow_list,
    topic_flow_url,
)
from litigant_portal.app.services.corpus import corpus_sync
from litigant_portal.app.services.topic_flow import variable_answer_set


def _expected_anchors(flow):
    """The layout with the interview block expanded to its marked pages."""
    anchors = []
    for name in flow.layout:
        if name == "interview":
            pages = flow.interview_pages.filter(on_page=True).count()
            anchors += [f"interview-{n}" for n in range(1, pages + 1)]
        else:
            anchors.append(name)
    return anchors


@pytest.mark.postgres
def test_every_live_flow_renders_with_an_anchor_per_section_key(
    client, db, settings
):
    settings.CORPUS_COURT = None
    corpus_sync(strict=True)
    flows = topic_flow_list()
    assert flows

    court_of = {topic: court for court, topic in corpus_load_topics()}
    flow_count = Counter(flow.topic.slug for flow in flows)

    for flow in flows:
        # The flow's own address: the short topic one when it is its
        # topic's only enabled flow (#1283). Built here from the corpus,
        # not by the helper under test, then checked against it.
        topic = flow.topic.slug
        url = f"/t/{court_of[topic]}/{topic}/"
        if flow_count[topic] > 1:
            url += f"{flow.slug}/"
        assert topic_flow_url(flow) == url
        response = client.get(url)
        assert response.status_code == 200, url
        anchors = re.findall(
            r'<section id="([^"]+)"', response.content.decode()
        )
        assert anchors == _expected_anchors(flow), url
        assert set(flow.sections.values_list("key", flat=True)) <= set(
            anchors
        ), url

    # Save the "The filing fee" page of the ND name change flow: one
    # boolean the packet reacts to. The anchor is not hard-coded, since page
    # order in the flow file can change. ND has one flow, so it is served
    # at its short topic address (#1283).
    url = "/t/north-dakota/adult-name-change/"
    assert "Petition for Fee Waiver" not in client.get(url).content.decode()
    response = client.post(url, {"name_change_fee_waiver_needed": "true"})
    assert response.status_code == 302
    assert response["Location"].startswith(f"{url}#interview-")
    stored = dict(
        VariableAnswer.objects.filter(reviewed=True).values_list(
            "variable__name", "value"
        )
    )
    assert stored == {"name_change_fee_waiver_needed": True}
    assert "Petition for Fee Waiver" in client.get(url).content.decode()


# --- the ND output files ----------------------------------------------------

# Downloads keep the flow in their address (#1283).
ND_FLOW = "north-dakota-adult-name-change-unified"
ND_URL = "/t/north-dakota/adult-name-change/unified/"


def _download(client, block):
    response = client.get(f"{ND_URL}download/{block}/")
    assert response.status_code == 200, block
    assert f'filename="{block}.' in response["Content-Disposition"]
    # Unfold the lines first, as a UID's length moves the fold.
    return response.content.decode().replace("\r\n ", "")


@pytest.mark.postgres
def test_nd_calendar_and_contacts_download_from_the_real_rows(client, db):
    # A single-court sync, as on the ND instance: a multi-court sync pools
    # every court's contacts into the one table the page lists.
    corpus_sync(court="north-dakota", strict=True)
    client.get(ND_URL)
    identity, _ = UserIdentity.objects.get_or_create(
        user=None, session_key=client.session.session_key
    )
    variable_answer_set(
        identity=identity,
        variable=Variable.objects.get(name="name_change_publication_date"),
        value="2026-02-01",
        reviewed=True,
    )

    calendar = _download(client, "calendar")
    assert calendar.count("BEGIN:VEVENT") == 1
    assert (
        f"UID:{ND_FLOW}-calendar-publication_wait@litigantportal.com"
        in calendar
    )
    contacts = _download(client, "contacts")
    assert contacts.count("BEGIN:VCARD") == 5
