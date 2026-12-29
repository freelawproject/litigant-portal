"""Tests for the chat page rendering inside the shared site frame.

These pin the contract: the chat page (and the admin dashboard, see
`AdminHeaderTests`) renders the one shared site header, the Briefcase
agent-state aside gated
server-side to the `manage_site` permission, an accessible live
region on the messages container, and a handful of Tailwind hygiene
swaps.
"""

import html
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from litigant_portal.app.permissions import FLP_STAFF_GROUP
from litigant_portal.state.services import topic_create

TEMPLATE_PATH = Path("litigant_portal/app/templates/pages/chat/index.html")
MAIN_CSS_PATH = Path("litigant_portal/app/src/main.css")
AGENT_STATE_PATH = Path(
    "litigant_portal/app/templates/pages/chat/partials/_agent_state.html"
)

# Markup unique to the shared site header (cotton/organisms/header.html).
DEFAULT_HEADER_MARKER = "mobile-header-inner"

# Markup unique to _agent_state.html (the Briefcase aside body).
AGENT_STATE_MARKER = "No state yet."

# The Briefcase heading/trigger chrome around _agent_state.html — gating
# only the include isn't enough, the whole aside/button must be gated too.
# Word-boundary so this doesn't match `openBriefcase`/`closeBriefcase`, the
# Alpine method names used by an unrelated, always-rendered backdrop div.
BRIEFCASE_CHROME_RE = re.compile(r"\bBriefcase\b")

# A single element carrying both `role="log"` and `aria-live="polite"`,
# in either attribute order.
LIVE_REGION_RE = re.compile(
    r'<[a-zA-Z][^<>]*role="log"[^<>]*aria-live="polite"[^<>]*>'
    r'|<[a-zA-Z][^<>]*aria-live="polite"[^<>]*role="log"[^<>]*>'
)

# Opening tags for elements that render visible prose (not icon/decorative
# wrappers): headings and paragraphs.
TEXT_TAG_OPEN_RE = re.compile(r"<(p|h[1-6])\b")

# The attachment chips wrapper, up to the textarea.
ATTACHMENTS_BLOCK_RE = re.compile(
    r'<div\b[^<>]*x-show="hasAttachments"[^<>]*>(.*?)<textarea\b', re.DOTALL
)
SEND_HINT = "Send a message to share these files with the assistant."


@pytest.mark.postgres
class ChatPageRouteTests(TestCase):
    """GET /chat/ renders the chat page template for anyone."""

    def setUp(self):
        self.client = Client()

    def test_chat_page_returns_200(self):
        response = self.client.get(reverse("pages:chat"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "pages/chat/index.html")

    def test_review_warning_uses_page_translation_without_alert_role(self):
        with patch(
            "django.template.base.gettext_lazy",
            return_value="Current translated warning",
        ):
            html = self.client.get(reverse("pages:chat")).content.decode()
        self.assertIn('data-review-warning="Current translated warning"', html)
        notice = re.search(
            r'<div\b[^>]*x-show="message.reviewWarning"[^>]*>', html
        ).group()
        self.assertNotIn("role=", notice)
        self.assertIn('x-text="reviewWarningText"', notice)
        style_guide = render_to_string("pages/style_guide.html")
        self.assertRegex(
            style_guide,
            r'<div\b[^>]*role="alert"[^>]*>\s*Warning alert message\.',
        )


@pytest.mark.postgres
class ChatPageCitationChipsTests(TestCase):
    """The page tells chat_engine.js whether to show citation chips: on
    wherever ``features().citation_chips`` is (#1037), pilots included."""

    def _chips_attr(self):
        html = self.client.get(reverse("pages:chat")).content.decode()
        match = re.search(r'data-citation-chips="(\w+)"', html)
        return match and match.group(1)

    @override_settings(DEPLOYMENT_ENV="prod", PILOT=True)
    def test_a_pilot_shows_citation_chips(self):
        self.assertEqual(self._chips_attr(), "true")

    @override_settings(DEPLOYMENT_ENV="prod", PILOT=False)
    def test_production_hides_citation_chips(self):
        self.assertEqual(self._chips_attr(), "false")


@pytest.mark.postgres
class ChatPageHeaderFrameTests(TestCase):
    """No `header` block override in the chat template, so the shared `<c-organisms.header />` renders."""

    def test_default_header_markup_renders_on_chat_page(self):
        response = self.client.get(reverse("pages:chat"))
        self.assertIn(DEFAULT_HEADER_MARKER, response.content.decode())


@pytest.mark.postgres
class AdminHeaderTests(TestCase):
    """The admin dashboard renders the one shared site header; its own
    `chat_header.html` override is gone (#771)."""

    def test_admin_page_renders_the_shared_header(self):
        User = get_user_model()
        User.objects.create_superuser(
            username="admin_root",
            email="admin_root@example.com",
            password="pw",
        )
        client = Client()
        client.login(username="admin_root", password="pw")
        response = client.get(reverse("pages:admin_dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "pages/admin/index.html")
        self.assertIn(DEFAULT_HEADER_MARKER, response.content.decode())


@pytest.mark.postgres
class AgentStateGatingTests(TestCase):
    """The Briefcase panel itself is for everyone; the raw agent-state dump
    inside it is only present in the response body for users holding
    `manage_site` — server-side gated, not just CSS/Alpine-hidden."""

    def setUp(self):
        self.client = Client()
        User = get_user_model()
        flp_staff = Group.objects.get(name=FLP_STAFF_GROUP)
        self.staff = User.objects.create_user(
            username="dev", email="dev@example.com", password="pw"
        )
        self.staff.groups.add(flp_staff)
        self.regular_user = User.objects.create_user(
            username="regular", email="regular@example.com", password="pw"
        )

    def test_anonymous_user_sees_the_briefcase_but_not_agent_state(self):
        response = self.client.get(reverse("pages:chat"))
        content = response.content.decode()
        self.assertRegex(content, BRIEFCASE_CHROME_RE)
        self.assertNotIn(AGENT_STATE_MARKER, content)

    def test_app_user_sees_the_briefcase_but_not_agent_state(self):
        self.client.login(username="regular", password="pw")
        response = self.client.get(reverse("pages:chat"))
        content = response.content.decode()
        self.assertRegex(content, BRIEFCASE_CHROME_RE)
        self.assertNotIn(AGENT_STATE_MARKER, content)

    def test_flp_staff_see_agent_state(self):
        self.client.login(username="dev", password="pw")
        response = self.client.get(reverse("pages:chat"))
        content = response.content.decode()
        self.assertIn(AGENT_STATE_MARKER, content)
        self.assertRegex(content, BRIEFCASE_CHROME_RE)

    def test_flp_staff_see_agent_state_once(self):
        self.client.login(username="dev", password="pw")
        response = self.client.get(reverse("pages:chat"))
        content = response.content.decode()
        # The frame's right region is both the sidebar and the drawer, so
        # _agent_state.html is included once (#988).
        self.assertEqual(content.count(AGENT_STATE_MARKER), 1)


@pytest.mark.postgres
class MessagesLiveRegionTests(TestCase):
    """The messages container is an accessible live region: `role="log"`
    and `aria-live="polite"` on the *same* element, not just present
    somewhere in the page."""

    def test_messages_container_has_role_log_and_aria_live_polite(self):
        response = self.client.get(reverse("pages:chat"))
        content = response.content.decode()
        self.assertRegex(
            content,
            LIVE_REGION_RE,
            'Expected a single element with both role="log" and '
            'aria-live="polite" (found the strings only separately, if '
            "at all).",
        )


@pytest.mark.postgres
@pytest.mark.django_db
def test_thread_list_rows_bind_no_message_preview(client):
    content = client.get(reverse("pages:chat")).content.decode()
    assert 'x-text="thread.title"' in content
    assert "thread.snippet" not in content


@pytest.mark.postgres
@pytest.mark.django_db
def test_attachment_chips_carry_a_hint_to_send_a_message(client):
    content = client.get(reverse("pages:chat")).content.decode()
    block = ATTACHMENTS_BLOCK_RE.search(content)
    assert block, "attachment chips wrapper not found before the textarea"
    assert re.search(
        rf"<p\b[^<>]*>\s*{re.escape(SEND_HINT)}\s*</p>", block.group(1)
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_message_bubble_and_copy_row_show_only_with_text(client):
    content = client.get(reverse("pages:chat")).content.decode()
    bubble = re.search(
        r'<div\b[^<>]*x-show="message\.hasText"[^<>]*'
        r'x-bind:class="message\.bubbleClass"[^<>]*>',
        content,
    )
    assert bubble, "message bubble is not gated on message.hasText"
    copy_row = re.search(
        r'<div\b[^<>]*x-show="message\.hasText"[^<>]*>\s*<button\b[^<>]*'
        r'x-on:click="copyMessage"',
        content,
    )
    assert copy_row, "copy row is not gated on message.hasText"
    assert 'x-show="message.notTool"' not in content


AI_NOTICE = (
    "AI can make mistakes. This is legal information, not legal advice."
)


def _textarea(content):
    return re.search(r"<textarea\b[^<>]*>", content).group()


@pytest.mark.postgres
@pytest.mark.django_db
def test_chat_page_is_headed_ask_a_question_and_labelled_ai_assistant(client):
    content = client.get(reverse("pages:chat")).content.decode()
    assert re.findall(r"<h1\b[^>]*>\s*(.*?)\s*</h1>", content, re.S) == [
        "Ask a question"
    ]
    assert re.search(
        r"</h1>\s*<p\b[^>]*>\s*<span\b[^>]*>\s*AI assistant\s*</span>\s*</p>",
        content,
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_message_box_has_a_visible_label_and_the_ai_notice(client):
    content = client.get(reverse("pages:chat")).content.decode()
    textarea = _textarea(content)
    assert re.search(
        r'<label\b[^>]*for="chat-input"[^>]*>\s*Your message\s*</label>',
        content,
    )
    assert 'id="chat-input"' in textarea
    assert re.search(
        rf'<p\b[^>]*id="chat-input-help"[^>]*>\s*{re.escape(AI_NOTICE)}\s*</p>',
        content,
    )
    assert 'aria-describedby="chat-input-help"' in textarea


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "guide",
    [
        None,
        "https://evil.example/",
        "//evil.example",
        "/chat/",
        "/t/nowhere/missing/guide/",
        "javascript:alert(1)",
        "https://[",
    ],
    ids=[
        "no-guide",
        "outside-url",
        "scheme-relative-url",
        "page-that-is-not-a-guide",
        "guide-that-does-not-exist",
        "javascript-url",
        "malformed-url",
    ],
)
def test_follow_the_guide_falls_back_to_home(client, guide):
    query = {} if guide is None else {"guide": guide}
    content = client.get(reverse("pages:chat"), query).content.decode()
    hrefs = [
        href
        for href, inner in re.findall(
            r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', content, re.S
        )
        if re.sub(r"<[^>]+>|\s+", " ", inner).strip() == "Follow the guide"
    ]
    assert hrefs == [reverse("pages:home") + "#guides"]
    assert "evil.example" not in content
    assert "alert(1)" not in content


@pytest.mark.postgres
@pytest.mark.django_db
def test_toolbar_shows_delete_and_new_chat_only_after_a_question(client):
    content = client.get(reverse("pages:chat")).content.decode()
    assert "Thread actions" not in content
    assert 'role="menu"' not in content
    assert re.search(
        r'<p\b[^>]*x-show="noQuestion"[^>]*>\s*New conversation\s*</p>',
        content,
    )
    assert re.search(
        r'<h2\b[^>]*x-show="hasQuestion"[^>]*x-text="threadTitle"', content
    )
    delete = re.search(
        r'<button\b[^>]*x-on:click="deleteThread"[^>]*>(.*?)</button>',
        content,
        re.S,
    )
    assert 'x-show="hasQuestion"' in delete.group()
    assert (
        re.sub(
            r"<svg.*?</svg>|<[^>]+>|\s+", " ", delete.group(1), flags=re.S
        ).strip()
        == "Delete"
    )
    new_chat = re.search(
        r'<button\b[^>]*x-on:click="newChat"[^>]*>', content
    ).group()
    assert 'x-show="hasQuestion"' in new_chat


@pytest.mark.postgres
@pytest.mark.django_db
def test_home_guide_cards_carry_the_fallback_anchor(client):
    content = client.get(reverse("pages:home")).content.decode()
    assert re.search(
        r'<section\b[^>]*id="guides"[^>]*>\s*<h2\b[^>]*>\s*Browse by Topic',
        content,
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_empty_chat_suggests_the_first_prompt_of_each_topic(client):
    topic_create(
        title="Housing",
        prompts=["My landlord isn't making repairs", "Second housing"],
    )
    topic_create(title="Name change", prompts=["How much does it cost?"])
    content = client.get(reverse("pages:chat")).content.decode()
    prompts = re.search(
        r'<div\b[^>]*x-show="showPrompts"[^>]*x-cloak[^>]*>'
        r"\s*<p\b[^>]*>\s*Try a question:\s*</p>(.*?)</ul>",
        content,
        re.S,
    )
    buttons = re.findall(r"<button\b[^>]*>", prompts.group(1))
    assert [
        html.unescape(re.search(r'data-prompt="([^"]*)"', b).group(1))
        for b in buttons
    ] == ["My landlord isn't making repairs", "How much does it cost?"]
    for button in buttons:
        assert 'type="button"' in button
        assert 'x-on:click="usePrompt"' in button
    assert prompts.end() < content.index('for="chat-input"')


@pytest.mark.postgres
@pytest.mark.django_db
def test_chat_without_stored_prompts_shows_no_suggestions(client):
    topic_create(title="Housing", prompts=[])
    content = client.get(reverse("pages:chat")).content.decode()
    assert "Try a question" not in content
    assert "usePrompt" not in content


class ChatTemplateHygieneTests(TestCase):
    """Source-level checks for Tailwind hygiene: contrast, min-h tokens, and arbitrary text-size values."""

    def setUp(self):
        self.template_source = TEMPLATE_PATH.read_text()
        self.template_lines = self.template_source.splitlines()

    def test_text_color_greyscale_400_replaced_with_500_on_text_elements(self):
        # Icon/decorative uses of greyscale-400 stay as-is; only lines
        # rendering visible text should flip to -500.
        lines = self.template_lines
        offending = []
        for i, line in enumerate(lines):
            if "text-greyscale-400" not in line or "c-atoms.icon" in line:
                continue
            if "{% trans" in line or "x-text=" in line:
                offending.append(line.strip())
                continue
            if TEXT_TAG_OPEN_RE.search(line):
                lookahead = lines[i + 1 : i + 4]
                if any("{% trans" in nxt for nxt in lookahead):
                    offending.append(line.strip())
        self.assertEqual(
            offending,
            [],
            "text-color use of greyscale-400 should be greyscale-500:\n"
            + "\n".join(offending),
        )

    def test_min_h_3_25rem_arbitrary_value_replaced(self):
        self.assertNotIn("min-h-[3.25rem]", self.template_source)
        self.assertIn("min-h-13", self.template_source)

    def test_min_h_4_5rem_arbitrary_value_replaced(self):
        self.assertNotIn("min-h-[4.5rem]", self.template_source)
        self.assertIn("min-h-18", self.template_source)

    def test_arbitrary_text_size_values_replaced_with_text_2xs_token(self):
        self.assertNotIn("text-[9px]", self.template_source)
        self.assertNotIn("text-[10px]", self.template_source)
        self.assertNotIn("text-[11px]", self.template_source)
        self.assertIn("text-2xs", self.template_source)

    def test_text_2xs_theme_token_added_to_main_css(self):
        css_source = MAIN_CSS_PATH.read_text()
        self.assertIn("--text-2xs", css_source)

    def test_agent_state_partial_contrast_left_untouched(self):
        # Accepted gap: _agent_state.html's own greyscale-400 text is out
        # of scope for this phase, since that partial requires manage_site.
        self.assertIn("text-greyscale-400", AGENT_STATE_PATH.read_text())
