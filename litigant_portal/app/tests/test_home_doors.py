"""Tests for the two-door home page behind ``features.new_home_and_terms``.

The switch is on in dev and qa, so a test turns it on with
``DEPLOYMENT_ENV="dev"``. All tests render the page and need postgres.
"""

import html
import re
from urllib.parse import quote

import pytest
from django.urls import reverse

from litigant_portal.state.services import topic_create

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

PROMPTS = ["My landlord isn't making repairs", "How much does it cost?"]
AI_HEADING = r"<h2\b(?:(?!</h2>).)*?Ask a question"
SEARCH_FORM = r'<form\b[^>]*action="/chat/"[^>]*role="search"'


@pytest.fixture
def new_home(settings):
    settings.DEPLOYMENT_ENV = "dev"


def _home(client):
    return client.get(reverse("pages:home")).content.decode()


def _text(fragment):
    text = re.sub(r"<svg.*?</svg>|<[^>]+>|\s+", " ", fragment, flags=re.S)
    return html.unescape(text).strip()


def _links(content):
    return [
        (html.unescape(href), _text(inner))
        for href, inner in re.findall(
            r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', content, re.S
        )
    ]


def _ai_card(content):
    return re.search(
        rf"<section\b[^>]*>(?:(?!</section>).)*?{AI_HEADING}.*?</section>",
        content,
        re.S,
    ).group()


def _assert_old_home(content):
    assert re.search(SEARCH_FORM, content)
    assert not re.search(AI_HEADING, content, re.S)


def test_switch_off_keeps_the_topic_grid_and_the_search_bar(client):
    content = _home(client)
    assert re.search(r'<section\b[^>]*id="guides"[^>]*>\s*<h2\b', content)
    _assert_old_home(content)


def test_switch_on_shows_the_heading_without_the_search_bar(client, new_home):
    content = _home(client)
    assert [
        _text(h) for h in re.findall(r"<h1\b[^>]*>(.*?)</h1>", content, re.S)
    ] == ["Get help with your court case"]
    assert 'role="search"' not in content
    assert "Browse by Topic" not in content


def test_switch_on_with_several_courts_keeps_the_old_home(client, new_home):
    topic_create(title="Housing", court="franklin-county-oh")
    topic_create(title="Name change", court="north-dakota")
    _assert_old_home(_home(client))


def test_ai_card_prompts_open_the_chat_with_the_question(client, new_home):
    topic_create(title="Housing", prompts=[PROMPTS[0], "Second housing"])
    topic_create(title="Name change", prompts=[PROMPTS[1]])
    card = _ai_card(_home(client))
    chat = reverse("pages:chat")
    assert re.search(r"<span\b[^>]*>\s*AI assistant\s*</span>", card)
    assert "Try a question:" in card
    assert _links(card) == [
        *((f"{chat}?q={quote(p, safe='')}", p) for p in PROMPTS),
        (chat, "Ask the AI assistant"),
    ]
    assert "usePrompt" not in card


def test_ai_card_without_prompts_still_links_to_the_chat(client, new_home):
    card = _ai_card(_home(client))
    assert "Try a question" not in card
    assert _links(card) == [(reverse("pages:chat"), "Ask the AI assistant")]
