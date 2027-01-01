"""Topic Flow entry-view tests: the guided page built from TopicFlow rows,
its downloads and the docassemble handoff.

The URL-resolution tests are DB-free. Every other test needs a database: a
small corpus is built in Python and synced through ``corpus_sync`` (patched
over ``corpus_load``, as ``test_corpus_sync.py`` does), then the test client
drives the page. The pure row-to-section functions are covered DB-free in
``test_topic_flow_rows.py``.
"""

import re
from datetime import date
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
import vobject
from django.contrib import messages
from django.contrib.auth import SESSION_KEY, get_user_model
from django.test import Client
from django.urls import Resolver404, resolve, reverse
from django.utils import timezone

from litigant_portal.app.models import (
    FlowViewState,
    TopicFlow,
    UserIdentity,
    Variable,
    VariableAnswer,
)
from litigant_portal.app.selectors.corpus import CorpusSchema
from litigant_portal.app.selectors.topic_flow import variable_answer_groups
from litigant_portal.app.services import corpus as services
from litigant_portal.app.services.corpus import corpus_sync
from litigant_portal.app.services.site import site_update
from litigant_portal.app.services.user import user_identity_ensure
from litigant_portal.app.views import topic_flow as topic_flow_views
from litigant_portal.app.views import utils as views_utils
from litigant_portal.state.docassemble import DocassembleError
from litigant_portal.state.selectors import flow_state
from litigant_portal.state.services import variable_answer_set

COURT, TOPIC, ROLE = "alpha", "pets", "standard"
URL = f"/t/{COURT}/{TOPIC}/{ROLE}/"
DOWNLOAD_URL = f"{URL}download/"
INTERVIEW_URL = f"{URL}interview/"

# The docassemble handoff, shaped like the ND flow's: one private
# variable and one plain one, renamed for the interview.
REFERENCE = "docassemble.test:data/questions/petition.yml"
PREFILL = {"full_name": "petitioner_name", "license_date": "licensed_on"}
DA_BASE = "https://da.example.gov/interview"
DA_LAUNCH = (
    f"{DA_BASE}/interview?i=docassemble.test%3Adata%2Fquestions%2Fpetition.yml"
)
DA_RESUME = "https://da.example.gov/interview/launch?c=token"

CONTACTS = [
    {
        "id": "clerk",
        "name": "Clerk of Court",
        "phone": "555-1234",
        "address": "100 Main St",
        "hours": "9-4 M-F",
    },
    {"id": "aid", "name": "Legal Aid", "email": "help@aid.example"},
]
# A second court's rows, synced alongside (CORPUS_COURT unset); the alpha
# page and its download must leave them out.
BETA_CONTACTS = [
    {"id": "beta-clerk", "name": "Beta Clerk", "phone": "555-9999"}
]
BETA_RESOURCES = [
    {"id": "beta-help", "label": "Beta Help", "url": "https://beta.example"}
]
RESOURCES = [
    {"id": "self-help", "label": "Self Help", "url": "https://help.example"},
    {
        "id": "rules",
        "label": "Rules",
        "url": "https://rules.example",
        "note": "Chapter 3.",
    },
]

LAYOUT = [
    "fees",
    "interview",
    "overview",
    "packet",
    "calendar",
    "contacts",
    "resources",
]
# The anchors the layout renders as: the interview block is one section
# per applicable question group, numbered in authored order.
ANCHORS = [
    "fees",
    "interview-1",
    "interview-2",
    "interview-3",
    "overview",
    "packet",
    "calendar",
    "contacts",
    "resources",
]


def _corpus():
    """One court with two contacts and two resources, one topic, an enabled
    flow with an authored layout and a disabled sibling, plus a second court
    with a contact and a resource of its own. ``first_name`` is private."""
    variables = {
        # Required and private, as in the real glossary.
        "first_name": {
            "name": "first_name",
            "label": "First name",
            "required": True,
            "private": True,
        },
        "full_name": {
            "name": "full_name",
            "label": "Full name",
            "help_text": "As it appears on your ID.",
            "required": True,
        },
        "pet_kind": {
            "name": "pet_kind",
            "label": "Kind of pet",
            "data_type": "choice",
            "choices": [
                {"value": "dog", "label": "Dog"},
                {"value": "cat", "label": "Cat"},
            ],
            "default": "cat",
        },
        "licensed": {
            "name": "licensed",
            "label": "Already licensed",
            "question": "Is your pet already licensed?",
            "data_type": "boolean",
        },
        "vaccinated": {
            "name": "vaccinated",
            "label": "Vaccinated",
            "data_type": "boolean",
            "asked_when": {"variable": "licensed", "value": True},
        },
        "pet_count": {
            "name": "pet_count",
            "label": "How many pets",
            "data_type": "number",
        },
        "license_date": {
            "name": "license_date",
            "label": "Date licensed",
            "data_type": "date",
        },
        "vet_name": {"name": "vet_name", "label": "Your vet"},
    }
    sections = [
        {
            "id": "overview",
            "heading": "Overview",
            "content": "Read this first.",
        },
        {"id": "fees", "heading": "Fees", "content": "Pay the fee."},
    ]
    interview = [
        {
            "id": "interview-1",
            "title": "About you",
            "variables": ["first_name", "full_name"],
        },
        {
            "id": "interview-2",
            "title": "About your pet",
            "description": "A few facts the license needs.",
            "variables": [
                "pet_kind",
                "licensed",
                "vaccinated",
                "pet_count",
                "license_date",
            ],
        },
        {"id": "interview-3", "title": "Your vet", "variables": ["vet_name"]},
    ]
    # A form with the court's PDF url and one without; the checklist joins
    # the packet only once the pet is licensed.
    forms = {
        "petition": {
            "name": "License petition",
            "url": "https://alpha.example/petition.pdf",
            "fields": [{"pdf_field": "Name", "template": "{full_name}"}],
        },
        "checklist": {"name": "Licensed pet checklist", "fields": []},
    }
    packet = [
        {"form": "petition"},
        {
            "form": "checklist",
            "when": {"variable": "licensed", "value": True},
        },
    ]
    return CorpusSchema.model_validate(
        {
            "variables": variables,
            "forms": forms,
            "form_acro_fields": {"petition": {"Name": "/Tx"}, "checklist": {}},
            "courts": {
                COURT: {
                    "name": "Alpha",
                    "court_name": "Alpha District Court",
                    "contacts": CONTACTS,
                    "resources": RESOURCES,
                },
                "beta": {
                    "name": "Beta",
                    "court_name": "Beta Municipal Court",
                    "contacts": BETA_CONTACTS,
                    "resources": BETA_RESOURCES,
                },
            },
            "topics": {(COURT, TOPIC): {"title": "Pets"}},
            "flows": {
                (COURT, TOPIC, ROLE): {
                    "name": "Standard",
                    "enabled": True,
                    "sections": sections,
                    "layout": LAYOUT,
                    "interview": interview,
                    "packet": packet,
                    "handoff": {
                        "interview_reference": REFERENCE,
                        "interview_prefill": PREFILL,
                    },
                    "deadlines": [
                        {
                            "id": "renewal",
                            "label": "License renewal due",
                            "description": "One year after licensing.",
                            "offset_days": 365,
                            "offset_from": "license_date",
                        }
                    ],
                },
                (COURT, TOPIC, "retired"): {
                    "name": "Retired",
                    "enabled": False,
                    "sections": sections,
                },
            },
        }
    )


@pytest.fixture
def synced(db, settings, tmp_path):
    """The corpus above in the database. The forms directory holds stand-in
    PDF bytes for the sync's file writes."""
    settings.CORPUS_COURT = None
    corpus = _corpus()
    for slug in corpus.forms:
        (tmp_path / f"{slug}.pdf").write_bytes(b"%PDF-stand-in")
    with (
        mock.patch.object(services, "corpus_load", return_value=corpus),
        mock.patch.object(services, "FORMS_DIR", tmp_path),
    ):
        corpus_sync()


def _section_ids(html):
    """The page's section anchors, in document order."""
    return re.findall(r'<section id="([^"]+)"', html)


def _flat(response):
    """The page with whitespace collapsed, so a multi-line tag matches as
    one string."""
    return re.sub(r"\s+", " ", response.content.decode())


def _field_tag(flat, name):
    """The <input>/<select> element whose name == ``name``."""
    match = re.search(
        rf'<(?:input|select)\b[^>]*name="{re.escape(name)}"[^>]*>', flat
    )
    return match.group(0) if match else ""


def _has_option(flat, value, label):
    """Whether an <option> with this value shows this label."""
    return bool(
        re.search(
            rf'<option value="{re.escape(value)}"[^>]*>{re.escape(label)}</option>',
            flat,
        )
    )


def _form_data(response, component=None):
    """
    Read the rendered controls so requests exercise the real form contract.
    """
    flat = _flat(response)
    if component is not None:
        section = re.search(
            rf'<section id="{re.escape(component)}".*?</section>', flat
        )
        assert section is not None
        flat = section.group()
    values = {}
    for name in (
        "component",
        "signature",
        "csrfmiddlewaretoken",
        "as_of",
        "court",
        "topic",
        "role",
        "view_mode",
    ):
        if tag := _field_tag(flat, name):
            match = re.search(r'value="([^"]+)"', tag)
            assert match is not None
            values[name] = match[1]
    return values


def _post(
    client,
    component,
    values=None,
    *,
    action="save",
    follow=False,
    grouped=False,
):
    page = client.get(URL, {} if grouped else {"component": component})
    assert page.status_code == 200
    return client.post(
        URL,
        {**_form_data(page, component), "action": action, **(values or {})},
        follow=follow,
    )


def _store(client, name, value, reviewed=False, evidence=None):
    """Store an answer the way another surface would (the assistant, say),
    on the identity the middleware will resolve for this client."""
    user_id = client.session.get(SESSION_KEY)
    if user_id:
        identity = user_identity_ensure(
            user=get_user_model().objects.get(pk=user_id)
        )
    else:
        identity, _ = UserIdentity.objects.get_or_create(
            user=None, session_key=client.session.session_key
        )
    variable_answer_set(
        identity=identity,
        variable=Variable.objects.get(name=name),
        value=value,
        reviewed=reviewed,
        evidence=evidence,
    )


# --- URL resolution (DB-free) -----------------------------------------------


def test_three_segment_url_resolves_to_topic_flow_view():
    assert resolve(URL).view_name == "pages:topic_flow"


def test_two_segment_url_no_longer_resolves():
    # The 2-seg deep link went with the prompts package (#1049). `slug` never
    # crosses a `/`, so the 3-seg flow URL must not absorb it either.
    with pytest.raises(Resolver404):
        resolve(f"/t/{COURT}/{TOPIC}/")


def test_topic_flow_url_reverses_with_three_segments():
    kwargs = {"court": COURT, "topic": TOPIC, "role": ROLE}
    assert reverse("pages:topic_flow", kwargs=kwargs) == URL


def test_download_url_resolves_and_reverses_with_the_output_id():
    assert (
        resolve(f"{DOWNLOAD_URL}calendar/").view_name
        == "pages:topic_flow_download"
    )
    kwargs = {"court": COURT, "topic": TOPIC, "role": ROLE}
    assert (
        reverse(
            "pages:topic_flow_download",
            kwargs={**kwargs, "output_id": "calendar"},
        )
        == f"{DOWNLOAD_URL}calendar/"
    )


def test_interview_url_resolves_and_reverses():
    assert resolve(INTERVIEW_URL).view_name == "pages:topic_flow_interview"
    kwargs = {"court": COURT, "topic": TOPIC, "role": ROLE}
    assert (
        reverse("pages:topic_flow_interview", kwargs=kwargs) == INTERVIEW_URL
    )


# --- GET render -------------------------------------------------------------


@pytest.mark.postgres
def test_get_renders_the_synced_flow(client, synced):
    response = client.get(URL, follow=True)
    assert response.status_code == 200
    assert "pages/topic_flow.html" in [t.name for t in response.templates]
    assert response.context["page_title"] == "Standard"
    assert re.search(
        r"<h1[^>]*>\s*Standard\s*</h1>", response.content.decode()
    )


@pytest.mark.postgres
def test_guide_title_is_labelled_no_ai_outside_the_heading(client, synced):
    html = client.get(URL, follow=True).content.decode()
    assert re.findall(r"<h1\b[^>]*>(.*?)</h1>", html, re.S) == [
        re.search(r"<h1\b[^>]*>(\s*Standard\s*)</h1>", html).group(1)
    ]
    assert re.search(
        r"</h1>\s*<p\b[^>]*>\s*<span\b[^>]*>\s*Guide · No AI\s*</span>\s*</p>",
        html,
    )


def _links(html, label):
    """The hrefs of the <a> elements whose visible text is ``label``."""
    return [
        href
        for href, inner in re.findall(
            r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', html, re.S
        )
        if re.sub(r"<[^>]+>|\s+", " ", inner).strip() == label
    ]


def _main(html):
    return re.search(r"<main\b.*?</main>", html, re.S).group()


def _assert_asks_about_this_guide(href):
    parsed = urlparse(href)
    assert parsed.path == reverse("pages:chat")
    assert parse_qs(parsed.query) == {"guide": [URL]}


@pytest.mark.postgres
def test_each_section_links_to_the_assistant_and_the_page_has_one_exit(
    client, synced
):
    html = client.get(URL, follow=True).content.decode()
    main = _main(html)
    sections = re.findall(r'<section id="[^"]+".*?</section>', main, re.S)
    assert len(sections) == 1
    (ask,) = _links(sections[0], "Ask the AI assistant")
    _assert_asks_about_this_guide(ask)
    # Cotton hands the molecule's class to the nested link unless it is reset.
    link_tag = re.search(r'<a\b[^>]*href="/chat/[^"]*"[^>]*>', sections[0])
    assert "border-t" not in link_tag.group()
    assert _links(main, "Exit this guide") == [reverse("pages:home")]


@pytest.mark.postgres
def test_finished_guide_still_offers_the_exit(client, synced):
    for name, value in {
        "first_name": "Jane",
        "full_name": "Jane Doe",
        "licensed": False,
    }.items():
        _store(client, name, value, reviewed=True)
    flow = TopicFlow.objects.get(slug=ROLE)
    identity = UserIdentity.objects.get(session_key=client.session.session_key)
    current = flow_state(identity=identity, flow=flow)
    FlowViewState.objects.create(
        identity=identity,
        flow=flow,
        viewed={c.id: c.signature for c in current.projection.components},
    )
    response = client.get(URL)
    assert response.context["flow_complete"]
    main = _main(response.content.decode())
    assert _links(main, "Ask the AI assistant") == []
    assert _links(main, "Exit this guide") == [reverse("pages:home")]


@pytest.mark.postgres
def test_ask_link_round_trip_returns_to_the_same_guide(client, synced):
    guide = _main(client.get(URL, follow=True).content.decode())
    (ask,) = _links(guide, "Ask the AI assistant")
    chat = client.get(ask)
    assert _links(_main(chat.content.decode()), "Follow the guide") == [URL]


@pytest.mark.postgres
def test_page_selects_one_component_and_links_to_all_applicable_sections(
    client, synced
):
    response = client.get(URL, follow=True)
    html = response.content.decode()
    assert _section_ids(html) == ["fees"]
    assert "Pay the fee." in html
    assert html.count('aria-current="step"') == 1
    assert response.context["section_links"][0]["current"]
    assert "Read this first." not in html
    assert [
        link["anchor"] for link in response.context["section_links"]
    ] == ANCHORS
    for anchor in ANCHORS:
        assert f'href="?component={anchor}#{anchor}"' in html
    revisited = client.get(URL, {"component": "overview"})
    assert _section_ids(revisited.content.decode()) == ["overview"]
    assert "Read this first." in revisited.content.decode()
    TopicFlow.objects.get(slug=ROLE).sections.filter(key="overview").update(
        when={"variable": "licensed", "value": True}
    )
    page = client.get(URL)
    assert f'data-flow-components="{" ".join(ANCHORS)}"' in _flat(page)
    assert "overview" not in {
        link["anchor"] for link in page.context["section_links"]
    }
    redirected = client.get(URL, {"component": "overview"}, follow=True)
    assert redirected.redirect_chain == [(f"{URL}?component=fees#fees", 302)]


@pytest.mark.postgres
def test_authored_group_links_and_progress_survive_reordering(client, synced):
    _post(client, "interview-3", action="continue")
    flow = TopicFlow.objects.get(slug=ROLE)
    page = flow.interview_pages.get(key="interview-3")
    page.key, page.legacy_anchor = "your-vet", "interview-3"
    page.save()
    response = client.get(URL, {"component": "interview-3"}, follow=True)
    assert response.redirect_chain == [
        (f"{URL}?component=your-vet#your-vet", 302)
    ]
    assert _section_ids(_flat(response)) == ["your-vet"]
    # Earlier branch acknowledgments are not migrated to the new keys.
    assert not next(
        item
        for item in response.context["section_links"]
        if item["anchor"] == "your-vet"
    )["complete"]
    _post(client, "your-vet", action="continue")
    page.order = 0
    page.save()
    response = client.get(URL, {"component": "your-vet"})
    item = next(
        item
        for item in response.context["section_links"]
        if item["anchor"] == "your-vet"
    )
    assert item["current"] and item["complete"]
    assert _flat(response).count('aria-current="step"') == 1
    page.title = "Updated vet questions"
    page.save()
    response = client.get(URL, {"component": "interview-3"}, follow=True)
    assert _section_ids(_flat(response)) == ["your-vet"]
    assert not next(
        item
        for item in response.context["section_links"]
        if item["anchor"] == "your-vet"
    )["complete"]


@pytest.mark.postgres
def test_calendar_continue_survives_midnight_but_not_a_changed_due_date(
    client, synced, monkeypatch
):
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 11, 1))
    _store(client, "license_date", "2025-11-01", reviewed=True)
    page = client.get(URL, {"component": "calendar"})
    data = {**_form_data(page), "action": "continue"}
    assert client.post(URL, data).status_code == 302
    monkeypatch.setattr(timezone, "localdate", lambda: date(2026, 11, 2))
    assert client.post(URL, data).status_code == 302
    current = flow_state(
        identity=VariableAnswer.objects.get(
            variable__name="license_date"
        ).identity,
        flow=TopicFlow.objects.get(slug=ROLE),
    )
    assert current.projection.deadlines[0].is_past
    assert next(
        c for c in current.projection.components if c.id == "calendar"
    ).complete
    _store(client, "license_date", "2026-11-01", reviewed=True)
    response = client.post(URL, data)
    assert response.status_code == 200
    assert "Please review it before continuing" in _flat(response)


@pytest.mark.postgres
def test_continue_label_uses_authored_requirements(client, synced):
    for name in ("first_name", "full_name"):
        _store(client, name, "Alex", reviewed=True)
    response = client.get(URL, {"component": "interview-1"})
    assert not response.context["rendered_sections"][0].context["has_optional"]
    assert "Skip optional questions" not in _flat(response)
    assert re.search(r'value="continue"[^>]*>\s*Continue', _flat(response))
    response = client.get(URL, {"component": "interview-3"})
    assert response.context["rendered_sections"][0].context["has_optional"]
    assert "Skip optional questions" in _flat(response)


@pytest.mark.postgres
def test_continue_preserves_progress_and_requires_human_review(synced):
    client = Client(enforce_csrf_checks=True)
    response = _post(client, "fees", action="continue", follow=True)
    assert _section_ids(response.content.decode()) == ["interview-1"]
    for answered in (False, True):
        if answered:
            _store(client, "first_name", "Jane")
            _store(client, "full_name", "Jane Doe")
        blocked = _post(client, "interview-1", action="continue", follow=True)
        assert "Answer and confirm the required questions" in _flat(blocked)
        assert set(FlowViewState.objects.get().viewed) == {"fees"}
    response = _post(
        client,
        "interview-1",
        {"first_name": "Jane", "full_name": "Jane Doe"},
        follow=True,
    )
    assert _section_ids(response.content.decode()) == ["interview-2"]
    for skipped, next_component in (
        ("interview-2", "interview-3"),
        ("interview-3", "overview"),
    ):
        response = _post(client, skipped, action="continue", follow=True)
        assert _section_ids(response.content.decode()) == [next_component]
    assert _rows() == {
        "first_name": ("Jane", True),
        "full_name": ("Jane Doe", True),
    }
    assert set(FlowViewState.objects.get().viewed) == {
        "fees",
        "interview-1",
        "interview-2",
        "interview-3",
    }


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("component", "action"),
    [("overview", "continue"), ("interview-1", "save")],
)
def test_stale_forms_cannot_save_answers_or_record_views(
    client, synced, component, action
):
    data = _form_data(client.get(URL, {"component": component}))
    if action == "save":
        Variable.objects.filter(name="full_name").update(
            question="Updated question"
        )
    else:
        TopicFlow.objects.get(slug=ROLE).sections.filter(key=component).update(
            content="Updated instructions"
        )
    response = client.post(
        URL,
        {
            **data,
            "action": action,
            "first_name": "Jane",
            "full_name": "Jane Doe",
        },
    )
    assert response.status_code == 200
    assert _section_ids(response.content.decode()) == [component]
    assert not VariableAnswer.objects.exists()
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
@pytest.mark.parametrize(
    "cleared", [False, True], ids=["edited", "cleared-private"]
)
def test_changed_section_retains_unsaved_input(client, synced, cleared):
    if cleared:
        _store(client, "first_name", "Saved secret", reviewed=True)
    value = "" if cleared else "Private draft"
    data = _form_data(client.get(URL, {"component": "interview-1"}))
    Variable.objects.filter(name="full_name").update(question="Updated name")
    response = client.post(
        URL,
        {
            **data,
            "action": "save",
            "first_name": value,
            "full_name": "Public draft",
        },
    )
    assert response.status_code == 200
    flat = _flat(response)
    assert f'value="{value}"' in _field_tag(flat, "first_name")
    assert 'value="Public draft"' in _field_tag(flat, "full_name")
    assert _form_data(response)["signature"] != data["signature"]
    assert _rows() == (
        {"first_name": ("Saved secret", True)} if cleared else {}
    )
    if cleared:
        assert "Saved secret" not in flat
        assert "open" in _saved_disclosure(flat, "first_name")[0]
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("name", "sibling"),
    [("full_name", "first_name"), ("first_name", "full_name")],
    ids=["updated-public", "new-private"],
)
def test_save_preserves_newer_chat_answer_and_saves_other_edits(
    client, synced, name, sibling
):
    if name == "full_name":
        _store(client, name, "Old name")
    data = _form_data(client.get(URL, {"component": "interview-1"}))
    _store(client, name, "New name", evidence={"quote": "New name"})
    before = VariableAnswer.objects.get(variable__name=name)
    response = client.post(
        URL,
        {**data, "action": "save", name: "Old draft", sibling: "Edited"},
    )
    after = VariableAnswer.objects.get(variable__name=name)
    assert after.value == "New name"
    assert not after.reviewed
    assert after.updated_at == before.updated_at
    assert after.evidence == before.evidence
    assert _rows()[sibling] == ("Edited", True)
    assert response.status_code == 200
    flat = _flat(response)
    assert 'value="New name"' in _field_tag(flat, name)
    assert "Old draft" not in flat
    if name == "first_name":
        attrs, body = _saved_disclosure(flat, name)
        assert "open" not in attrs
        assert 'name="confirm_field"' in body
    assert not FlowViewState.objects.exists()


def _saved_disclosure(flat, name):
    for attrs, body in re.findall(r"<details\b([^>]*)>(.*?)</details>", flat):
        if "data-saved-answer" in attrs and _field_tag(body, name):
            return attrs, body
    raise AssertionError(f"Missing saved-answer disclosure for {name}")


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("value", "reviewed"),
    [("Sandra", False), ("Edited", False), ("", True), ("", False)],
    ids=["unchanged", "edited", "cleared-reviewed", "cleared-unreviewed"],
)
def test_section_save_confirms_edits_or_clears_a_masked_answer(
    client, synced, value, reviewed
):
    if reviewed:
        _post(
            client,
            "interview-1",
            {"first_name": "Sandra", "full_name": "Original sibling"},
        )
    else:
        _store(client, "first_name", "Sandra")
    page = client.get(URL, {"component": "interview-1"})
    assert 'value="Sandra"' in _field_tag(_flat(page), "first_name")
    assert "data-saved-answer" in _flat(page)
    response = client.post(
        URL,
        {
            **_form_data(page),
            "action": "save",
            "first_name": value,
            "full_name": "Saved sibling",
        },
        follow=True,
    )
    assert response.status_code == 200
    assert _rows() == {
        "first_name": (value or None, True),
        "full_name": ("Saved sibling", True),
    }
    current = flow_state(
        identity=UserIdentity.objects.get(
            session_key=client.session.session_key
        ),
        flow=TopicFlow.objects.get(slug=ROLE),
    )
    section = next(
        c for c in current.projection.components if c.id == "interview-1"
    )
    assert section.complete is bool(value)


@pytest.mark.postgres
@pytest.mark.parametrize("value", ["Sandra", "Edited", ""])
def test_inline_confirmation_only_saves_its_field_and_stays_in_the_group(
    client, synced, django_capture_on_commit_callbacks, value
):
    with django_capture_on_commit_callbacks(execute=True):
        site_update(guided_projection_limit=3)
    _store(client, "first_name", "Sandra")
    page = client.get(URL)
    response = client.post(
        URL,
        {
            **_form_data(page, "interview-1"),
            "action": "save",
            "confirm_field": "first_name",
            "first_name": value,
            "full_name": "Do not save",
            "visible_components": ["fees", "interview-1", "interview-2"],
        },
    )
    assert response.status_code == 200
    assert _rows() == {"first_name": (value or None, True)}
    assert _section_ids(response.content.decode()) == [
        "fees",
        "interview-1",
        "interview-2",
    ]
    assert 'data-confirmed-field="first_name"' in _flat(response)
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
def test_inline_confirmation_keeps_a_completed_section_visible(client, synced):
    _store(client, "first_name", "Sandra")
    _store(client, "full_name", "Sandra Doe", reviewed=True)
    page = client.get(URL, {"component": "interview-1"})
    response = client.post(
        URL,
        {
            **_form_data(page),
            "confirm_field": "first_name",
            "first_name": "Sandra",
        },
    )
    assert response.status_code == 200
    assert _section_ids(response.content.decode()) == ["interview-1"]
    assert _rows()["first_name"] == ("Sandra", True)
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
def test_inline_save_refreshes_only_its_fields_submission_timestamp(
    client, synced
):
    _store(client, "first_name", "Sandra")
    _store(client, "full_name", "Original")
    page = client.get(URL, {"component": "interview-1"})
    before = _form_data(page)
    _store(client, "full_name", "Newer")
    saved = client.post(
        URL,
        {
            **before,
            "confirm_field": "first_name",
            "first_name": "Edited",
        },
    )
    assert saved.status_code == 200
    response = client.post(
        URL,
        {
            **_form_data(saved),
            "action": "save",
            "as_of__full_name": before["as_of"],
            "first_name": "Edited",
            "full_name": "Old draft",
        },
    )
    assert response.status_code == 200
    assert _rows() == {
        "first_name": ("Edited", True),
        "full_name": ("Newer", False),
    }
    assert "Kept newer saved answers for: Full name" in _flat(response)
    assert "First name, Full name" not in _flat(response)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({"confirm_field": "pet_count"}, 400),
        ({"as_of__first_name": "9999-01-01T00:00:00Z"}, 400),
        ({"as_of__first_name": "not-a-date"}, 400),
        ({"signature": "old-signature"}, 200),
    ],
)
def test_inline_rejection_cannot_write_or_show_success(
    client, synced, overrides, status
):
    _store(client, "first_name", "Sandra")
    page = client.get(URL, {"component": "interview-1"})
    response = client.post(
        URL,
        {
            **_form_data(page),
            "confirm_field": "first_name",
            "first_name": "Changed",
            **overrides,
        },
    )
    assert response.status_code == status
    assert _rows() == {"first_name": ("Sandra", False)}
    assert 'data-confirmed-field="first_name"' not in _flat(response)
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
def test_inline_validation_preserves_the_invalid_entry_without_saving_siblings(
    client, synced
):
    Variable.objects.filter(name="pet_count").update(is_private=True)
    _store(client, "pet_count", 2)
    page = client.get(URL, {"component": "interview-2"})
    response = client.post(
        URL,
        {
            **_form_data(page),
            "confirm_field": "pet_count",
            "pet_count": "two",
            "pet_kind": "dog",
        },
    )
    assert response.status_code == 200
    assert _rows() == {"pet_count": (2, False)}
    assert 'data-confirmed-field="pet_count"' not in _flat(response)
    assert 'aria-invalid="true"' in _field_tag(_flat(response), "pet_count")
    assert "open" in _saved_disclosure(_flat(response), "pet_count")[0]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("limit", "component", "action", "values", "expected"),
    [
        (1, "fees", "continue", {}, ["interview-1"]),
        (
            3,
            "fees",
            "continue",
            {},
            ["interview-1", "interview-2", "interview-3"],
        ),
        (
            3,
            "interview-1",
            "save",
            {"first_name": "Jane", "full_name": "Jane Doe"},
            ["fees", "interview-2", "interview-3"],
        ),
        (
            3,
            "interview-2",
            "continue",
            {},
            ["fees", "interview-1", "interview-3"],
        ),
    ],
)
def test_group_actions_refill_without_switching_to_a_single_section(
    client,
    synced,
    django_capture_on_commit_callbacks,
    limit,
    component,
    action,
    values,
    expected,
):
    with django_capture_on_commit_callbacks(execute=True):
        site_update(guided_projection_limit=limit)
    response = _post(
        client,
        component,
        values,
        action=action,
        grouped=True,
        follow=True,
    )
    assert response.redirect_chain == [(URL, 302)]
    assert _section_ids(response.content.decode()) == expected
    assert set(FlowViewState.objects.get().viewed) == {component}
    assert _values() == values


@pytest.mark.postgres
@pytest.mark.parametrize("failure", ["blocked", "stale", "conflict", "errors"])
def test_group_failure_keeps_the_submitted_section_visible(
    client, synced, django_capture_on_commit_callbacks, failure
):
    with django_capture_on_commit_callbacks(execute=True):
        site_update(guided_projection_limit=3)
    component = "interview-2" if failure == "errors" else "interview-1"
    data = _form_data(client.get(URL), component)
    if failure == "stale":
        Variable.objects.filter(name="full_name").update(
            question="Updated name"
        )
    if failure == "conflict":
        _store(client, "full_name", "Newer name", reviewed=True)
    response = client.post(
        URL,
        {
            **data,
            "action": "continue" if failure == "blocked" else "save",
            "first_name": "Private draft",
            "full_name": "Public draft",
            "license_date": "not-a-date",
        },
    )
    assert response.status_code == 200
    assert response.context["view_mode"] == "flow"
    assert _section_ids(response.content.decode()) == [
        "fees",
        "interview-1",
        "interview-2",
    ]
    if failure == "conflict":
        assert _values() == {
            "first_name": "Private draft",
            "full_name": "Newer name",
        }
        assert 'value="Newer name"' in _field_tag(_flat(response), "full_name")
        assert (
            "open" not in _saved_disclosure(_flat(response), "first_name")[0]
        )
    else:
        assert not VariableAnswer.objects.exists()
    if failure == "stale":
        assert 'value="Private draft"' in _field_tag(
            _flat(response), "first_name"
        )
        assert 'data-flow-drafts="first_name full_name"' in _flat(response)
    if failure == "errors":
        assert 'aria-invalid="true"' in _field_tag(
            _flat(response), "license_date"
        )
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
def test_guided_limit_controls_entry_but_not_explicit_section_links(
    client, synced, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        site_update(chat_projection_limit=5, guided_projection_limit=3)
    flow = TopicFlow.objects.get(slug=ROLE)
    expected = [
        c.id
        for c in flow_state(identity=None, flow=flow).projection.components
        if not c.complete
    ]
    response = client.get(URL)
    assert _section_ids(response.content.decode()) == expected[:3]
    response = client.get(URL, {"component": "interview-1"})
    assert _section_ids(response.content.decode()) == ["interview-1"]
    with django_capture_on_commit_callbacks(execute=True):
        site_update(guided_projection_limit=100)
    assert _section_ids(client.get(URL).content.decode()) == expected


@pytest.mark.postgres
def test_stale_section_keeps_newer_answers_and_other_drafts(client, synced):
    data = _form_data(client.get(URL, {"component": "interview-1"}))
    _store(client, "full_name", "New name")
    Variable.objects.filter(name="full_name").update(question="Updated name")
    response = client.post(
        URL,
        {
            **data,
            "action": "save",
            "first_name": "Draft",
            "full_name": "Old name",
        },
    )
    assert response.status_code == 200
    assert 'value="New name"' in _field_tag(_flat(response), "full_name")
    assert 'value="Draft"' in _field_tag(_flat(response), "first_name")
    assert _rows() == {"full_name": ("New name", False)}
    retry = client.post(
        URL,
        {
            **_form_data(response),
            "action": "save",
            "first_name": "Draft",
            "full_name": "New name",
        },
    )
    assert retry.status_code == 302
    assert _rows() == {
        "first_name": ("Draft", True),
        "full_name": ("New name", True),
    }


@pytest.mark.postgres
@pytest.mark.parametrize(
    "as_of",
    [None, "not a date", "2026-01-01T12:00:00", "9999-01-01T00:00:00+00:00"],
)
def test_save_without_valid_timestamp_cannot_write(client, synced, as_of):
    data = _form_data(client.get(URL, {"component": "interview-1"}))
    data.pop("as_of")
    if as_of is not None:
        data["as_of"] = as_of
    response = client.post(
        URL, {**data, "action": "save", "first_name": "Ignore"}
    )
    assert response.status_code == 400
    assert not VariableAnswer.objects.exists()
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
def test_unknown_section_still_returns_not_found(client, synced):
    assert client.get(URL, {"component": "unknown"}).status_code == 404


@pytest.mark.postgres
@pytest.mark.parametrize("licensed", [True, False])
def test_changed_applicability_keeps_drafts_and_uses_current_questions(
    client, synced, licensed
):
    _store(client, "licensed", not licensed)
    data = _form_data(client.get(URL, {"component": "interview-2"}))
    _store(client, "licensed", licensed)
    response = client.post(
        URL,
        {
            **data,
            "action": "save",
            "licensed": str(not licensed).lower(),
            "pet_count": "7",
        },
    )
    assert response.status_code == 200
    assert bool(_field_tag(_flat(response), "vaccinated")) == licensed
    assert 'value="7"' in _field_tag(_flat(response), "pet_count")
    assert _values() == {"licensed": licensed}
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
@pytest.mark.parametrize("method", ["get", "post"])
def test_hidden_link_in_a_finished_guide_does_not_redirect_forever(
    client, synced, method
):
    for name, value in {
        "first_name": "Jane",
        "full_name": "Jane Doe",
        "licensed": False,
    }.items():
        _store(client, name, value, reviewed=True)
    flow = TopicFlow.objects.get(slug=ROLE)
    flow.interview_pages.filter(title="Your vet").update(
        when={"variable": "licensed", "value": True}
    )
    identity = UserIdentity.objects.get(session_key=client.session.session_key)
    current = flow_state(identity=identity, flow=flow)
    FlowViewState.objects.create(
        identity=identity,
        flow=flow,
        viewed={c.id: c.signature for c in current.projection.components},
    )
    assert not flow_state(identity=identity, flow=flow).projection.candidates
    response = getattr(client, method)(
        URL, {"component": "interview-3", "action": "continue"}, follow=True
    )
    assert response.redirect_chain == [(URL, 302)]
    assert response.context["flow_complete"]
    assert not response.context["rendered_sections"]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({"action": ""}, 400),
        ({"action": "save"}, 400),
        ({"view_mode": "unknown"}, 400),
        ({"component": "missing"}, 404),
    ],
)
def test_invalid_actions_leave_facts_and_views_unchanged(
    client, synced, overrides, status
):
    response = _post(client, "fees", overrides, action="continue")
    assert response.status_code == status
    assert not VariableAnswer.objects.exists()
    assert not FlowViewState.objects.exists()


@pytest.mark.postgres
@pytest.mark.parametrize("action", ["save", "continue", "confirm_field"])
@pytest.mark.parametrize("view_mode", ["section", "flow"])
def test_a_hidden_question_group_retains_answers_and_rejects_old_forms(
    client, synced, signed_in, action, view_mode
):
    TopicFlow.objects.get(slug=ROLE).interview_pages.filter(
        title="Your vet"
    ).update(when={"variable": "licensed", "value": True})
    _store(client, "licensed", True)
    _post(client, "interview-3", {"vet_name": "Dr. Vet"})
    old_form = _form_data(client.get(URL, {"component": "interview-3"}))
    _post(client, "interview-2", {"licensed": "false"})
    hidden = client.get(URL, {"component": "interview-3"}, follow=True)
    assert hidden.redirect_chain == [(f"{URL}?component=fees#fees", 302)]
    assert _section_ids(hidden.content.decode()) == ["fees"]
    before_views = list(FlowViewState.objects.values("viewed"))
    before_answers = list(VariableAnswer.objects.order_by("pk").values())
    recovered = client.post(
        URL,
        {
            **old_form,
            "action": action,
            "view_mode": view_mode,
            "vet_name": "Changed",
            **(
                {"confirm_field": "vet_name"}
                if action == "confirm_field"
                else {}
            ),
        },
        follow=True,
    )
    target = f"{URL}?component=fees#fees" if view_mode == "section" else URL
    assert recovered.redirect_chain == [(target, 302)]
    assert recovered.context["view_mode"] == view_mode
    assert (
        "This section no longer applies to your answers. Nothing was saved."
        in _flat(recovered)
    )
    assert (
        list(VariableAnswer.objects.order_by("pk").values()) == before_answers
    )
    assert list(FlowViewState.objects.values("viewed")) == before_views
    assert _rows()["vet_name"] == ("Dr. Vet", True)
    assert "vet_name" not in _briefcase_names(client)
    _post(client, "interview-2", {"licensed": "true"})
    restored = client.get(URL, {"component": "interview-3"})
    assert 'value="Dr. Vet"' in _field_tag(_flat(restored), "vet_name")
    assert "vet_name" in _briefcase_names(client)


@pytest.mark.postgres
def test_section_hidden_during_submission_recovers_using_locked_projection(
    client, synced, monkeypatch
):
    TopicFlow.objects.get(slug=ROLE).interview_pages.filter(
        title="Your vet"
    ).update(when={"variable": "licensed", "value": True})
    _store(client, "licensed", True)
    _post(client, "interview-3", {"vet_name": "Dr. Vet"})
    form = _form_data(client.get(URL, {"component": "interview-3"}))
    submit = topic_flow_views.topic_flow_submit

    def hide_then_submit(**kwargs):
        _store(client, "licensed", False)
        return submit(**kwargs)

    monkeypatch.setattr(
        topic_flow_views, "topic_flow_submit", hide_then_submit
    )
    before_views = list(FlowViewState.objects.values("viewed"))
    response = client.post(
        URL, {**form, "action": "save", "vet_name": "Stale"}, follow=True
    )
    assert response.redirect_chain == [(f"{URL}?component=fees#fees", 302)]
    assert "Nothing was saved." in _flat(response)
    assert _rows()["vet_name"] == ("Dr. Vet", True)
    assert list(FlowViewState.objects.values("viewed")) == before_views


# --- interview pages as forms -----------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("component", "names"),
    [
        ("interview-1", ("first_name", "full_name")),
        ("interview-2", ("pet_kind", "licensed")),
        ("interview-3", ("vet_name",)),
    ],
)
def test_each_interview_page_renders_a_post_form_with_a_field_per_variable(
    client, synced, component, names
):
    flat = _flat(client.get(URL, {"component": component}))
    # Interview forms only: the frame's "Start over" dialog is a POST too.
    assert len(re.findall(r'<form[^>]*aria-labelledby="interview-', flat)) == 1
    assert "csrfmiddlewaretoken" in flat
    for name in names:
        assert _field_tag(flat, name), name


@pytest.mark.postgres
def test_each_interview_form_is_named_by_its_section_heading(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(
        r'<h2 id="interview-2-heading"[^>]*>\s*About your pet\s*</h2>', flat
    )
    assert re.search(
        r'<form[^>]*aria-labelledby="interview-2-heading"[^>]*>', flat
    )


@pytest.mark.postgres
def test_choice_field_renders_option_values_and_labels(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert _has_option(flat, "dog", "Dog")
    assert _has_option(flat, "cat", "Cat")


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("required", "reviewed", "replacement"),
    [(True, False, "cat"), (True, True, ""), (False, False, "")],
    ids=["correct", "clear-required", "clear-optional"],
)
def test_retired_private_choice_survives_until_corrected_or_cleared(
    client, synced, required, reviewed, replacement
):
    Variable.objects.filter(name="pet_kind").update(
        is_private=True, required=required
    )
    _store(
        client, "pet_kind", "dog", reviewed=reviewed, evidence={"quote": "dog"}
    )
    before = VariableAnswer.objects.get(variable__name="pet_kind")
    Variable.objects.filter(name="pet_kind").update(
        choices=[{"value": "cat", "label": "Cat"}]
    )
    page = client.get(URL, {"component": "interview-2"})
    flat = _flat(page)
    option = re.search(r'<option value="dog"([^>]*)>', flat)
    assert option is not None
    assert "selected" in option[1] and "disabled" not in option[1]
    assert "open" not in _saved_disclosure(flat, "pet_kind")[0]
    response = client.post(
        URL,
        {
            **_form_data(page),
            "action": "save",
            "pet_kind": "dog",
            "pet_count": "2",
        },
    )
    assert response.status_code == 200
    after = VariableAnswer.objects.get(pk=before.pk)
    assert (after.value, after.reviewed, after.updated_at, after.evidence) == (
        before.value,
        before.reviewed,
        before.updated_at,
        before.evidence,
    )
    assert _rows()["pet_count"] == (2, True)
    assert not FlowViewState.objects.exists()
    flat = _flat(response)
    assert 'aria-invalid="true"' in _field_tag(flat, "pet_kind")
    attrs, body = _saved_disclosure(flat, "pet_kind")
    assert "open" not in attrs
    assert 'aria-describedby="pet_kind-error"' in body
    assert 'id="pet_kind-error"' in flat and 'id="pet_kind-error"' not in body
    assert '<label for="pet_kind" id="pet_kind-label"' in flat
    assert 'data-flow-drafts=""' in flat
    retry = client.post(
        URL,
        {**_form_data(response), "action": "save", "pet_kind": replacement},
        follow=True,
    )
    assert retry.status_code == 200
    assert _rows()["pet_kind"] == (replacement or None, True)
    current = flow_state(
        identity=after.identity,
        flow=TopicFlow.objects.get(slug=ROLE),
        limit=100,
    )
    unfinished = {c.component_id for c in current.projection.candidates}
    assert ("interview-2" in unfinished) is (required and not replacement)


@pytest.mark.postgres
def test_boolean_field_renders_a_yes_no_select(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert _field_tag(flat, "licensed").startswith("<select")
    assert _has_option(flat, "true", "Yes")
    assert _has_option(flat, "false", "No")


@pytest.mark.postgres
def test_required_variable_marks_the_field_required_and_optional_stays_unmarked(
    client, synced
):
    flat = _flat(client.get(URL, {"component": "interview-1"}))
    assert re.search(r"\brequired\b", _field_tag(flat, "full_name"))
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert _field_tag(flat, "pet_kind")
    assert not re.search(r"\brequired\b", _field_tag(flat, "pet_kind"))


@pytest.mark.postgres
def test_an_authored_question_is_the_fields_label(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(
        r'<label for="licensed"[^>]*>\s*Is your pet already licensed\?', flat
    )
    assert "Already licensed" not in flat


@pytest.mark.postgres
def test_help_text_renders_beside_the_field(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-1"}))
    assert 'aria-describedby="full_name-help"' in _field_tag(flat, "full_name")
    assert re.search(
        r'<p id="full_name-help"[^>]*>As it appears on your ID\.</p>', flat
    )


@pytest.mark.postgres
def test_page_description_renders_above_the_fields(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    description = flat.index("A few facts the license needs.")
    assert description < flat.index('name="pet_kind"')
    assert flat.count("A few facts the license needs.") == 1


@pytest.mark.postgres
def test_glossary_default_preselects_until_an_answer_is_stored(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(r'<option value="cat"[^>]*selected', flat)
    _store(client, "pet_kind", "dog")
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(r'<option value="dog"[^>]*selected', flat)
    assert not re.search(r'<option value="cat"[^>]*selected', flat)


@pytest.mark.postgres
def test_stored_answers_prefill_and_only_unreviewed_evidence_is_shown(
    client, synced
):
    _store(
        client,
        "pet_kind",
        "dog",
        evidence={"quote": "I own a <dog>."},
    )
    _store(
        client,
        "licensed",
        False,
        evidence={"quote": "License: none", "upload_id": "document-id"},
    )
    _store(
        client,
        "full_name",
        "Jane Doe",
        reviewed=True,
        evidence={"quote": "My full name is Jane Doe."},
    )
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(r'<option value="dog"[^>]*selected', flat)
    assert re.search(r'<option value="false"[^>]*selected', flat)
    assert "Because you said: I own a &lt;dog&gt;." in flat
    assert "From your document: License: none" in flat
    assert "I own a <dog>." not in flat
    about_you = _flat(client.get(URL, {"component": "interview-1"}))
    assert 'value="Jane Doe"' in _field_tag(about_you, "full_name")
    assert "My full name is Jane Doe." not in about_you


@pytest.mark.postgres
def test_gated_field_appears_after_the_gate_answer_is_stored(client, synced):
    assert not _field_tag(
        _flat(client.get(URL, {"component": "interview-2"})), "vaccinated"
    )
    _store(client, "licensed", False)
    assert not _field_tag(
        _flat(client.get(URL, {"component": "interview-2"})), "vaccinated"
    )
    _store(client, "licensed", True)
    assert _field_tag(
        _flat(client.get(URL, {"component": "interview-2"})), "vaccinated"
    )


@pytest.mark.postgres
def test_protected_field_keeps_the_stored_value_inside_a_closed_disclosure(
    client, synced
):
    before = _flat(client.get(URL, {"component": "interview-1"}))
    assert 'name="first_name__clear"' not in before
    _store(
        client,
        "first_name",
        "Sandra",
        evidence={"quote": "My name is Sandra."},
    )
    after = _flat(client.get(URL, {"component": "interview-1"}))
    attrs, body = _saved_disclosure(after, "first_name")
    assert "open" not in attrs
    assert 'value="Sandra"' in _field_tag(body, "first_name")
    assert "My name is Sandra." not in after
    assert "__clear" not in after


@pytest.mark.postgres
def test_date_field_disables_browser_autocomplete(client, synced):
    # #638: on a shared terminal the browser's own autofill could otherwise
    # suggest a prior user's typed date, independent of our session.
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert 'autocomplete="off"' in _field_tag(flat, "license_date")


# --- packet -----------------------------------------------------------------


def _packet(client):
    """The packet block's HTML, whitespace collapsed."""
    flat = _flat(client.get(URL, {"component": "packet"}))
    block = flat[flat.index('<section id="packet"') :]
    return block[: block.index("</section>")]


@pytest.mark.postgres
def test_packet_lists_each_form_in_order(client, synced):
    _store(client, "licensed", True)
    block = _packet(client)
    assert block.index("License petition") < block.index(
        "Licensed pet checklist"
    )


@pytest.mark.postgres
def test_packet_form_with_a_url_is_a_link_and_without_is_plain_text(
    client, synced
):
    _store(client, "licensed", True)
    block = _packet(client)
    assert re.search(
        r'<a [^>]*href="https://alpha.example/petition.pdf"[^>]*target="_blank"'
        r"[^>]*>\s*License petition",
        block,
    )
    assert re.search(r"<li>\s*Licensed pet checklist\s*</li>", block)


@pytest.mark.postgres
def test_conditional_form_is_hidden_until_its_answer_is_stored(client, synced):
    assert "Licensed pet checklist" not in _packet(client)
    _store(client, "licensed", False)
    assert "Licensed pet checklist" not in _packet(client)


@pytest.mark.postgres
def test_conditional_form_appears_once_the_answer_matches(client, synced):
    _store(client, "licensed", True)
    assert "Licensed pet checklist" in _packet(client)


@pytest.mark.postgres
def test_packet_has_no_interview_button_without_a_handoff(client, synced):
    TopicFlow.objects.filter(slug=ROLE).update(interview_reference="")
    block = _packet(client)
    assert "License petition" in block
    assert "Fill out your forms" not in block
    assert f"{URL}interview/" not in block
    assert PREFILL_HINT not in block


# --- the docassemble handoff ------------------------------------------------


class _DocassembleClient:
    """Stands in for docassemble_session_create, recording its payload."""

    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def __call__(self, *, interview, variables):
        self.calls.append({"interview": interview, "variables": variables})
        if self.error:
            raise self.error
        return DA_RESUME


@pytest.fixture
def docassemble(settings, monkeypatch):
    settings.DOCASSEMBLE_BASE_URL = DA_BASE
    settings.DOCASSEMBLE_PUBLIC_URL = None
    client = _DocassembleClient()
    monkeypatch.setattr(topic_flow_views, "docassemble_session_create", client)
    return client


@pytest.mark.postgres
def test_packet_posts_the_handoff_when_the_flow_has_a_reference(
    client, synced, docassemble
):
    block = _packet(client)
    assert re.search(
        rf'<form[^>]*method="post"[^>]*action="{re.escape(INTERVIEW_URL)}"',
        block,
    )
    assert "Fill out your forms" in block


PREFILL_HINT = "to fill these forms with the answers you saved here."


@pytest.mark.postgres
def test_packet_tells_a_guest_to_sign_in_for_prefill(
    client, synced, docassemble
):
    block = _packet(client)
    assert PREFILL_HINT in block
    assert re.search(
        rf'<a\b[^>]*href="/accounts/login/\?next={re.escape(URL)}%3Fcomponent%3Dpacket%23packet"'
        r"[^>]*>\s*Sign in\s*</a>",
        block,
    )


@pytest.mark.postgres
def test_packet_has_no_sign_in_hint_for_a_signed_in_user(
    client, synced, docassemble, signed_in
):
    block = _packet(client)
    assert "Fill out your forms" in block
    assert PREFILL_HINT not in block


@pytest.mark.postgres
def test_packet_has_no_sign_in_hint_without_a_prefill_map(
    client, synced, docassemble
):
    TopicFlow.objects.filter(slug=ROLE).update(interview_prefill={})
    block = _packet(client)
    assert "Fill out your forms" in block
    assert PREFILL_HINT not in block


@pytest.mark.postgres
def test_packet_hides_the_handoff_without_docassemble_configured(
    client, synced, settings
):
    settings.DOCASSEMBLE_BASE_URL = None
    settings.DOCASSEMBLE_PUBLIC_URL = None
    block = _packet(client)
    assert "License petition" in block
    assert "Fill out your forms" not in block
    assert INTERVIEW_URL not in block


@pytest.mark.postgres
def test_interview_post_sends_reviewed_answers_under_their_interview_names(
    client, synced, docassemble, signed_in
):
    _store(client, "full_name", "Jane Doe", reviewed=True)
    _store(client, "license_date", "2026-02-01", reviewed=True)
    _store(client, "pet_kind", "dog", reviewed=True)
    response = client.post(INTERVIEW_URL)
    assert response.status_code == 302
    assert response["Location"] == DA_RESUME
    assert docassemble.calls == [
        {
            "interview": REFERENCE,
            # pet_kind is reviewed but unmapped, so it stays home.
            "variables": {
                "petitioner_name": "Jane Doe",
                "licensed_on": "2026-02-01",
            },
        }
    ]


@pytest.mark.postgres
def test_interview_post_never_sends_an_unreviewed_answer(
    client, synced, docassemble, signed_in
):
    _store(client, "full_name", "Jane Doe", reviewed=True)
    _store(client, "license_date", "2026-02-01", reviewed=False)
    client.post(INTERVIEW_URL)
    assert docassemble.calls[0]["variables"] == {"petitioner_name": "Jane Doe"}


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("applicable", "reviewed"), [(False, True), (True, False), (True, True)]
)
def test_prefill_requires_projected_applicability_and_human_review(
    client, synced, docassemble, applicable, reviewed, signed_in
):
    flow = TopicFlow.objects.get(slug=ROLE)
    flow.interview_pages.filter(title="Your vet").update(
        when={"variable": "licensed", "value": True}
    )
    flow.interview_prefill = {"vet_name": "veterinarian"}
    flow.save(update_fields=["interview_prefill"])
    _store(client, "licensed", applicable)
    _store(client, "vet_name", "Dr. Vet", reviewed=reviewed)
    response = client.post(INTERVIEW_URL)
    if applicable and reviewed:
        assert response["Location"] == DA_RESUME
        assert docassemble.calls == [
            {"interview": REFERENCE, "variables": {"veterinarian": "Dr. Vet"}}
        ]
    else:
        assert response["Location"] == DA_LAUNCH
        assert docassemble.calls == []


@pytest.mark.postgres
def test_interview_post_with_nothing_to_prefill_goes_to_the_plain_link(
    client, synced, docassemble, signed_in
):
    _store(client, "pet_kind", "dog", reviewed=True)
    assert client.post(INTERVIEW_URL)["Location"] == DA_LAUNCH
    assert docassemble.calls == []


@pytest.mark.postgres
def test_a_guest_with_reviewed_answers_goes_to_the_plain_interview(
    client, synced, docassemble
):
    _store(client, "full_name", "Jane Doe", reviewed=True)
    assert client.post(INTERVIEW_URL)["Location"] == DA_LAUNCH
    assert docassemble.calls == []


@pytest.mark.postgres
def test_a_fresh_guest_goes_straight_to_the_plain_interview(
    client, synced, docassemble
):
    # No identity row minted for a visitor who answered nothing.
    assert client.post(INTERVIEW_URL)["Location"] == DA_LAUNCH
    assert docassemble.calls == []
    assert UserIdentity.objects.count() == 0


@pytest.mark.postgres
def test_a_flow_with_an_empty_prefill_map_links_out_without_a_session(
    client, synced, docassemble, signed_in
):
    TopicFlow.objects.filter(slug=ROLE).update(interview_prefill={})
    _store(client, "full_name", "Jane Doe", reviewed=True)
    assert client.post(INTERVIEW_URL)["Location"] == DA_LAUNCH
    assert docassemble.calls == []


@pytest.mark.postgres
def test_a_changed_answer_is_sent_at_its_new_value(
    client, synced, docassemble, signed_in
):
    _store(client, "full_name", "Jane Doe", reviewed=True)
    _store(client, "full_name", "Jane Roe", reviewed=True)
    client.post(INTERVIEW_URL)
    assert docassemble.calls[0]["variables"] == {"petitioner_name": "Jane Roe"}


@pytest.mark.postgres
def test_the_same_answer_is_sent_once_the_litigant_confirms_it(
    client, synced, docassemble, signed_in
):
    _store(client, "full_name", "Jane Doe", reviewed=False)
    _post(client, "interview-1", {"first_name": "", "full_name": "Jane Doe"})
    client.post(INTERVIEW_URL)
    assert docassemble.calls[0]["variables"] == {"petitioner_name": "Jane Doe"}


@pytest.mark.postgres
def test_an_answer_confirmed_through_the_chat_endpoint_reaches_the_payload(
    client, synced, docassemble, signed_in
):
    _store(client, "full_name", "Jane Doe", reviewed=False)
    client.post(
        "/facts/confirm/",
        {
            "names": ["full_name"],
            "as_of": timezone.now().isoformat(),
            "court": COURT,
            "topic": TOPIC,
            "role": ROLE,
        },
    )
    client.post(INTERVIEW_URL)
    assert docassemble.calls[0]["variables"] == {"petitioner_name": "Jane Doe"}


@pytest.mark.postgres
def test_an_assistant_overwrite_drops_a_confirmed_answer_again(
    client, synced, docassemble, signed_in
):
    _store(client, "full_name", "Jane Doe", reviewed=True)
    _store(client, "full_name", "Jane Roe", reviewed=False)
    assert client.post(INTERVIEW_URL)["Location"] == DA_LAUNCH
    assert docassemble.calls == []


@pytest.mark.postgres
def test_answers_still_reach_the_payload_after_login(
    client, synced, docassemble
):
    _post(client, "interview-1", {"first_name": "", "full_name": "Jane Doe"})
    # The GET is load-bearing: AnonymousSessionKeyMiddleware only records
    # the key on a request that already carries a session cookie, and the
    # POST above created the session mid-request. client.login() skips
    # middleware, so without it the answers page has no key to work from.
    client.get(URL, follow=True)
    user = get_user_model().objects.create_user(username="u", password="p")
    assert client.login(username="u", password="p")
    client.post(reverse("pages:anonymous_answers"), {"choice": "keep"})
    client.post(INTERVIEW_URL)
    assert docassemble.calls[0]["variables"] == {"petitioner_name": "Jane Doe"}
    assert UserIdentity.objects.filter(user=user).exists()


@pytest.mark.postgres
def test_interview_post_falls_back_to_the_plain_link_when_the_session_fails(
    client, synced, settings, monkeypatch, signed_in
):
    settings.DOCASSEMBLE_BASE_URL = DA_BASE
    settings.DOCASSEMBLE_PUBLIC_URL = None
    monkeypatch.setattr(
        topic_flow_views,
        "docassemble_session_create",
        _DocassembleClient(error=DocassembleError("down")),
    )
    _store(client, "full_name", "Jane Doe", reviewed=True)
    response = client.post(INTERVIEW_URL)
    assert response.status_code == 302
    assert response["Location"] == DA_LAUNCH


@pytest.mark.postgres
def test_an_unexpected_client_error_is_not_swallowed(
    client, synced, settings, monkeypatch, signed_in
):
    # Only DocassembleError means "fall back"; a bug in our own code must
    # surface rather than hide behind an unprefilled interview.
    settings.DOCASSEMBLE_BASE_URL = DA_BASE
    settings.DOCASSEMBLE_PUBLIC_URL = None
    monkeypatch.setattr(
        topic_flow_views,
        "docassemble_session_create",
        _DocassembleClient(error=TypeError("bug")),
    )
    _store(client, "full_name", "Jane Doe", reviewed=True)
    with pytest.raises(TypeError):
        client.post(INTERVIEW_URL)


@pytest.mark.postgres
def test_interview_get_is_rejected(client, synced, docassemble):
    assert client.get(INTERVIEW_URL).status_code == 405
    assert docassemble.calls == []


@pytest.mark.postgres
def test_interview_post_on_a_flow_without_a_reference_is_404(
    client, synced, docassemble
):
    TopicFlow.objects.filter(slug=ROLE).update(interview_reference="")
    assert client.post(INTERVIEW_URL).status_code == 404
    assert (
        client.post(f"/t/{COURT}/{TOPIC}/nope/interview/").status_code == 404
    )
    assert docassemble.calls == []


@pytest.mark.postgres
def test_interview_post_without_docassemble_configured_is_404(
    client, synced, settings
):
    # The packet block hides the button in this state; a POST that arrives
    # anyway must not fall back onto a host named by content.
    settings.DOCASSEMBLE_BASE_URL = None
    settings.DOCASSEMBLE_PUBLIC_URL = None
    assert client.post(INTERVIEW_URL).status_code == 404


@pytest.mark.postgres
def test_interview_target_reads_the_flow_row_without_its_graph(
    synced, django_assert_num_queries
):
    # The handoff needs two columns of the flow row, not the sections,
    # pages and forms the page prefetches.
    with django_assert_num_queries(1):
        target = topic_flow_views._interview_target(COURT, TOPIC, ROLE)
    assert target == (REFERENCE, PREFILL)


@pytest.mark.postgres
def test_csrf_failure_on_the_interview_falls_back_to_the_plain_link(
    synced, docassemble
):
    response = Client(enforce_csrf_checks=True).post(INTERVIEW_URL)
    assert response.status_code == 302
    assert response["Location"] == DA_LAUNCH


@pytest.mark.postgres
def test_csrf_failure_on_an_unknown_flow_keeps_the_default_page(
    synced, docassemble
):
    response = Client(enforce_csrf_checks=True).post(
        f"/t/{COURT}/{TOPIC}/nope/interview/"
    )
    assert response.status_code == 403


@pytest.mark.postgres
def test_csrf_failure_on_a_flow_without_an_interview_keeps_the_default_page(
    synced, docassemble
):
    TopicFlow.objects.filter(slug=ROLE).update(interview_reference="")
    response = Client(enforce_csrf_checks=True).post(INTERVIEW_URL)
    assert response.status_code == 403


@pytest.mark.postgres
def test_csrf_failure_without_docassemble_keeps_the_default_page(
    synced, settings
):
    settings.DOCASSEMBLE_BASE_URL = None
    settings.DOCASSEMBLE_PUBLIC_URL = None
    response = Client(enforce_csrf_checks=True).post(INTERVIEW_URL)
    assert response.status_code == 403


@pytest.mark.postgres
def test_csrf_failure_elsewhere_keeps_the_default_page(synced, docassemble):
    response = Client(enforce_csrf_checks=True).post(
        URL, {"first_name": "", "full_name": "Jane Doe"}
    )
    assert response.status_code == 403


# --- calendar ---------------------------------------------------------------


def _calendar(client):
    """The calendar block's HTML, whitespace collapsed."""
    flat = _flat(client.get(URL, {"component": "calendar"}))
    block = flat[flat.index('<section id="calendar"') :]
    return block[: block.index("</section>")]


@pytest.mark.postgres
def test_calendar_shows_the_hint_until_the_source_date_is_stored(
    client, synced
):
    block = _calendar(client)
    assert "License renewal due" in block
    assert "One year after licensing." in block
    assert "Enter the relevant date in this guide" in block
    assert "<time" not in block
    assert f"{DOWNLOAD_URL}calendar/" not in block


@pytest.mark.postgres
def test_calendar_shows_the_computed_date_and_the_download_link_once_stored(
    client, synced
):
    _store(client, "license_date", "2026-02-01")
    block = _calendar(client)
    assert re.search(
        r'<time datetime="2027-02-01">\s*Monday, February 1, 2027\s*</time>',
        block,
    )
    assert "Enter the relevant date in this guide" not in block
    assert f'href="{DOWNLOAD_URL}calendar/"' in block
    assert "Add to calendar" in block


@pytest.mark.postgres
def test_calendar_download_streams_the_computed_deadline_as_an_event(
    client, synced
):
    _store(client, "license_date", "2026-02-01")
    response = client.get(f"{DOWNLOAD_URL}calendar/")
    assert response.status_code == 200
    assert "text/calendar" in response["Content-Type"]
    assert (
        'attachment; filename="calendar.ics"'
        in response["Content-Disposition"]
    )
    cal = vobject.readOne(response.content.decode())
    assert cal.vevent.summary.value == "License renewal due"
    assert cal.vevent.description.value == "One year after licensing."
    assert cal.vevent.dtstart.value == date(2027, 2, 1)


@pytest.mark.postgres
def test_calendar_download_without_dates_is_an_empty_but_valid_calendar(
    client, synced
):
    response = client.get(f"{DOWNLOAD_URL}calendar/")
    assert response.status_code == 200
    cal = vobject.readOne(response.content.decode())
    assert "vevent" not in cal.contents


@pytest.mark.postgres
def test_calendar_download_uid_names_the_flow_and_the_deadline_key(
    client, synced
):
    _store(client, "license_date", "2026-02-01")
    cal = vobject.readOne(
        client.get(f"{DOWNLOAD_URL}calendar/").content.decode()
    )
    assert (
        cal.vevent.uid.value
        == f"{COURT}-{TOPIC}-{ROLE}-calendar-renewal@litigantportal.com"
    )


# --- contacts and resources blocks ------------------------------------------


@pytest.mark.postgres
def test_resources_block_renders_each_court_resource_as_a_link(client, synced):
    flat = _flat(client.get(URL, {"component": "resources"}))
    block = flat[flat.index('<section id="resources"') :]
    links = re.findall(r'<a [^>]*href="([^"]+)"[^>]*>', block)
    assert links[:2] == ["https://help.example", "https://rules.example"]
    assert re.search(
        r'<a [^>]*href="https://rules.example"[^>]*target="_blank"', block
    )
    assert "Chapter 3." in block


@pytest.mark.postgres
def test_contacts_block_renders_a_card_per_court_contact(client, synced):
    flat = _flat(client.get(URL, {"component": "contacts"}))
    block = flat[flat.index('<section id="contacts"') :]
    block = block[: block.index("</section>")]
    assert block.index("Clerk of Court") < block.index("Legal Aid")
    assert 'href="tel:555-1234"' in block
    assert 'href="mailto:help@aid.example"' in block
    assert "100 Main St" in block
    assert "Hours: 9-4 M-F" in block


@pytest.mark.postgres
def test_contacts_and_resources_blocks_leave_out_another_courts_rows(
    client, synced
):
    flat = _flat(client.get(URL, {"component": "contacts"}))
    assert "Clerk of Court" in flat
    assert "Beta Clerk" not in flat
    flat = _flat(client.get(URL, {"component": "resources"}))
    links = re.findall(r'<a [^>]*href="([^"]+)"[^>]*>', flat)
    assert "https://help.example" in links
    assert "https://beta.example" not in links


@pytest.mark.postgres
def test_contacts_block_links_to_the_contacts_download(client, synced):
    flat = _flat(client.get(URL, {"component": "contacts"}))
    assert f'href="{DOWNLOAD_URL}contacts/"' in flat
    assert "Add to contacts" in flat


@pytest.mark.postgres
def test_contacts_download_streams_a_vcard_per_court_contact(client, synced):
    response = client.get(f"{DOWNLOAD_URL}contacts/")
    assert response.status_code == 200
    assert "text/vcard" in response["Content-Type"]
    assert (
        'attachment; filename="contacts.vcf"'
        in response["Content-Disposition"]
    )
    cards = list(vobject.readComponents(response.content.decode()))
    # The other court's clerk is synced too but is not in this court's file.
    assert [card.fn.value for card in cards] == ["Clerk of Court", "Legal Aid"]
    assert cards[0].tel.value == "555-1234"
    assert "Hours: 9-4 M-F" in cards[0].note.value
    assert cards[1].email.value == "help@aid.example"


@pytest.mark.postgres
def test_contacts_download_uid_names_the_flow_and_the_contact_key(
    client, synced
):
    cards = list(
        vobject.readComponents(
            client.get(f"{DOWNLOAD_URL}contacts/").content.decode()
        )
    )
    assert [card.uid.value for card in cards] == [
        f"{COURT}-{TOPIC}-{ROLE}-contacts-clerk@litigantportal.com",
        f"{COURT}-{TOPIC}-{ROLE}-contacts-aid@litigantportal.com",
    ]


def _choose(**chosen):
    TopicFlow.objects.filter(topic__slug=TOPIC, slug=ROLE).update(**chosen)


def _resource_links(client):
    """Every link in the page's resource list, in order."""
    flat = _flat(client.get(URL, {"component": "resources"}))
    section = flat[flat.index('<section id="resources"') :]
    section = section[: section.index("</ul>")]
    return re.findall(r'<a [^>]*href="([^"]+)"[^>]*>', section)


@pytest.mark.postgres
def test_a_flow_shows_only_the_contacts_it_chooses(client, synced):
    _choose(contacts=["aid"])
    flat = _flat(client.get(URL, {"component": "contacts"}))
    assert "Legal Aid" in flat
    assert "Clerk of Court" not in flat
    cards = vobject.readComponents(
        client.get(f"{DOWNLOAD_URL}contacts/").content.decode()
    )
    assert [card.fn.value for card in cards] == ["Legal Aid"]


@pytest.mark.postgres
def test_a_flow_shows_only_the_resources_it_chooses(client, synced):
    _choose(resources=["rules"])
    assert _resource_links(client) == ["https://rules.example"]


@pytest.mark.postgres
def test_a_flow_shows_its_chosen_entries_in_the_order_it_lists_them(
    client, synced
):
    # The reverse of the court's order.
    _choose(contacts=["aid", "clerk"], resources=["rules", "self-help"])
    flat = _flat(client.get(URL, {"component": "contacts"}))
    assert flat.index("Legal Aid") < flat.index("Clerk of Court")
    cards = vobject.readComponents(
        client.get(f"{DOWNLOAD_URL}contacts/").content.decode()
    )
    assert [card.fn.value for card in cards] == ["Legal Aid", "Clerk of Court"]
    assert _resource_links(client) == [
        "https://rules.example",
        "https://help.example",
    ]


@pytest.mark.postgres
def test_download_of_an_unknown_output_is_404(client, synced):
    # Only the two output block names download; a section key is not an id.
    for output_id in ("save_contacts", "overview", "nope"):
        assert client.get(f"{DOWNLOAD_URL}{output_id}/").status_code == 404
    assert (
        client.get(f"/t/{COURT}/{TOPIC}/nope/download/contacts/").status_code
        == 404
    )


# --- 404s and the court check -----------------------------------------------


@pytest.mark.postgres
def test_unknown_flow_is_404(client, synced):
    assert client.get(f"/t/{COURT}/{TOPIC}/nope/").status_code == 404


@pytest.mark.postgres
def test_disabled_flow_is_404(client, synced):
    assert client.get(f"/t/{COURT}/{TOPIC}/retired/").status_code == 404


@pytest.mark.postgres
def test_the_wrong_court_is_404_when_corpus_court_is_set(
    client, synced, settings
):
    settings.CORPUS_COURT = COURT
    assert client.get(URL, follow=True).status_code == 200
    assert client.get(f"/t/beta/{TOPIC}/{ROLE}/").status_code == 404


@pytest.mark.postgres
def test_a_court_that_does_not_own_the_topic_row_is_404(client, synced):
    """``beta`` is a synced court, but ``pets`` is alpha's topic."""
    assert client.get(URL, follow=True).status_code == 200
    assert client.get(f"/t/beta/{TOPIC}/{ROLE}/").status_code == 404
    assert client.get(f"/t/nowhere/{TOPIC}/{ROLE}/").status_code == 404


# --- identity ---------------------------------------------------------------


@pytest.mark.postgres
def test_first_time_visitor_creates_no_identity(client, synced):
    assert client.get(URL, follow=True).status_code == 200
    assert UserIdentity.objects.count() == 0


@pytest.mark.postgres
def test_post_owns_answers_by_the_visitor_identity(client, synced):
    _post(client, "interview-2", {"pet_kind": "dog"})
    identity = UserIdentity.objects.get()
    assert identity.session_key == client.session.session_key
    assert list(identity.variable_answers.all()) == list(
        VariableAnswer.objects.all()
    )


@pytest.mark.postgres
def test_answers_survive_login(client, synced):
    # What a guest saved is still theirs, and still confirmed, once they
    # choose to keep it after login.
    _post(client, "interview-2", {"pet_kind": "dog"})
    client.get(URL, {"component": "interview-2"})
    user = get_user_model().objects.create_user(username="u", password="p")
    assert client.login(username="u", password="p")
    client.post(reverse("pages:anonymous_answers"), {"choice": "keep"})
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(r'<option value="dog"[^>]*selected', flat)
    answer = VariableAnswer.objects.get()
    assert answer.identity.user == user
    assert answer.reviewed


# --- POST: saving answers ---------------------------------------------------


def _rows():
    """``{variable_name: (value, reviewed)}`` for the single visitor."""
    return {
        answer.variable.name: (answer.value, answer.reviewed)
        for answer in VariableAnswer.objects.select_related("variable")
    }


def _values():
    return {name: value for name, (value, _reviewed) in _rows().items()}


PET_PAGE = {"pet_kind": "dog", "licensed": "true", "pet_count": "2"}


@pytest.mark.postgres
def test_save_round_trips_typed_answers_and_recomputes_progress(
    client, synced
):
    response = _post(
        client,
        "interview-2",
        {**PET_PAGE, "licensed": "false", "license_date": "2026-02-01"},
    )
    assert response.status_code == 302
    assert response["Location"] == f"{URL}?component=interview-3#interview-3"
    values = _values()
    assert values == {
        "pet_kind": "dog",
        "licensed": False,
        "pet_count": 2,
        "license_date": "2026-02-01",
    }
    assert type(values["pet_count"]) is int
    assert values["licensed"] is False
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(r'<option value="dog"[^>]*selected', flat)
    assert re.search(r'<option value="false"[^>]*selected', flat)
    assert 'value="2"' in _field_tag(flat, "pet_count")
    assert 'value="2026-02-01"' in _field_tag(flat, "license_date")
    wrapped = _post(client, "resources", action="continue", follow=True)
    assert _section_ids(wrapped.content.decode()) == ["fees"]


@pytest.mark.postgres
def test_a_save_that_reveals_questions_keeps_the_component_unfinished(
    client, synced
):
    _post(client, "fees", action="continue")
    _post(
        client, "interview-1", {"first_name": "Jane", "full_name": "Jane Doe"}
    )
    response = _post(client, "interview-2", {"licensed": "true"}, follow=True)
    assert _section_ids(response.content.decode()) == ["interview-2"]
    assert _field_tag(_flat(response), "vaccinated")
    response = _post(client, "interview-2", {"licensed": "false"}, follow=True)
    assert _section_ids(response.content.decode()) == ["interview-2"]
    assert not _field_tag(_flat(response), "vaccinated")


@pytest.mark.postgres
def test_post_ignores_a_variable_from_another_question_group(client, synced):
    selected = client.get(URL, {"component": "interview-2"})
    response = client.post(
        URL,
        {
            **PET_PAGE,
            "vet_name": "Dr. Vet",
            "component": "interview-2",
            "action": "save",
            "signature": selected.context["rendered_sections"][0].context[
                "signature"
            ],
            "as_of": _form_data(selected)["as_of"],
        },
    )
    assert response.status_code == 302
    assert "vet_name" not in _values()


@pytest.mark.postgres
def test_post_marks_saved_answers_reviewed(client, synced):
    evidence = {"quote": "I own a dog."}
    _store(client, "pet_kind", "dog", evidence=evidence)
    _store(client, "licensed", False, evidence={"quote": "No license yet."})
    before = VariableAnswer.objects.get(variable__name="pet_kind")
    _post(client, "interview-2", PET_PAGE)
    assert all(reviewed for _value, reviewed in _rows().values())
    unchanged = VariableAnswer.objects.get(variable__name="pet_kind")
    assert unchanged.evidence == evidence
    assert unchanged.updated_at == before.updated_at
    changed = VariableAnswer.objects.get(variable__name="licensed")
    assert changed.value is True
    assert changed.evidence is None
    assert "I own a dog." not in _flat(
        client.get(URL, {"component": "interview-2"})
    )


@pytest.mark.postgres
def test_post_decimal_number_stores_a_float_and_prefills_it(client, synced):
    # The assistant may store a float; the page must round-trip it rather
    # than reject a value the litigant never typed.
    _post(client, "interview-2", {"pet_count": "2.5"})
    assert _values()["pet_count"] == 2.5
    assert 'value="2.5"' in _field_tag(
        _flat(client.get(URL, {"component": "interview-2"})), "pet_count"
    )


@pytest.mark.postgres
def test_resaving_an_untouched_float_keeps_its_stored_value(client, synced):
    # The form shows 1e-05 as "0.00001"; posting that back unchanged must
    # not rewrite the answer, and must still mark it reviewed.
    _store(client, "pet_count", 1e-05)
    _post(client, "interview-2", {**PET_PAGE, "pet_count": "0.00001"})
    assert _rows()["pet_count"] == (1e-05, True)


@pytest.mark.postgres
def test_number_field_takes_any_step_so_a_stored_decimal_resubmits(
    client, synced
):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert 'step="any"' in _field_tag(flat, "pet_count")
    flat = _flat(client.get(URL, {"component": "interview-1"}))
    assert _field_tag(flat, "full_name")
    assert "step=" not in _field_tag(flat, "full_name")


@pytest.mark.postgres
def test_reposting_updates_the_same_answer_row(client, synced):
    _post(client, "interview-2", {"pet_kind": "dog"})
    _post(client, "interview-2", {"pet_kind": "cat"})
    answer = VariableAnswer.objects.get()
    assert answer.value == "cat"
    assert answer.reviewed


@pytest.mark.postgres
def test_post_ignores_names_that_are_not_asked(client, synced):
    # vaccinated is gated on licensed=True, which is not stored yet, and
    # not_a_variable is a stray key.
    _post(
        client,
        "interview-2",
        {"pet_kind": "dog", "vaccinated": "true", "not_a_variable": "x"},
    )
    assert _values() == {"pet_kind": "dog"}


@pytest.mark.postgres
def test_post_accepts_a_gated_name_once_its_gate_is_stored(client, synced):
    _post(client, "interview-2", {"licensed": "true"})
    _post(client, "interview-2", {"licensed": "true", "vaccinated": "false"})
    assert _values() == {"licensed": True, "vaccinated": False}


def _briefcase_names(client):
    groups = client.get(URL, follow=True).context["briefcase_groups"]
    return [a.variable.name for g in groups for a in g["answers"]]


@pytest.fixture
def signed_in(client):
    client.force_login(get_user_model().objects.create_user(username="u"))


@pytest.mark.postgres
def test_a_guest_sees_the_briefcase_sign_in_state_not_saved_facts(
    client, synced
):
    _store(client, "first_name", "Sandra")
    response = client.get(URL, follow=True)
    flat = _flat(response)
    assert response.context["briefcase_groups"] == []
    assert "Sign in to see your saved answers in one place." in flat
    assert f'href="/accounts/login/?next={URL}"' in flat
    assert "Sandra" not in flat


@pytest.mark.postgres
def test_a_signed_in_page_load_reads_the_answer_groups_once(
    client, synced, signed_in
):
    spy = mock.Mock(wraps=variable_answer_groups)
    with mock.patch.object(views_utils, "variable_answer_groups", spy):
        client.get(URL, {"component": "interview-1"})
    assert spy.call_count == 1


@pytest.mark.postgres
def test_flipping_a_gate_retains_hides_and_restores_the_answer(
    client, synced, signed_in
):
    _post(client, "interview-2", {"licensed": "true"})
    _post(client, "interview-2", {"licensed": "true", "vaccinated": "true"})
    assert "vaccinated" in _briefcase_names(client)
    _post(client, "interview-2", {"licensed": "false"})
    assert _values() == {"licensed": False, "vaccinated": True}
    assert "vaccinated" not in _briefcase_names(client)
    _post(client, "interview-2", {"licensed": "true"})
    assert "vaccinated" in _briefcase_names(client)
    assert _values()["vaccinated"] is True


@pytest.mark.postgres
def test_flipping_a_gate_keeps_a_dependent_posted_in_the_same_save(
    client, synced, signed_in
):
    _post(client, "interview-2", {"licensed": "true", "vaccinated": "true"})
    _post(client, "interview-2", {"licensed": "false", "vaccinated": "true"})
    assert _values() == {"licensed": False, "vaccinated": True}
    assert "vaccinated" not in _briefcase_names(client)


@pytest.mark.postgres
def test_an_unrelated_save_keeps_a_gated_fact_stored_before_its_gate(
    client, synced
):
    # The assistant may store a dependent before the gate is answered.
    _store(client, "vaccinated", True)
    _post(client, "interview-1", {"full_name": "Sandra Doe"})
    assert _values()["vaccinated"] is True


@pytest.mark.postgres
def test_post_empty_required_rerenders_in_place_with_aria_invalid(
    client, synced
):
    response = _post(
        client, "interview-1", {"first_name": "", "full_name": ""}
    )
    assert response.status_code == 200
    assert re.search(
        r'name="full_name"[^>]*aria-invalid="true"', _flat(response)
    )
    assert not VariableAnswer.objects.exists()


@pytest.mark.postgres
def test_partial_save_reveals_questions_alongside_invalid_fields(
    client, synced
):
    response = _post(client, "interview-2", {**PET_PAGE, "pet_count": "two"})
    assert response.status_code == 200
    flat = _flat(response)
    assert "Enter a number" in flat
    assert _field_tag(flat, "vaccinated")
    assert 'aria-invalid="true"' in _field_tag(flat, "pet_count")
    assert _values() == {"pet_kind": "dog", "licensed": True}


@pytest.mark.postgres
def test_an_error_on_a_field_the_same_save_hides_is_dropped_not_lost(
    client, synced
):
    # The flipped gate hides vaccinated, so its error has nowhere to show;
    # the save lands and the page says so instead of reloading in silence.
    _post(client, "interview-2", {"licensed": "true"})
    response = _post(
        client,
        "interview-2",
        {"licensed": "false", "vaccinated": "maybe"},
        follow=True,
    )
    assert response.redirect_chain == [
        (f"{URL}?component=interview-2#interview-2", 302)
    ]
    assert 'x-data="saveStatus" data-text="Saved"' in response.content.decode()
    assert _values() == {"licensed": False}


@pytest.mark.postgres
def test_post_choice_outside_list_is_rejected_not_stored(client, synced):
    response = _post(client, "interview-2", {**PET_PAGE, "pet_kind": "bird"})
    assert response.status_code == 200
    assert '<option value="bird" selected>' in response.content.decode()
    assert "pet_kind" not in _values()


@pytest.mark.postgres
def test_post_unparseable_date_soft_gates_instead_of_erroring(client, synced):
    response = _post(client, "interview-2", {"license_date": "01/02/2026"})
    assert response.status_code == 200
    assert re.search(
        r'name="license_date"[^>]*aria-invalid="true"', _flat(response)
    )
    assert not VariableAnswer.objects.exists()
    assert not any(
        message.level == messages.SUCCESS
        for message in response.context["messages"]
    )
    assert not SAVE_STATUS_RE.search(_flat(response))


@pytest.mark.postgres
def test_post_persists_stripped_value(client, synced):
    _post(
        client, "interview-1", {"full_name": "  Jane Doe ", "first_name": ""}
    )
    assert _values() == {"full_name": "Jane Doe"}


@pytest.mark.postgres
def test_a_stored_protected_field_renders_without_required(client, synced):
    # An existing answer can be erased, even if it must be answered later.
    assert re.search(
        r"\brequired\b",
        _field_tag(
            _flat(client.get(URL, {"component": "interview-1"})), "first_name"
        ),
    )
    _post(
        client,
        "interview-1",
        {"first_name": "Sandra", "full_name": "Sandra Doe"},
    )
    assert not re.search(
        r"\brequired\b",
        _field_tag(
            _flat(client.get(URL, {"component": "interview-1"})), "first_name"
        ),
    )


@pytest.mark.postgres
def test_guided_confirmation_uses_the_displayed_value_and_keeps_edits_separate(
    synced,
):
    client = Client(enforce_csrf_checks=True)
    _store(client, "first_name", "Sandra")
    page = client.get(URL, {"component": "interview-1"})
    form = {
        **_form_data(page),
        "confirm_field": "first_name",
        "first_name": "Sandra",
        "full_name": "Unsaved",
    }
    _store(client, "first_name", "Alex")
    response = client.post(URL, form)
    assert _rows() == {"first_name": ("Alex", False)}
    assert "Kept newer saved answers" in _flat(response)
    assert 'data-confirmed-field="first_name"' not in _flat(response)
    assert "open" in _saved_disclosure(_flat(response), "first_name")[0]
    assert not FlowViewState.objects.exists()
    response = client.post(
        URL,
        {
            **_form_data(response),
            "confirm_field": "first_name",
            "first_name": "Alex",
        },
        follow=True,
    )
    assert _rows() == {"first_name": ("Alex", True)}
    assert _section_ids(response.content.decode()) == ["interview-1"]
    assert not FlowViewState.objects.exists()
    response = _post(
        client,
        "interview-1",
        {"first_name": "Alex", "full_name": "Alex Doe"},
        follow=True,
    )
    assert _section_ids(response.content.decode()) == ["interview-2"]


@pytest.mark.postgres
def test_blank_optional_field_clears_its_answer(client, synced):
    _post(client, "interview-2", PET_PAGE)
    _post(client, "interview-2", {**PET_PAGE, "pet_count": ""})
    assert _values()["pet_count"] is None


@pytest.mark.postgres
def test_a_cleared_field_stays_blank_instead_of_showing_its_default(
    client, synced
):
    # Otherwise the next save of the page posts the default back as a
    # reviewed fact the litigant had removed.
    _post(client, "interview-2", PET_PAGE)
    _post(client, "interview-2", {**PET_PAGE, "pet_kind": ""})
    assert _values()["pet_kind"] is None
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert not re.search(r'<option value="cat"[^>]*selected', flat)


# --- save confirmation ------------------------------------------------------

SAVE_STATUS_RE = re.compile(
    r'<header\b.*?x-data="saveStatus" data-text="Saved"'
)


@pytest.mark.postgres
def test_a_plain_save_shows_the_header_status_and_no_toast(client, synced):
    flat = _flat(
        _post(client, "interview-2", {"pet_kind": "dog"}, follow=True)
    )
    assert SAVE_STATUS_RE.search(flat)
    assert "Saved." not in flat
    assert "For your privacy" not in flat


@pytest.mark.postgres
def test_post_of_a_protected_answer_explains_how_to_review_it(client, synced):
    flat = _flat(
        _post(
            client,
            "interview-1",
            {"first_name": "Sandra", "full_name": "Sandra Doe"},
            follow=True,
        )
    )
    assert re.search(r'<div role="status"[^>]*>\s*Saved\. Use Show', flat)
    assert 'role="alert"' not in flat
    assert not SAVE_STATUS_RE.search(flat)


@pytest.mark.postgres
def test_a_save_that_reveals_a_question_says_so_in_a_toast(client, synced):
    flat = _flat(
        _post(client, "interview-2", {"licensed": "true"}, follow=True)
    )
    assert "More questions are available" in flat
    assert not SAVE_STATUS_RE.search(flat)
    flat = _flat(
        _post(client, "interview-2", {"licensed": "false"}, follow=True)
    )
    assert SAVE_STATUS_RE.search(flat)
    assert "More questions are available" not in flat


@pytest.mark.postgres
def test_the_gate_question_carries_the_more_questions_hint(client, synced):
    flat = _flat(client.get(URL, {"component": "interview-2"}))
    assert re.search(
        r'<p id="licensed-help"[^>]*>[^<]*more questions may appear', flat
    )
    assert not re.search(r'<p id="pet_kind-help"', flat)
