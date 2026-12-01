"""The briefcase panel's grouping selector and its chat-page context.

The panel shows an identity's stored facts grouped for reading. Grouping is
derived from each answered variable's own interview placement, not from an
"active flow" — the chat page has no flow server-side, so a placement-driven
grouping is the only one available without a model change.

The private-fact tests render the molecule through the chat page and the
briefcase fragment; they are postgres-marked like the context tests.

Facts show only to a signed-in user. The sign-in tests cover what an
anonymous visitor gets in their place.
"""

import re

import pytest
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from litigant_portal.app.models import (
    Topic,
    TopicFlow,
    TopicFlowInterviewPage,
    TopicFlowInterviewVariable,
    UserIdentity,
    Variable,
    VariableAnswer,
)
from litigant_portal.app.selectors.topic_flow import variable_answer_groups
from litigant_portal.app.services.user import user_identity_ensure
from litigant_portal.app.topic_flow.formatting import format_answer
from litigant_portal.app.views.design_system import _briefcase_sample
from litigant_portal.state.models import VariableDataType


def _place(page, variable, order):
    return TopicFlowInterviewVariable.objects.create(
        page=page, variable=variable, order=order
    )


def _sign_in(client):
    user = get_user_model().objects.create_user(username="jamie")
    client.force_login(user)
    return user_identity_ensure(user=user)


def _about_you_page(topic_slug, flow_slug):
    topic = Topic.objects.create(slug=topic_slug, order=0)
    flow = TopicFlow.objects.create(
        topic=topic, slug=flow_slug, order=0, enabled=True
    )
    return TopicFlowInterviewPage.objects.create(
        flow=flow, title="About you", order=0
    )


SIGN_IN_TEXT = "Sign in to see your saved answers in one place."

SIGN_IN_LINK_RE = re.compile(
    r'<a\b[^>]*href="/accounts/login/\?next=([^"]*)"[^>]*>\s*Sign in\s*</a>'
)

MASKED_VALUE_RE = re.compile(
    r"<span\b[^>]*\bx-cloak\b[^>]*>\s*([^<]*?)\s*</span>"
)

MASK_RE = re.compile(
    r'<span\b[^>]*aria-hidden="true"[^>]*>\s*••••••\s*</span>'
)

REVEAL_BUTTON_RE = re.compile(
    r"<button\b[^>]*\baria-label=\"Show ([^\"]*)\"[^>]*>"
)


@pytest.mark.postgres
class BriefcaseGroupsTests(TestCase):
    def setUp(self):
        self.identity = UserIdentity.objects.create(session_key="s1")
        self.topic = Topic.objects.create(slug="eviction", order=0)
        self.flow = TopicFlow.objects.create(
            topic=self.topic, slug="tenant", order=0, enabled=True
        )
        self.about_you = TopicFlowInterviewPage.objects.create(
            flow=self.flow, title="About you", order=0
        )
        self.your_notice = TopicFlowInterviewPage.objects.create(
            flow=self.flow, title="Your notice", order=1
        )

    def _answer(self, name, value, label=""):
        variable = Variable.objects.create(name=name, label=label)
        VariableAnswer.objects.create(
            identity=self.identity, variable=variable, value=value
        )
        return variable

    def test_groups_follow_page_order_not_variable_name(self):
        # Alphabetically "received_date" precedes "tenant_name", so a flat
        # name-ordered list would invert these two groups. Page order wins.
        tenant_name = self._answer("tenant_name", "Jamie")
        received = self._answer("received_date", "2026-09-01")
        _place(self.about_you, tenant_name, 0)
        _place(self.your_notice, received, 0)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual(
            [g["title"] for g in groups], ["About you", "Your notice"]
        )

    def test_variables_within_a_group_follow_placement_order(self):
        last = self._answer("tenant_last", "Rivera")
        first = self._answer("tenant_first", "Jamie")
        # Placement order is deliberately the reverse of alphabetical.
        _place(self.about_you, first, 0)
        _place(self.about_you, last, 1)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual(
            [a.variable.name for a in groups[0]["answers"]],
            ["tenant_first", "tenant_last"],
        )

    def test_unplaced_answers_land_in_a_titleless_group_last(self):
        placed = self._answer("tenant_name", "Jamie")
        _place(self.about_you, placed, 0)
        self._answer("court_name", "Franklin County Municipal Court")

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual(groups[-1]["title"], "")
        self.assertEqual(
            [a.variable.name for a in groups[-1]["answers"]], ["court_name"]
        )

    def test_no_titleless_group_when_every_answer_is_placed(self):
        placed = self._answer("tenant_name", "Jamie")
        _place(self.about_you, placed, 0)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual([g["title"] for g in groups], ["About you"])

    def test_cleared_answers_are_left_out(self):
        # A None value is a cleared answer, not a fact. Showing the label with
        # an empty value reads as "we know this and it's blank".
        kept = self._answer("tenant_name", "Jamie")
        cleared = self._answer("hearing_date", None)
        _place(self.about_you, kept, 0)
        _place(self.about_you, cleared, 1)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual(
            [a.variable.name for a in groups[0]["answers"]], ["tenant_name"]
        )

    def test_out_of_schema_answers_are_left_out(self):
        kept = self._answer("tenant_name", "Jamie")
        _place(self.about_you, kept, 0)
        stale = Variable.objects.create(name="old_field", in_schema=False)
        VariableAnswer.objects.create(
            identity=self.identity, variable=stale, value="x"
        )
        _place(self.about_you, stale, 1)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual(
            [a.variable.name for a in groups[0]["answers"]], ["tenant_name"]
        )

    def test_another_identitys_answers_are_not_visible(self):
        other = UserIdentity.objects.create(session_key="s2")
        theirs = Variable.objects.create(name="tenant_name")
        VariableAnswer.objects.create(
            identity=other, variable=theirs, value="Someone else"
        )
        _place(self.about_you, theirs, 0)

        self.assertEqual(variable_answer_groups(identity=self.identity), [])

    def test_identity_with_no_answers_gets_no_groups(self):
        self.assertEqual(variable_answer_groups(identity=self.identity), [])

    def test_a_disabled_flows_page_is_not_used_for_grouping(self):
        # enabled defaults to False, so a draft flow is the normal state of a
        # half-authored one. Its page title heading a real litigant's
        # briefcase would leak unpublished corpus at them.
        draft = TopicFlow.objects.create(
            topic=self.topic, slug="landlord", order=1, enabled=False
        )
        draft_page = TopicFlowInterviewPage.objects.create(
            flow=draft, title="Draft page", order=0
        )
        answered = self._answer("tenant_name", "Jamie")
        _place(draft_page, answered, 0)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual([g["title"] for g in groups], [""])

    def test_empty_page_is_not_rendered_as_a_group(self):
        # "Your notice" places nothing this identity answered, so it must not
        # appear as an empty heading.
        placed = self._answer("tenant_name", "Jamie")
        _place(self.about_you, placed, 0)
        unanswered = Variable.objects.create(name="hearing_date")
        _place(self.your_notice, unanswered, 0)

        groups = variable_answer_groups(identity=self.identity)

        self.assertEqual([g["title"] for g in groups], ["About you"])


@pytest.mark.postgres
class BriefcaseChatContextTests(TestCase):
    def test_chat_page_exposes_the_visitors_groups(self):
        identity = _sign_in(self.client)
        page = _about_you_page("eviction", "tenant")
        variable = Variable.objects.create(name="tenant_name", label="Name")
        VariableAnswer.objects.create(
            identity=identity, variable=variable, value="Jamie"
        )
        _place(page, variable, 0)

        response = self.client.get(reverse("pages:chat"))

        groups = response.context["briefcase_groups"]
        self.assertEqual([g["title"] for g in groups], ["About you"])
        self.assertEqual(
            [a.variable.label for a in groups[0]["answers"]], ["Name"]
        )

    def test_no_unrendered_template_syntax_reaches_the_page(self):
        # Django's {# #} comment is single-line only, so a multi-line one is
        # not a comment and renders as body text. That shipped once, straight
        # into the briefcase panel.
        content = self.client.get(reverse("pages:chat")).content.decode()

        self.assertNotIn("{#", content)
        self.assertNotIn("{%", content)

    def test_chat_page_for_a_first_time_visitor_creates_no_identity(self):
        # Reading through request.identity mints a session and a UserIdentity
        # row, so an unguarded read banks one per anonymous hit, crawlers
        # included. views/utils.topic_flow_row_answers already guards this.
        self.client.get(reverse("pages:chat"))

        self.assertEqual(UserIdentity.objects.count(), 0)

    def test_chat_page_exposes_empty_groups_for_a_fresh_visitor(self):
        # The panel is always rendered, so the context key must always exist:
        # a missing key and an empty list are different bugs in the template.
        response = self.client.get(reverse("pages:chat"))

        self.assertEqual(response.context["briefcase_groups"], [])


class DisplayValueTests(SimpleTestCase):
    """
    Answer formatting uses in-memory models without database access.
    """

    def _value(self, value, data_type=VariableDataType.TEXT):
        return format_answer(
            VariableAnswer(
                variable=Variable(name="v", data_type=data_type), value=value
            )
        )

    def test_list_renders_as_a_comma_separated_string(self):
        # A multi-choice answer is stored as a list; str() would print
        # "['Unpaid rent', 'Lease violation']" at the litigant.
        self.assertEqual(
            self._value(["Unpaid rent", "Lease violation"]),
            "Unpaid rent, Lease violation",
        )

    def test_single_item_list_has_no_separator(self):
        self.assertEqual(self._value(["Unpaid rent"]), "Unpaid rent")

    def test_booleans_render_as_words_not_python_literals(self):
        self.assertEqual(self._value(True), "Yes")
        self.assertEqual(self._value(False), "No")

    def test_false_is_not_treated_as_absent(self):
        # `if self.value` would collapse False to the str() branch and print
        # "False"; the isinstance check is what keeps it a real answer.
        self.assertEqual(self._value(False), "No")

    def test_strings_and_numbers_pass_through(self):
        self.assertEqual(self._value("2026-09-01"), "2026-09-01")
        self.assertEqual(self._value(28), "28")

    def test_dates_render_long_form_not_iso(self):
        # The corpus stores an ISO string in jsonb; "2026-09-09" in front of a
        # litigant is a machine's date. Shape matches the flow page's
        # deadlines (format_long_date) so one date reads the same on both.
        self.assertEqual(
            self._value("2026-09-09", VariableDataType.DATE),
            "Wednesday, September 9, 2026",
        )

    def test_datetime_renders_long_form_not_iso(self):
        self.assertEqual(
            self._value("2026-09-09T14:30:00", VariableDataType.DATETIME),
            "Sept. 9, 2026, 2:30 p.m.",
        )

    def test_an_unparseable_date_falls_back_to_the_stored_value(self):
        # Never swallow a value we can't parse — the litigant still needs to
        # see whatever is actually stored against their case.
        self.assertEqual(
            self._value("next Tuesday", VariableDataType.DATE),
            "next Tuesday",
        )

    def test_a_text_variable_holding_a_date_string_is_left_alone(self):
        # Formatting keys off the variable's declared type, not the shape of
        # the string, so a case number that looks like a date stays intact.
        self.assertEqual(
            self._value("2026-09-09", VariableDataType.TEXT), "2026-09-09"
        )

    def test_an_answer_with_no_variable_still_renders(self):
        self.assertEqual(format_answer(VariableAnswer(value="Jamie")), "Jamie")

    def test_a_cleared_answer_renders_empty_not_none(self):
        self.assertEqual(format_answer(VariableAnswer(value=None)), "")

    def test_choice_renders_its_label(self):
        citizen_label = "US citizen"
        variable = Variable(
            name="citizen",
            data_type=VariableDataType.CHOICE,
            choices=[
                {
                    "value": "citizen",
                    "label": citizen_label,
                }
            ],
        )
        self.assertEqual(
            format_answer(VariableAnswer(value="citizen", variable=variable)),
            citizen_label,
        )

    def test_a_choice_no_longer_offered_renders_the_stored_value(self):
        variable = Variable(
            name="citizen",
            data_type=VariableDataType.CHOICE,
            choices=[
                {
                    "value": "citizen",
                    "label": "US citizen",
                }
            ],
        )
        self.assertEqual(
            format_answer(
                VariableAnswer(value="invalid_value", variable=variable)
            ),
            "invalid_value",
        )


class BriefcaseSampleTests(SimpleTestCase):
    """The style guide's in-memory sample. No DB: it builds unsaved rows."""

    def _fact(self, name):
        return next(
            answer
            for group in _briefcase_sample()
            for answer in group["answers"]
            if answer.variable.name == name
        )

    def test_the_date_fact_renders_in_the_apps_date_format(self):
        # Without a data_type the variable defaults to TEXT, so the sample
        # shows a raw ISO string where a real briefcase shows a long date, and
        # the style guide then documents output the panel never produces.
        rendered = render_to_string(
            "cotton/molecules/briefcase_fact.html",
            {"answer": self._fact("received_date")},
        )
        self.assertIn("Tuesday, September 1, 2026", rendered)

    def test_a_plain_text_fact_is_untouched(self):
        self.assertEqual(format_answer(self._fact("tenant_first")), "Jamie")

    def test_the_sample_has_a_private_fact_so_the_masked_row_is_shown(self):
        self.assertTrue(self._fact("tenant_dob").variable.is_private)


@pytest.fixture
def visitor(client):
    return _sign_in(client), _about_you_page("name-change", "adult")


@pytest.fixture
def guest(client):
    client.session.save()
    identity = UserIdentity.objects.create(
        session_key=client.session.session_key
    )
    return identity, _about_you_page("name-change", "adult")


def _answered(visitor, name, label, value, *, is_private=False, order=0):
    identity, page = visitor
    variable = Variable.objects.create(
        name=name, label=label, is_private=is_private
    )
    VariableAnswer.objects.create(
        identity=identity, variable=variable, value=value
    )
    _place(page, variable, order)
    return variable


def _chat_page(client):
    return client.get(reverse("pages:chat")).content.decode()


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_private_value_is_only_inside_the_cloaked_span(client, visitor):
    _answered(visitor, "dob", "Date of birth", "1990-04-02", is_private=True)

    content = _chat_page(client)

    hidden = [m.group(1) for m in MASKED_VALUE_RE.finditer(content)]
    assert "1990-04-02" in hidden
    assert "1990-04-02" not in MASKED_VALUE_RE.sub("", content)


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_private_row_shows_its_label_and_the_mask(client, visitor):
    _answered(visitor, "dob", "Date of birth", "1990-04-02", is_private=True)

    content = _chat_page(client)

    assert "Date of birth" in content
    assert MASK_RE.search(content)
    assert "Hidden for your privacy" in content


@pytest.mark.postgres
@pytest.mark.django_db
def test_the_reveal_button_is_a_button_named_after_the_fact(client, visitor):
    _answered(visitor, "dob", "Date of birth", "1990-04-02", is_private=True)

    content = _chat_page(client)

    button = REVEAL_BUTTON_RE.search(content)
    assert button.group(1) == "Date of birth"
    assert 'type="button"' in button.group()
    assert 'aria-pressed="false"' in button.group()


@pytest.mark.postgres
@pytest.mark.django_db
def test_the_private_row_carries_the_reveal_toggle_bindings(client, visitor):
    _answered(visitor, "dob", "Date of birth", "1990-04-02", is_private=True)

    content = _chat_page(client)

    assert re.search(r'<dd\b[^>]*x-data="revealToggle"[^>]*>', content)
    button = REVEAL_BUTTON_RE.search(content).group()
    assert 'x-on:click="toggle"' in button
    assert 'x-bind:aria-pressed="revealed"' in button
    assert re.search(r"\bx-cloak\b", button)


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_public_row_renders_its_value_with_no_mask_or_button(
    client, visitor
):
    _answered(visitor, "first", "First name", "Jamie")

    content = _chat_page(client)

    assert re.search(r"<dd\b[^>]*>\s*Jamie\s*</dd>", content)
    assert not MASK_RE.search(content)
    assert not REVEAL_BUTTON_RE.search(content)
    assert "revealToggle" not in content


@pytest.mark.postgres
@pytest.mark.django_db
def test_the_fragment_masks_a_private_value_too(client, visitor):
    _answered(visitor, "dob", "Date of birth", "1990-04-02", is_private=True)

    content = client.get(reverse("pages:briefcase")).content.decode()

    assert MASK_RE.search(content)
    assert "1990-04-02" not in MASKED_VALUE_RE.sub("", content)


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_group_of_only_private_facts_keeps_its_title(client, visitor):
    _answered(visitor, "dob", "Date of birth", "1990-04-02", is_private=True)
    _answered(
        visitor, "ssn_last4", "Last 4 of SSN", "1234", is_private=True, order=1
    )

    content = _chat_page(client)

    assert re.search(r"<h3\b[^>]*>\s*About you\s*</h3>", content)
    assert len(REVEAL_BUTTON_RE.findall(content)) == 2


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name", ["pages:chat", "pages:home"], ids=["chat", "home"]
)
def test_a_guest_with_saved_answers_sees_the_sign_in_state(
    client, guest, url_name
):
    _answered(guest, "first", "First name", "Jamie")
    url = reverse(url_name)

    response = client.get(url)

    content = response.content.decode()
    assert response.context["briefcase_groups"] == []
    assert SIGN_IN_TEXT in content
    assert SIGN_IN_LINK_RE.search(content).group(1) == url
    assert "Jamie" not in content


@pytest.mark.postgres
@pytest.mark.django_db
def test_the_fragment_sign_in_link_returns_to_the_chat_page(client, guest):
    _answered(guest, "first", "First name", "Jamie")

    content = client.get(reverse("pages:briefcase")).content.decode()

    assert SIGN_IN_TEXT in content
    assert SIGN_IN_LINK_RE.search(content).group(1) == reverse("pages:chat")
    assert "Jamie" not in content


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("url_name", "query"),
    [
        ("pages:chat", "q=how do I change my name"),
        ("pages:chat", "thread=11111111-1111-1111-1111-111111111111"),
        ("pages:home", "a=1&b=2"),
    ],
    ids=["chat-question", "chat-thread", "home-two-params"],
)
def test_the_sign_in_link_returns_to_the_page_without_its_query(
    client, url_name, query
):
    url = reverse(url_name)

    content = client.get(f"{url}?{query}").content.decode()

    assert SIGN_IN_LINK_RE.search(content).group(1) == url


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_first_time_visitor_sees_the_sign_in_state_and_gets_no_identity(
    client,
):
    content = _chat_page(client)

    assert SIGN_IN_TEXT in content
    assert SIGN_IN_LINK_RE.search(content)
    assert not UserIdentity.objects.exists()


NEXT_FIELD_RE = re.compile(
    r'<input type="hidden" name="next" value="([^"]*)"\s*/?>'
)


@pytest.mark.postgres
@pytest.mark.django_db
def test_signing_in_from_the_briefcase_link_returns_to_the_page(client):
    get_user_model().objects.create_user(
        username="jamie", email="jamie@example.com", password="pw"
    )
    chat_url = reverse("pages:chat")
    next_url = SIGN_IN_LINK_RE.search(_chat_page(client)).group(1)
    login_url = reverse("account_login")

    form = client.get(f"{login_url}?next={next_url}").content.decode()
    response = client.post(
        login_url,
        {
            "login": "jamie@example.com",
            "password": "pw",
            "next": NEXT_FIELD_RE.search(form).group(1),
        },
    )

    assert response["Location"] == chat_url


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("page", "other_page"),
    [("account_login", "account_signup"), ("account_signup", "account_login")],
    ids=["login-to-signup", "signup-to-login"],
)
def test_the_sign_in_and_sign_up_pages_keep_next_between_them(
    client, page, other_page
):
    content = client.get(f"{reverse(page)}?next=/chat/").content.decode()

    assert NEXT_FIELD_RE.search(content).group(1) == "/chat/"
    assert re.search(
        rf'<a\b[^>]*href="{reverse(other_page)}\?next=(/chat/|%2Fchat%2F)"',
        content,
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_signed_in_user_with_no_answers_sees_the_empty_state(client):
    _sign_in(client)

    content = _chat_page(client)

    assert "Nothing saved yet." in content
    assert SIGN_IN_TEXT not in content
    assert not SIGN_IN_LINK_RE.search(content)


@pytest.mark.postgres
class BriefcaseEndpointTests(TestCase):
    """The briefcase fragment chat re-fetches when a tool saves a fact (#941)."""

    def test_returns_the_visitors_current_groups(self):
        identity = _sign_in(self.client)
        page = _about_you_page("eviction", "tenant")
        variable = Variable.objects.create(name="tenant_name", label="Name")
        VariableAnswer.objects.create(
            identity=identity, variable=variable, value="Jamie"
        )
        _place(page, variable, 0)

        response = self.client.get(reverse("pages:briefcase"))

        groups = response.context["briefcase_groups"]
        self.assertEqual([g["title"] for g in groups], ["About you"])

    def test_renders_the_panel_alone_not_the_chat_page(self):
        response = self.client.get(reverse("pages:briefcase"))

        self.assertTemplateUsed(
            response, "pages/chat/partials/_briefcase.html"
        )
        self.assertTemplateNotUsed(response, "pages/chat/index.html")

    def test_fragment_carries_the_hook_the_refresh_swaps_on(self):
        # chat_engine.js refreshBriefcase finds this attribute in the fetched
        # fragment; without it the refresh silently does nothing.
        response = self.client.get(reverse("pages:briefcase"))

        self.assertContains(response, "data-briefcase-facts")

    def test_visitor_without_a_session_gets_the_sign_in_state(self):
        # A fetch must not mint an identity row, same as the chat page.
        response = self.client.get(reverse("pages:briefcase"))

        self.assertEqual(response.context["briefcase_groups"], [])
        self.assertContains(response, SIGN_IN_TEXT)
        self.assertFalse(UserIdentity.objects.exists())

    def test_post_is_rejected(self):
        response = self.client.post(reverse("pages:briefcase"))

        self.assertEqual(response.status_code, 405)
