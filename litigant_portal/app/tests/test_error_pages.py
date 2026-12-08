"""Tests for the branded error pages.

The test client runs with DEBUG off, so Django renders 404.html for a page
that does not exist and calls handler500 for a crash. The 404 tests need
the database: the page extends base.html, whose context processors read the
site. The 500 tests are DB-free, because the 500 page must render with the
database down.
"""

import re

import pytest
from django.core.cache import cache
from django.db import OperationalError, connections
from django.test import Client
from django.urls import reverse

from litigant_portal.app.cache import SITE_CACHE_KEY
from litigant_portal.app.models import Site
from litigant_portal.app.views.errors import server_error

ERROR_404_PREVIEW = "/style-guide/errors/404/"
ERROR_500_PREVIEW = "/style-guide/errors/500/"
ERROR_500_HEADING = "Sorry, there is a problem with this site"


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


@pytest.fixture
def database_down(monkeypatch):
    def refuse(*args, **kwargs):
        raise OperationalError("could not connect to server")

    monkeypatch.setattr(
        type(connections["default"]), "ensure_connection", refuse
    )
    # The blank Site the fast suite caches would let the page render
    # without asking the database.
    cache.delete(SITE_CACHE_KEY)


@pytest.fixture
def crash_client():
    return Client(raise_request_exception=False)


def test_with_the_database_down_a_crash_shows_the_branded_500(
    database_down, crash_client
):
    response = crash_client.get(reverse("pages:home"))

    assert response.status_code == 500
    html = _text(response)
    assert re.search(rf"<h1\b[^>]*>\s*{ERROR_500_HEADING}\s*</h1>", html)
    assert "Try again later." in html
    home = reverse("pages:home")
    assert re.search(rf'<a href="{home}"[^>]*>\s*Try again\s*</a>', html)
    assert re.search(
        rf'<a href="{home}"[^>]*>\s*Go to the home page\s*</a>', html
    )
    assert re.search(
        r'<a href="mailto:info@free.law"[^>]*>\s*info@free.law\s*</a>', html
    )
    assert "Error code: 500" in html
    assert "<script" not in html


def test_try_again_links_to_the_failed_url_with_its_query_string(
    database_down, crash_client
):
    response = crash_client.get(reverse("pages:home") + "?q=rent&page=2")

    assert re.search(
        r'<a href="/\?q=rent&amp;page=2"[^>]*>\s*Try again\s*</a>',
        _text(response),
    )


def test_try_again_stays_on_this_site_when_the_path_starts_with_two_slashes(
    rf,
):
    # The test client reads "//host/x" as a host, so set the path directly.
    request = rf.get("/")
    request.path = "//other.example/x"

    response = server_error(request)

    assert re.search(
        r'<a href="/other.example/x"[^>]*>\s*Try again\s*</a>',
        _text(response),
    )


def test_a_crashed_form_post_offers_no_try_again_link(
    database_down, crash_client
):
    html = _text(crash_client.post(reverse("pages:home")))

    assert "Error code: 500" in html
    assert not re.search(r">\s*Try again\s*</a>", html)
    home = reverse("pages:home")
    assert re.search(
        rf'<a href="{home}"[^>]*>\s*Go to the home page\s*</a>', html
    )


def test_500_tab_title_matches_the_heading(database_down, crash_client):
    html = _text(crash_client.get(reverse("pages:home")))

    assert re.search(
        rf"<title>\s*{ERROR_500_HEADING} - Litigant Portal\s*</title>", html
    )


def test_500_text_gives_the_anonymous_session_timeout_in_minutes(
    database_down, crash_client, settings
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 300

    html = _text(crash_client.get(reverse("pages:home")))

    assert (
        "your answers are no longer shown here after 5 minutes without"
        " activity" in html
    )
    assert "erased" not in html


def test_500_text_rounds_the_timeout_down_to_whole_minutes(
    database_down, crash_client, settings
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 150

    html = _text(crash_client.get(reverse("pages:home")))

    assert "no longer shown here after 2 minutes" in html


@pytest.mark.parametrize("seconds", [0, 40], ids=["off", "under-a-minute"])
def test_500_text_leaves_out_the_timeout_when_off_or_under_a_minute(
    database_down, crash_client, settings, seconds
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = seconds

    html = _text(crash_client.get(reverse("pages:home")))

    assert "no longer shown here" not in html
    assert "Try again later." in html


def test_when_the_500_page_fails_to_render_a_plain_500_is_sent(
    database_down, crash_client, monkeypatch
):
    def broken(*args, **kwargs):
        raise RuntimeError("template failed")

    monkeypatch.setattr(
        "litigant_portal.app.views.errors.render_to_string", broken
    )

    response = crash_client.get(reverse("pages:home"))

    assert response.status_code == 500
    assert response["Content-Type"].startswith("text/plain")
    assert response.content.decode() == (
        f"{ERROR_500_HEADING}. Try again later.\n"
    )


def test_500_preview_shows_the_branded_page_while_debug_is_on(
    client, settings
):
    settings.DEBUG = True
    settings.DEPLOYMENT_ENV = "dev"

    response = client.get(ERROR_500_PREVIEW)

    assert response.status_code == 500
    html = _text(response)
    assert re.search(rf"<h1\b[^>]*>\s*{ERROR_500_HEADING}\s*</h1>", html)
    assert re.search(
        rf'<a href="{ERROR_500_PREVIEW}"[^>]*>\s*Try again\s*</a>', html
    )
