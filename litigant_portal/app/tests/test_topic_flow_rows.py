"""Tests for ``topic_flow/rows.py``: the guided page built from TopicFlow
rows (#1016).

Every test here is DB-free and runs in the fast suite: rows are unsaved
model instances built in memory. The view tests that drive these through
the page live in ``test_topic_flow_rows_view.py``.
"""

import re
from datetime import UTC, date, datetime

import pytest
from django.test import RequestFactory
from django_cotton.utils import render_component

from litigant_portal.app.models import (
    Contact,
    Form,
    Resource,
    Topic,
    TopicFlow,
    TopicFlowDeadline,
    TopicFlowFormCondition,
    TopicFlowInterviewPage,
    TopicFlowInterviewVariable,
    TopicFlowSection,
    Variable,
)
from litigant_portal.app.topic_flow import rows
from litigant_portal.app.topic_flow.rows import RenderedSection
from litigant_portal.state.models import (
    VariableDataType,
)
from litigant_portal.state.projector import project
from litigant_portal.state.rules import LAYOUT_BLOCKS
from litigant_portal.state.selectors import (
    FlowStateType,
    court_rules,
    flow_layout,
)
from litigant_portal.state.types import FactType, StateType

FACT_GATHER = "cotton/molecules/flow_section_fact_gather.html"


def _render_flow(flow, sections, pages, answers, errors=None, **kwargs):
    # Exercise the real rules adapter and projector with prefetched rows.
    flow.topic = Topic(
        court=kwargs.get("court", ""), slug=kwargs.get("topic", "")
    )
    flow.slug = kwargs.get("role", "")
    flow._prefetched_objects_cache = {
        "sections": sections,
        "interview_pages": [p for p, _ in pages],
        "form_conditions": kwargs.get("form_conditions", []),
        "deadlines": kwargs.get("deadlines", []),
    }
    variables = {name: Variable(name=name) for name in answers}
    for page, placed in pages:
        page._prefetched_objects_cache = {
            "variables": [
                TopicFlowInterviewVariable(variable=v) for v in placed
            ]
        }
        variables.update({v.name: v for v in placed})
    state = StateType(
        flow_id=flow.pk,
        facts={
            name: FactType(
                value=value, updated_at=datetime(2026, 11, 25, tzinfo=UTC)
            )
            for name, value in answers.items()
        },
    )
    contacts = kwargs.get("contacts", [])
    resources = kwargs.get("resources", [])
    rules = court_rules(
        flow=flow,
        variables=variables.values(),
        contacts=contacts,
        resources=resources,
    )
    current = FlowStateType(
        state,
        project(state, rules, date(2026, 11, 25)),
        variables,
        {},
        rules,
        contacts,
        resources,
    )
    return rows.render_flow(flow, current, errors)


def _section(key, heading="Heading", content="Body."):
    return TopicFlowSection(key=key, heading=heading, content=content)


def _variable(name, **fields):
    return Variable(name=name, **{"label": name.replace("_", " "), **fields})


SECTIONS = [
    _section("overview", "Overview", "Read this first."),
    _section("fees", "Fees", "Pay the fee."),
]

PET_CHOICES = [
    {"value": "dog", "label": "Dog"},
    {"value": "cat", "label": "Cat"},
]
FULL_NAME = _variable("full_name", required=True)
PET_KIND = _variable(
    "pet_kind", data_type=VariableDataType.CHOICE, choices=PET_CHOICES
)
LICENSED = _variable("licensed", data_type=VariableDataType.BOOLEAN)
VACCINATED = _variable(
    "vaccinated",
    data_type=VariableDataType.BOOLEAN,
    asked_when={"variable": LICENSED.name, "value": True},
)


# --- layout -----------------------------------------------------------------


def test_layout_falls_back_to_sections_then_blocks_when_empty():
    flow = TopicFlow(layout=[])
    assert flow_layout(flow, SECTIONS) == [
        "overview",
        "fees",
        *LAYOUT_BLOCKS,
    ]


def test_layout_is_used_as_stored_when_present():
    layout = ["packet", "fees", "interview", "overview"]
    flow = TopicFlow(layout=layout)
    assert flow_layout(flow, SECTIONS) == layout


# --- render_flow ------------------------------------------------------------


def test_render_flow_gives_one_info_section_per_key_in_layout_order():
    flow = TopicFlow(layout=["fees", "overview"])
    rendered = _render_flow(flow, SECTIONS, [], {})
    assert all(isinstance(r, RenderedSection) for r in rendered)
    assert [r.anchor_id for r in rendered] == ["fees", "overview"]
    assert [r.heading for r in rendered] == ["Fees", "Overview"]
    assert [r.context["body"] for r in rendered] == [
        "Pay the fee.",
        "Read this first.",
    ]
    assert rendered[0].template == "cotton/molecules/flow_section_info.html"


# --- contacts and resources blocks ------------------------------------------

URL_PARTS = {"court": "alpha", "topic": "pets", "role": "standard"}
CONTACTS = [
    Contact(key="clerk", name="Clerk of Court", phone="555-1234"),
    Contact(key="aid", name="Legal Aid", hours="9-4 M-F"),
]
RESOURCES = [
    Resource(key="self-help", label="Self Help", url="https://help.example"),
    Resource(
        key="rules", label="Rules", url="https://rules.example", note="Ch. 3"
    ),
]


def test_render_flow_lists_court_resources_under_the_resources_block():
    flow = TopicFlow(layout=["resources"])
    (section,) = _render_flow(
        flow, [], [], {}, resources=RESOURCES, **URL_PARTS
    )
    assert section.anchor_id == "resources"
    assert section.heading == rows.BLOCK_HEADINGS["resources"]
    assert section.template == "cotton/molecules/flow_section_resources.html"
    assert section.context == {
        "resources": [
            {
                "id": "self-help",
                "label": "Self Help",
                "url": "https://help.example",
                "note": "",
            },
            {
                "id": "rules",
                "label": "Rules",
                "url": "https://rules.example",
                "note": "Ch. 3",
            },
        ]
    }


def test_render_flow_lists_court_contacts_with_the_download_id():
    flow = TopicFlow(layout=["contacts"])
    (section,) = _render_flow(flow, [], [], {}, contacts=CONTACTS, **URL_PARTS)
    assert section.anchor_id == "contacts"
    assert section.heading == rows.BLOCK_HEADINGS["contacts"]
    assert section.template == "cotton/molecules/flow_section_vcf.html"
    assert [c["id"] for c in section.context["contacts"]] == ["clerk", "aid"]
    assert section.context["contacts"][1]["hours"] == "9-4 M-F"
    assert {k: section.context[k] for k in ("court", "topic", "role")} == (
        URL_PARTS
    )
    assert section.context["output_id"] == "contacts"


@pytest.mark.parametrize(
    "row",
    [
        Contact(name="Bailiff"),
        Resource(label="Statutes", url="https://law.example"),
        TopicFlowDeadline(label="Answer due"),
    ],
    ids=["contact", "resource", "deadline"],
)
def test_a_row_without_a_key_is_referenced_by_its_id(row):
    # A row synced before keys existed and adopted by no authored entry
    # keeps a blank key; the vCard and calendar UIDs must still be distinct.
    assert row.ref == str(row.pk)
    row.key = "clerk"
    assert row.ref == "clerk"


def test_render_flow_skips_contacts_and_resources_blocks_when_empty():
    flow = TopicFlow(layout=["overview", "contacts", "resources"])
    rendered = _render_flow(flow, SECTIONS[:1], [], {}, **URL_PARTS)
    assert [r.anchor_id for r in rendered] == ["overview"]


# --- packet -----------------------------------------------------------------

PETITION = Form(
    slug="petition", name="Petition", url="https://x.example/p.pdf"
)
CHECKLIST = Form(slug="checklist", name="Checklist")
WAIVER = Form(slug="waiver", name="Fee waiver")


def _condition(form, variable=None, operator="equals", value=None):
    return TopicFlowFormCondition(
        form=form,
        when=(
            {"variable": variable.name, "value": value, "operator": operator}
            if variable is not None
            else None
        ),
    )


def test_render_flow_packet_lists_the_forms_without_an_interview_button():
    flow = TopicFlow(layout=["packet"])
    conditions = [_condition(PETITION), _condition(CHECKLIST)]
    (section,) = _render_flow(
        flow, [], [], {}, form_conditions=conditions, **URL_PARTS
    )
    assert section.anchor_id == "packet"
    assert section.heading == rows.BLOCK_HEADINGS["packet"]
    assert section.template == "cotton/molecules/flow_section_packet.html"
    assert section.context == {
        "forms": [
            {"name": "Petition", "url": "https://x.example/p.pdf"},
            {"name": "Checklist", "url": ""},
        ],
        "interview_available": False,
        "prefill_available": False,
        **URL_PARTS,
    }


def test_packet_offers_the_interview_only_with_a_reference_and_a_docassemble(
    settings,
):
    # Same rule as the content renderer: both the row's reference and a
    # configured docassemble, else a plain form list.
    conditions = [_condition(PETITION)]
    with_reference = TopicFlow(
        layout=["packet"], interview_reference="docassemble.x:q.yml"
    )

    def available(flow):
        (section,) = _render_flow(
            flow, [], [], {}, form_conditions=conditions, **URL_PARTS
        )
        return section.context["interview_available"]

    settings.DOCASSEMBLE_BASE_URL = "https://da.example.gov/interview"
    settings.DOCASSEMBLE_PUBLIC_URL = None
    assert available(with_reference) is True
    assert available(TopicFlow(layout=["packet"])) is False
    settings.DOCASSEMBLE_BASE_URL = None
    assert available(with_reference) is False


def test_packet_prefill_needs_an_interview_and_a_prefill_map(settings):
    conditions = [_condition(PETITION)]
    reference = "docassemble.x:q.yml"
    mapped = TopicFlow(
        layout=["packet"],
        interview_reference=reference,
        interview_prefill={"full_name": "petitioner_name"},
    )
    unmapped = TopicFlow(layout=["packet"], interview_reference=reference)

    def available(flow):
        (section,) = _render_flow(
            flow, [], [], {}, form_conditions=conditions, **URL_PARTS
        )
        return section.context["prefill_available"]

    settings.DOCASSEMBLE_BASE_URL = "https://da.example.gov/interview"
    settings.DOCASSEMBLE_PUBLIC_URL = None
    assert available(mapped) is True
    assert available(unmapped) is False
    settings.DOCASSEMBLE_BASE_URL = None
    assert available(mapped) is False


def test_packet_with_a_handoff_renders_for_the_button_alone(settings):
    # Every form gated and unmet, but the interview still fills them, so
    # the block must not hide the button with the list.
    flow = TopicFlow(
        layout=["packet"], interview_reference="docassemble.x:q.yml"
    )
    gated = [_condition(WAIVER, LICENSED, "equals", True)]
    settings.DOCASSEMBLE_BASE_URL = "https://da.example.gov/interview"
    settings.DOCASSEMBLE_PUBLIC_URL = None
    (section,) = _render_flow(
        flow, [], [], {}, form_conditions=gated, **URL_PARTS
    )
    assert section.context["forms"] == []
    assert section.context["interview_available"] is True

    settings.DOCASSEMBLE_BASE_URL = None
    assert (
        _render_flow(flow, [], [], {}, form_conditions=gated, **URL_PARTS)
        == []
    )


def test_render_flow_skips_the_packet_block_without_forms():
    flow = TopicFlow(layout=["overview", "packet"])
    assert [
        r.anchor_id
        for r in _render_flow(flow, SECTIONS[:1], [], {}, **URL_PARTS)
    ] == ["overview"]
    # Every form conditional and unmet is the same as no forms at all.
    gated = [_condition(WAIVER, LICENSED, "equals", True)]
    assert [
        r.anchor_id
        for r in _render_flow(
            flow, SECTIONS[:1], [], {}, form_conditions=gated, **URL_PARTS
        )
    ] == ["overview"]


# --- calendar ---------------------------------------------------------------

LICENSE_DATE_VAR = _variable("license_date", data_type=VariableDataType.DATE)
RENEWAL = TopicFlowDeadline(
    key="renewal",
    label="License renewal due",
    description="One year on.",
    offset_days=365,
    offset_from=LICENSE_DATE_VAR,
)
INSPECTION = TopicFlowDeadline(
    key="inspection",
    label="Inspection",
    offset_days=30,
    offset_from=LICENSE_DATE_VAR,
)


def test_render_flow_calendar_has_dates_only_once_a_date_is_stored():
    flow = TopicFlow(layout=["calendar"])
    (pending,) = _render_flow(
        flow, [], [], {}, deadlines=[RENEWAL], **URL_PARTS
    )
    assert pending.anchor_id == "calendar"
    assert pending.heading == rows.BLOCK_HEADINGS["calendar"]
    assert pending.template == "cotton/molecules/flow_section_ics.html"
    assert pending.context["has_dates"] is False
    assert pending.context["deadlines"] == [
        {
            "label": "License renewal due",
            "description": "One year on.",
            "date_display": None,
            "date_iso": None,
        }
    ]
    assert pending.context["output_id"] == "calendar"
    assert {k: pending.context[k] for k in ("court", "topic", "role")} == (
        URL_PARTS
    )

    (stored,) = _render_flow(
        flow,
        [],
        [],
        {"license_date": "2026-02-01"},
        deadlines=[RENEWAL],
        **URL_PARTS,
    )
    assert stored.context["has_dates"] is True
    assert stored.context["deadlines"][0]["date_iso"] == "2027-02-01"
    assert (
        stored.context["deadlines"][0]["date_display"]
        == "Monday, February 1, 2027"
    )


def test_render_flow_skips_the_calendar_block_without_deadlines():
    flow = TopicFlow(layout=["overview", "calendar"])
    rendered = _render_flow(flow, SECTIONS[:1], [], {}, **URL_PARTS)
    assert [r.anchor_id for r in rendered] == ["overview"]


def test_interview_block_expands_to_one_section_per_page_in_order():
    flow = TopicFlow(layout=["interview", "overview"])
    pages = [
        (
            TopicFlowInterviewPage(title="About you", description="Who."),
            [FULL_NAME],
        ),
        (TopicFlowInterviewPage(title="Your pet"), [PET_KIND]),
    ]
    rendered = _render_flow(flow, SECTIONS[:1], pages, {})
    assert [r.anchor_id for r in rendered] == [
        "interview-1",
        "interview-2",
        "overview",
    ]
    assert [r.heading for r in rendered[:2]] == ["About you", "Your pet"]
    assert all(r.template == FACT_GATHER for r in rendered[:2])
    assert rendered[0].context["description"] == "Who."
    assert [q["id"] for q in rendered[1].context["questions"]] == ["pet_kind"]


def test_section_without_a_key_gets_a_positional_anchor():
    # The schema requires a key, but an older or admin-edited row may lack
    # one; an empty id would send the left-region link to the page top.
    sections = [*SECTIONS, _section("", "Untitled", "Anything.")]
    assert flow_layout(TopicFlow(layout=[]), sections)[:3] == [
        "overview",
        "fees",
        "section-3",
    ]
    rendered = _render_flow(TopicFlow(layout=[]), sections, [], {})
    assert rendered[2].anchor_id == "section-3"
    assert rendered[2].heading == "Untitled"


def test_render_flow_leaves_out_a_layout_name_the_schema_would_reject():
    # Only an admin edit to the layout column can get here; a 500 for every
    # visitor is the wrong answer to a typo.
    flow = TopicFlow(layout=["overview", "stray", "fees"])
    rendered = _render_flow(flow, SECTIONS, [], {})
    assert [r.anchor_id for r in rendered] == ["overview", "fees"]


# --- gating -----------------------------------------------------------------


def test_ungated_variable_is_always_asked():
    assert LICENSED.is_asked({}) is True


def test_gated_variable_is_asked_only_when_the_gate_answer_matches():
    assert VACCINATED.is_asked({"licensed": True}) is True
    assert VACCINATED.is_asked({"licensed": False}) is False


def test_gated_variable_is_hidden_while_the_gate_is_unanswered():
    assert VACCINATED.is_asked({}) is False


def test_a_gate_question_says_more_questions_may_appear_after_saving():
    questions = {
        q["id"]: q
        for q in rows.page_questions(
            [LICENSED, VACCINATED, PET_KIND], {"licensed": True}, {"licensed"}
        )
    }
    assert questions["licensed"]["help_text"] == rows.GATE_HINT
    assert questions["vaccinated"]["help_text"] == ""
    assert questions["pet_kind"]["help_text"] == ""


def test_the_gate_hint_follows_the_gate_questions_own_help_text():
    gate = _variable(
        "licensed", data_type=VariableDataType.BOOLEAN, help_text="Yes or no."
    )
    (question,) = rows.page_questions([gate], {}, {"licensed"})
    assert question["help_text"] == f"Yes or no. {rows.GATE_HINT}"


def test_gate_names_spans_every_page():
    pages = [
        (TopicFlowInterviewPage(title="A"), [LICENSED]),
        (TopicFlowInterviewPage(title="B"), [VACCINATED, PET_KIND]),
    ]
    assert rows.gate_names(pages) == {"licensed"}


def test_a_gate_on_an_earlier_page_than_its_dependents_still_carries_the_hint():
    flow = TopicFlow(layout=["interview"])
    pages = [
        (TopicFlowInterviewPage(title="A"), [LICENSED]),
        (TopicFlowInterviewPage(title="B"), [VACCINATED]),
    ]
    (first,) = _render_flow(flow, [], pages, {})
    (question,) = first.context["questions"]
    assert question["help_text"] == rows.GATE_HINT


# --- questions --------------------------------------------------------------


def _question(variable, answers=None):
    (question,) = rows.page_questions([variable], answers or {})
    return question


@pytest.mark.parametrize(
    ("data_type", "expected"),
    [
        (VariableDataType.TEXT, "text"),
        (VariableDataType.DATE, "date"),
        (VariableDataType.DATETIME, "datetime-local"),
        (VariableDataType.NUMBER, "number"),
        (VariableDataType.CHOICE, "choice"),
        (VariableDataType.BOOLEAN, "boolean"),
    ],
    ids=[
        "text-is-text-input",
        "date-is-date-input",
        "datetime-is-datetime-local-input",
        "number-is-number-input",
        "choice-is-select",
        "boolean-is-yes-no-select",
    ],
)
def test_question_type_follows_the_data_type(data_type, expected):
    question = _question(_variable("fact", data_type=data_type))
    assert question["type"] == expected


def test_number_question_takes_any_step_and_the_others_take_none():
    number = _variable("count", data_type=VariableDataType.NUMBER)
    assert _question(number)["step"] == "any"
    assert _question(FULL_NAME)["step"] == ""


def test_number_question_pattern_matches_the_server_rule():
    # type=number step=any accepts .5 and 1e3, which _NUMBER rejects, and
    # the pattern attribute is ignored on type=number. The field is text
    # with that pattern; step stays any so a stored decimal still submits.
    number = _question(_variable("count", data_type=VariableDataType.NUMBER))
    assert number["type"] == "number"
    assert number["pattern"] == rows._NUMBER.pattern
    assert number["inputmode"] == "decimal"
    assert _question(FULL_NAME)["pattern"] == ""
    assert _question(FULL_NAME)["inputmode"] == ""

    html = render_component(
        RequestFactory().get("/"),
        "molecules.flow-answer",
        {"question": number, "as_of": "2026-01-01T00:00:00+00:00"},
    )
    tag = re.search(r'<input\b[^>]*\bname="count"[^>]*>', html, re.DOTALL)
    assert tag, html
    field = tag.group(0)
    assert 'type="text"' in field
    assert 'step="any"' in field
    assert 'inputmode="decimal"' in field
    assert f'pattern="{rows._NUMBER.pattern}"' in field
    assert len(re.findall(r"\bpattern=", field)) == 1
    assert len(re.findall(r"\bstep=", field)) == 1
    assert len(re.findall(r"\binputmode=", field)) == 1


def test_question_carries_the_glossary_metadata():
    question = _question(
        _variable(
            "pet_kind",
            label="Kind of pet",
            help_text="Dogs and cats only.",
            data_type=VariableDataType.CHOICE,
            choices=PET_CHOICES,
        )
    )
    assert question["label"] == "Kind of pet"
    assert question["help_text"] == "Dogs and cats only."
    assert question["required"] is False
    assert question["choices"] == PET_CHOICES


def test_question_text_is_asked_over_the_label_when_authored():
    variable = _variable(
        "convicted",
        label="Convicted",
        question="Have you ever been convicted of a crime?",
    )
    assert (
        _question(variable)["label"]
        == "Have you ever been convicted of a crime?"
    )


def test_boolean_question_offers_yes_and_no():
    question = _question(LICENSED)
    assert [c["value"] for c in question["choices"]] == ["true", "false"]
    assert [str(c["label"]) for c in question["choices"]] == ["Yes", "No"]


def test_question_value_prefers_the_stored_answer_over_the_default():
    variable = _variable(
        "pet_kind",
        data_type=VariableDataType.CHOICE,
        choices=PET_CHOICES,
        default="cat",
    )
    assert _question(variable, {"pet_kind": "dog"})["value"] == "dog"


def test_question_value_falls_back_to_the_default():
    variable = _variable(
        "pet_kind",
        data_type=VariableDataType.CHOICE,
        choices=PET_CHOICES,
        default="cat",
    )
    assert _question(variable)["value"] == "cat"
    assert _question(PET_KIND)["value"] == ""


def test_a_cleared_answer_renders_blank_not_the_default():
    variable = _variable(
        "pet_kind",
        data_type=VariableDataType.CHOICE,
        choices=PET_CHOICES,
        default="cat",
    )
    (question,) = rows.page_questions([variable], {}, cleared={"pet_kind"})
    assert question["value"] == ""


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(True, "true"), (False, "false"), (3, "3"), ("2026-03-15", "2026-03-15")],
    ids=["true", "false", "number", "date"],
)
def test_question_value_is_the_form_string_of_the_stored_answer(
    stored, expected
):
    variable = _variable("fact")
    assert _question(variable, {"fact": stored})["value"] == expected


@pytest.mark.parametrize(
    ("data_type", "stored", "expected"),
    [
        (VariableDataType.DATE, "20260315", "2026-03-15"),
        (VariableDataType.DATETIME, "2026-03-15T09:30:00", "2026-03-15T09:30"),
        (
            VariableDataType.DATETIME,
            "2026-03-15 09:30+02:00",
            "2026-03-15T09:30",
        ),
        (VariableDataType.DATETIME, "2026-03-15", "2026-03-15T00:00"),
    ],
    ids=[
        "date-basic-form",
        "datetime-seconds",
        "datetime-offset",
        "date-only",
    ],
)
def test_a_stored_date_renders_in_the_inputs_own_format(
    data_type, stored, expected
):
    # Another writer may store any ISO form the validator accepts; the
    # input shows only one, and a blank would be erased on the next save.
    variable = _variable("fact", data_type=data_type)
    assert _question(variable, {"fact": stored})["value"] == expected


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(1e-05, "0.00001"), (1e20, "100000000000000000000"), (2.5, "2.5")],
    ids=["small", "large", "plain"],
)
def test_a_stored_float_renders_in_full_not_in_exponent_form(stored, expected):
    # str(1e-05) is "1e-05", which the number rule rejects on resubmit.
    variable = _variable("fact", data_type=VariableDataType.NUMBER)
    assert _question(variable, {"fact": stored})["value"] == expected


@pytest.mark.parametrize(
    ("data_type", "stored"),
    [
        (VariableDataType.DATE, "March 15, 2026"),
        (VariableDataType.DATE, ["2026-03-15"]),
        (VariableDataType.DATETIME, "yesterday"),
    ],
    ids=["date-prose", "date-not-a-string", "datetime-prose"],
)
def test_an_unparseable_stored_date_still_renders(data_type, stored):
    # Nothing re-validates stored answers when the glossary changes a
    # variable's type, so the page must not 500 on a value it can't parse.
    variable = _variable("fact", data_type=data_type)
    assert _question(variable, {"fact": stored})["value"] == str(stored)


def test_private_question_supplies_its_value_and_marks_it_for_masking():
    first_name = _variable("first_name", is_private=True)
    question = _question(first_name, {"first_name": "Sandra"})
    assert question["value"] == "Sandra"
    assert question["saved"] is True
    assert _question(first_name)["saved"] is False


def test_the_glossary_flag_decides_privacy_not_the_variable_name():
    # ``first_name`` is private in the real glossary; the page reads the row.
    first_name = _variable("first_name")
    assert _question(first_name, {"first_name": "Sandra"})["value"] == "Sandra"


def test_a_stored_private_field_allows_explicit_clearing():
    first_name = _variable("first_name", required=True, is_private=True)
    assert _question(first_name)["required"] is True
    assert _question(first_name, {"first_name": "Sandra"})["required"] is False


# --- coercion ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("data_type", "raw", "expected"),
    [
        (VariableDataType.TEXT, "  Jane ", "Jane"),
        (VariableDataType.TEXT, "   ", None),
        (VariableDataType.NUMBER, " 3 ", 3),
        (VariableDataType.NUMBER, "7", 7),
        (VariableDataType.NUMBER, " -3 ", -3),
        (VariableDataType.NUMBER, "2.5", 2.5),
        (VariableDataType.BOOLEAN, "true", True),
        (VariableDataType.BOOLEAN, "false", False),
        (VariableDataType.DATE, "2026-02-01", "2026-02-01"),
        (VariableDataType.CHOICE, "dog ", "dog"),
    ],
    ids=[
        "text-strips",
        "blank-is-none",
        "number-int",
        "number-digits",
        "number-negative",
        "number-decimal",
        "boolean-true",
        "boolean-false",
        "date-stays-string",
        "choice-strips",
    ],
)
def test_coerce_value(data_type, raw, expected):
    value = rows.coerce_value(_variable("fact", data_type=data_type), raw)
    assert value == expected
    assert type(value) is type(expected)


@pytest.mark.parametrize(
    ("data_type", "raw"),
    [
        (VariableDataType.NUMBER, "ten"),
        (VariableDataType.NUMBER, "2."),
        (VariableDataType.NUMBER, ".5"),
        (VariableDataType.NUMBER, "nan"),
        (VariableDataType.NUMBER, "inf"),
        (VariableDataType.NUMBER, "1_000"),
        (VariableDataType.NUMBER, "1e3"),
        (VariableDataType.NUMBER, "9" * 400 + ".0"),
        (VariableDataType.BOOLEAN, "maybe"),
    ],
    ids=[
        "number-rejects-letters",
        "number-rejects-a-trailing-point",
        "number-rejects-a-leading-point",
        "number-rejects-nan",
        "number-rejects-inf",
        "number-rejects-underscores",
        "number-rejects-exponent",
        "number-rejects-a-decimal-that-overflows",
        "boolean-rejects-other",
    ],
)
def test_coerce_value_rejects_what_the_type_cannot_hold(data_type, raw):
    with pytest.raises(ValueError):
        rows.coerce_value(_variable("fact", data_type=data_type), raw)


# --- unchanged answers ------------------------------------------------------

BY_NAME = {
    "when": _variable("when", data_type=VariableDataType.DATETIME),
    "pet_count": _variable("pet_count", data_type=VariableDataType.NUMBER),
    "secret": _variable("secret", is_private=True),
}


def _restored(submitted, answers):
    valid = {
        name: rows.coerce_value(BY_NAME[name], raw)
        for name, raw in submitted.items()
    }
    return rows.restore_unchanged(BY_NAME, submitted, answers, valid)


def test_an_unchanged_datetime_re_saves_its_stored_zone_and_seconds():
    stored = {"when": "2026-03-15T15:00:00+00:00"}
    assert _restored({"when": "2026-03-15T15:00"}, stored) == stored


def test_an_unchanged_float_re_saves_its_stored_type():
    assert _restored({"pet_count": "2.5"}, {"pet_count": 2.5}) == {
        "pet_count": 2.5
    }
    assert _restored({"pet_count": "2"}, {"pet_count": 2.0}) == {
        "pet_count": 2
    }


def test_a_changed_value_is_written_as_posted():
    stored = {"when": "2026-03-15T15:00:00+00:00"}
    assert _restored({"when": "2026-03-16T15:00"}, stored) == {
        "when": "2026-03-16T15:00"
    }


def test_a_first_answer_is_written_as_posted():
    assert _restored({"when": "2026-03-15T15:00"}, {}) == {
        "when": "2026-03-15T15:00"
    }


def test_a_private_value_can_be_preserved_or_explicitly_cleared():
    assert _restored({"secret": "x"}, {"secret": "x"}) == {"secret": "x"}
    assert _restored({"secret": ""}, {"secret": "x"}) == {"secret": None}


@pytest.mark.parametrize(
    ("data_type", "stored"),
    [
        (VariableDataType.DATETIME, "2026-03-15T15:00:12+00:00"),
        (VariableDataType.DATE, "2026-03-15"),
        (VariableDataType.NUMBER, 2.0),
        (VariableDataType.BOOLEAN, False),
    ],
)
def test_an_unchanged_masked_value_preserves_its_stored_representation(
    data_type, stored
):
    variable = _variable("private_value", data_type=data_type, is_private=True)
    raw = _question(variable, {variable.name: stored})["value"]
    result = rows.restore_unchanged(
        {variable.name: variable},
        {variable.name: raw},
        {variable.name: stored},
        {variable.name: rows.coerce_value(variable, raw)},
    )[variable.name]
    assert result == stored
    assert type(result) is type(stored)


# --- validation -------------------------------------------------------------

COUNT = _variable("pet_count", data_type=VariableDataType.NUMBER)
LICENSE_DATE = _variable("license_date", data_type=VariableDataType.DATE)
VARIABLES = [FULL_NAME, PET_KIND, LICENSED, COUNT, LICENSE_DATE]


@pytest.mark.parametrize(
    ("submitted", "expected"),
    [
        ({"full_name": "  "}, {"full_name": [rows.REQUIRED_ERROR]}),
        ({"pet_kind": ""}, {}),
        ({"pet_kind": "bird"}, {"pet_kind": [rows.INVALID_CHOICE_ERROR]}),
        ({"pet_kind": " dog "}, {}),
        (
            {"license_date": "01/02/2026"},
            {"license_date": [rows.INVALID_DATE_ERROR]},
        ),
        ({"license_date": "2026-02-01"}, {}),
        ({"pet_count": "ten"}, {"pet_count": [rows.INVALID_NUMBER_ERROR]}),
        ({"pet_count": "2"}, {}),
        ({"licensed": "maybe"}, {"licensed": [rows.INVALID_CHOICE_ERROR]}),
        ({"pet_kind": "dog"}, {}),
    ],
    ids=[
        "required-blank-errors",
        "optional-blank-ok",
        "choice-outside-list-errors",
        "choice-is-checked-stripped",
        "bad-date-errors",
        "iso-date-ok",
        "bad-number-errors",
        "number-ok",
        "bad-boolean-errors",
        "not-submitted-is-skipped",
    ],
)
def test_parse_answers(submitted, expected):
    # The last case leaves the required full_name out of the submission: a
    # field from a page that was not posted is not an error.
    _, errors = rows.parse_answers(VARIABLES, submitted)
    assert errors == expected


def test_a_blank_kept_protected_field_is_not_a_missing_required_answer():
    first_name = _variable("first_name", required=True)
    blank = {"first_name": ""}
    assert rows.parse_answers([first_name], blank) == (
        {},
        {"first_name": [rows.REQUIRED_ERROR]},
    )
    assert rows.parse_answers([first_name], blank, {"first_name"}) == (
        {"first_name": None},
        {},
    )


# --- redirect anchor --------------------------------------------------------


# --- errors on the re-render ------------------------------------------------


def test_errors_land_on_their_question_and_focus_the_first_invalid_one():
    flow = TopicFlow(layout=["interview"])
    pages = [(TopicFlowInterviewPage(title="A"), [FULL_NAME, PET_KIND])]
    errors = {"pet_kind": [rows.INVALID_CHOICE_ERROR]}
    (section,) = _render_flow(flow, [], pages, {}, errors)
    full_name, pet_kind = section.context["questions"]
    assert full_name["errors"] == [] and full_name["autofocus"] is False
    assert pet_kind["errors"] == [rows.INVALID_CHOICE_ERROR]
    assert pet_kind["autofocus"] is True
