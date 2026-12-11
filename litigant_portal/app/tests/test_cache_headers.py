"""Tests for the no-store header on Django responses.

The middleware tests are DB-free; the page tests are postgres-marked.
"""

import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import reverse

from litigant_portal.app.middleware import NoStoreMiddleware


def _respond(response):
    request = RequestFactory().get("/")
    return NoStoreMiddleware(lambda request: response)(request)


def test_response_without_cache_control_gets_no_store():
    response = _respond(HttpResponse())

    assert "no-store" in response["Cache-Control"]


def test_response_with_its_own_cache_control_is_not_changed():
    response = HttpResponse()
    response["Cache-Control"] = "no-cache"

    assert _respond(response)["Cache-Control"] == "no-cache"


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    ("url", "status"),
    [
        (reverse("pages:home"), 200),
        (reverse("pages:chat"), 200),
        (reverse("pages:about"), 200),
        (reverse("assistant:thread_list"), 200),
        (reverse("pages:profile"), 302),
        ("/no-such-page/", 404),
    ],
    ids=["home", "chat", "about", "thread-list", "redirect", "not-found"],
)
def test_pages_send_no_store(client, url, status):
    response = client.get(url)

    assert response.status_code == status
    assert "no-store" in response["Cache-Control"]
