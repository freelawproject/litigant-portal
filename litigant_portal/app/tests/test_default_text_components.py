"""Tests for the default text in the hero, topic grid and search bar.

Cotton tags compile only through django_cotton's loader, so these render the
home page and the style guide, which use each component without props.
Postgres-marked.
"""

import re

import pytest
from django.urls import reverse

SEARCH_HINT = "What do you need help with?"

SEARCH_INPUT_RE = re.compile(r'<input\b(?=[^>]*\btype="search")[^>]*>')


def _element_count(content, tag, text):
    pattern = rf"<({tag})\b[^>]*>\s*{re.escape(text)}\s*</\1>"
    return len(re.findall(pattern, content))


def _attr(element, name):
    match = re.search(rf'\b{name}="([^"]*)"', element)
    return match.group(1) if match else None


def _search_inputs(content):
    return SEARCH_INPUT_RE.findall(content)


@pytest.fixture
def home_html(client):
    response = client.get(reverse("pages:home"))
    assert response.status_code == 200
    return response.content.decode()


@pytest.fixture
def style_guide_html(client, settings):
    settings.DEPLOYMENT_ENV = "dev"
    response = client.get(reverse("pages:style_guide"))
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.postgres
@pytest.mark.django_db
def test_home_hero_heading_shows_its_default_text(home_html):
    assert _element_count(home_html, "h1", "How can we help you today?") == 1


@pytest.mark.postgres
@pytest.mark.django_db
def test_home_hero_subheading_shows_its_default_text(home_html):
    text = "Free legal help for self-represented litigants"
    assert _element_count(home_html, "p", text) == 1


@pytest.mark.postgres
@pytest.mark.django_db
def test_home_search_box_has_a_placeholder_and_a_label(home_html):
    labelled = [
        element
        for element in _search_inputs(home_html)
        if _attr(element, "placeholder") == SEARCH_HINT
        and _attr(element, "aria-label") == SEARCH_HINT
    ]
    assert len(labelled) == 1


@pytest.mark.postgres
@pytest.mark.django_db
def test_home_topic_grid_shows_its_heading(home_html):
    assert _element_count(home_html, "h2", "Browse by Topic") == 1


@pytest.mark.postgres
@pytest.mark.django_db
def test_style_guide_search_boxes_all_have_a_placeholder_and_a_label(
    style_guide_html,
):
    inputs = _search_inputs(style_guide_html)
    assert inputs
    for element in inputs:
        assert _attr(element, "placeholder"), element
        assert _attr(element, "aria-label"), element


@pytest.mark.postgres
@pytest.mark.django_db
def test_style_guide_topic_grid_shows_its_heading(style_guide_html):
    assert _element_count(style_guide_html, "h2", "Browse by Topic") == 1
