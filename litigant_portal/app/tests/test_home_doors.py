"""Tests for the two-door home page behind ``features.new_home_and_terms``.

The switch is on in dev and qa, so a test turns it on with
``DEPLOYMENT_ENV="dev"``. All tests render the page and need postgres.
"""

import html
import re
from urllib.parse import quote

import pytest
from django.urls import reverse

from litigant_portal.app.models import TopicFlow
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


def _guide(topic, slug, name, *, enabled=True):
    return TopicFlow.objects.create(
        topic=topic, slug=slug, name=name, enabled=enabled
    )


def _guides():
    housing = topic_create(
        title="Housing & Eviction",
        court="franklin-county-oh",
        icon="home",
        description="Help with an eviction case.",
    )
    claims = topic_create(
        title="Small Claims", court="franklin-county-oh", icon="scale"
    )
    _guide(housing, "tenant", "Responding to an Eviction Case (Tenant)")
    _guide(housing, "landlord", "Filing an Eviction (Landlord)", enabled=False)
    _guide(claims, "filing", "Filing a Small Claims Case")


def _guide_card(content):
    match = re.search(
        r'<section\b[^>]*id="guides"[^>]*>.*?</section>', content, re.S
    )
    return match and match.group()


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


def test_door_card_headings_carry_their_badge(client, new_home):
    _guides()
    content = _home(client)
    headings = [
        _text(re.search(r"<h2\b.*?</h2>", card, re.S).group())
        for card in (_ai_card(content), _guide_card(content))
    ]
    assert [re.sub(r"\s+", " ", h).replace(" ,", ",") for h in headings] == [
        "AI assistant, Ask a question",
        "Guide · No AI, Follow a step-by-step guide",
    ]


def test_guide_card_lists_each_enabled_guide_with_its_topic(client, new_home):
    _guides()
    card = _guide_card(_home(client))
    assert re.search(r"<span\b[^>]*>\s*Guide · No AI\s*</span>", card)
    rows = re.findall(
        r'<a\b[^>]*href="([^"]*)"[^>]*class="topic-card\b[^"]*"[^>]*>'
        r".*?<h3\b[^>]*>(.*?)</h3>\s*<p\b[^>]*>(.*?)</p>",
        card,
        re.S,
    )
    assert [
        (href, _text(name), _text(topic)) for href, name, topic in rows
    ] == [
        (
            "/t/franklin-county-oh/housing-eviction/tenant/",
            "Responding to an Eviction Case (Tenant)",
            "Housing & Eviction",
        ),
        (
            "/t/franklin-county-oh/small-claims/filing/",
            "Filing a Small Claims Case",
            "Small Claims",
        ),
    ]
    assert re.search(r"<p\b[^>]*>\s*Choose your situation:\s*</p>", card)
    assert re.search(
        r"<p\b[^>]*>\s*My problem is not listed\.\s*<a\b[^>]*"
        r'href="/chat/"[^>]*>.*?Ask the AI assistant\s*</a>',
        card,
        re.S,
    )


def test_guide_card_hides_the_topic_line_when_guides_share_a_topic(
    client, new_home
):
    names = topic_create(
        title="Adult Name Change", court="north-dakota", icon="identification"
    )
    _guide(names, "standard", "Adult Name Change (Publication Required)")
    _guide(names, "waiver", "Adult Name Change (Publication Waiver)")
    card = _guide_card(_home(client))
    assert _links(card) == [
        (
            "/t/north-dakota/adult-name-change/standard/",
            "Adult Name Change (Publication Required)",
        ),
        (
            "/t/north-dakota/adult-name-change/waiver/",
            "Adult Name Change (Publication Waiver)",
        ),
        ("/chat/", "Ask the AI assistant"),
    ]
    assert "topic-card-description" not in card


def test_guide_card_with_one_guide_shows_a_start_button_and_no_list(
    client, new_home
):
    traffic = topic_create(
        title="Civil Traffic", court="arizona", icon="truck"
    )
    _guide(traffic, "options", "Know my options")
    card = _guide_card(_home(client))
    assert _links(card) == [
        ("/t/arizona/civil-traffic/options/", "Start the Civil Traffic guide"),
        ("/chat/", "Ask the AI assistant"),
    ]
    assert "Choose your situation" not in card
    assert "topic-card" not in card


def test_court_with_no_guides_gets_no_guide_card(client, new_home):
    topic_create(title="Housing", court="franklin-county-oh", icon="home")
    content = _home(client)
    assert _guide_card(content) is None
    assert "Follow a step-by-step guide" not in content
    assert _ai_card(content)


def test_switch_off_cards_still_show_the_topic_description(client):
    _guides()
    card = re.search(
        r'<a\b[^>]*href="/t/franklin-county-oh/housing-eviction/tenant/"'
        r"[^>]*>.*?</a>",
        _home(client),
        re.S,
    ).group()
    assert "Help with an eviction case." in card
    assert "Housing &amp; Eviction" not in card


FOOTER_RE = re.compile(
    r"<footer\b[^>]*>\s*<p\b[^>]*>\s*This is legal information, not legal"
    r" advice\.\s*</p>(.*?)</footer>",
    re.S,
)


def test_switch_on_ends_with_the_legal_information_footer(client, new_home):
    footer = FOOTER_RE.search(_home(client))
    assert _links(footer.group(1)) == [
        (reverse("pages:terms"), "Terms of Use"),
        (reverse("pages:privacy"), "Privacy"),
    ]


def test_switch_off_has_no_legal_information_footer(client):
    content = _home(client)
    assert FOOTER_RE.search(content) is None
    assert "This is legal information, not legal advice." not in content
