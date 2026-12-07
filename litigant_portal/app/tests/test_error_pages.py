"""Tests for the branded error pages.

The test client runs with DEBUG off, so Django renders 404.html for a page
that does not exist. The 404 tests need the database: the page extends
base.html, whose context processors read the site.
"""

import re

import pytest
from django.core.cache import cache
from django.urls import reverse

from litigant_portal.app.cache import SITE_CACHE_KEY
from litigant_portal.app.models import Site

ERROR_404_PREVIEW = "/style-guide/errors/404/"


def _text(response):
    return re.sub(r"\s+", " ", response.content.decode())


def _assert_branded_404(response):
    assert response.status_code == 404
    html = _text(response)
    assert re.search(r"<h1\b[^>]*>\s*Page not found\s*</h1>", html)
    assert "We're sorry, we can't find the page you're looking for." in html
    home = reverse("pages:home")
    help_page = reverse("pages:help")
    assert re.search(
        rf'<a href="{home}"[^>]*>\s*Go to the home page\s*</a>', html
    )
    assert re.search(rf'<a href="{help_page}"[^>]*>\s*Get help\s*</a>', html)
    assert "Error code: 404" in html


@pytest.mark.postgres
@pytest.mark.django_db
def test_unknown_url_shows_the_branded_404(client):
    _assert_branded_404(client.get("/no-such-page/"))


@pytest.mark.postgres
@pytest.mark.django_db
def test_missing_topic_flow_shows_the_branded_404(client):
    _assert_branded_404(
        client.get(reverse("pages:topic_flow", args=["x", "y", "z"]))
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_404_header_shows_the_court_name_saved_on_the_site(client):
    site = Site.objects.get()
    site.court_name = "Alpha City Court"
    site.save()
    cache.delete(SITE_CACHE_KEY)

    response = client.get("/no-such-page/")

    assert response.status_code == 404
    assert "Alpha City Court" in response.content.decode()


@pytest.mark.postgres
@pytest.mark.django_db
def test_404_preview_shows_the_branded_page_while_debug_is_on(
    client, settings
):
    settings.DEBUG = True
    settings.DEPLOYMENT_ENV = "dev"

    _assert_branded_404(client.get(ERROR_404_PREVIEW))
