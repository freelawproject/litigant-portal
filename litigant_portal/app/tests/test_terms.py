"""Tests for the Terms of Use page.

The text guard is DB-free and runs in the fast suite; the page tests are
postgres-marked.
"""

import hashlib
from pathlib import Path

import pytest
from django.conf import settings
from django.urls import reverse

from litigant_portal.app.models import Site
from litigant_portal.app.terms import TERMS_VERSION

TERMS_TEXT = (
    Path(settings.BASE_DIR) / "app" / "templates" / "pages" / "terms_text.html"
)
# The version and the text it names. A change to the wording needs a new
# TERMS_VERSION, then both values here. A markup-only change needs the hash.
PINNED_VERSION = "2026-12-01"
PINNED_TEXT_SHA256 = (
    "8daf8158c147560b4521e092a82955dcdfb8ee8d9addea63ea23da07b1bb9c56"
)


def test_terms_text_changes_only_with_a_new_version():
    digest = hashlib.sha256(TERMS_TEXT.read_bytes()).hexdigest()

    assert (TERMS_VERSION, digest) == (PINNED_VERSION, PINNED_TEXT_SHA256), (
        "terms_text.html or TERMS_VERSION changed. If the wording changed, "
        "give it a new TERMS_VERSION and update both pinned values. If only "
        "the markup changed, update the pinned hash alone."
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_terms_page_shows_the_heading_and_the_text(client):
    html = client.get(reverse("pages:terms")).content.decode()

    assert "Terms of Use" in html.split("<h1", 1)[1].split("</h1>", 1)[0]
    assert "We Are Not Your Lawyer" in html
    assert "Questions about these Terms of Use" in html


@pytest.mark.postgres
@pytest.mark.django_db
def test_terms_page_ends_with_the_court_addendum(client):
    Site.objects.update(
        court_name="Alpha District Court",
        terms_addendum="File in person.\n\nBring two copies.",
    )

    html = client.get(reverse("pages:terms")).content.decode()

    addendum = html.split("Questions about these Terms of Use", 1)[1]
    assert "Addendum for Alpha District Court" in addendum
    assert "<p>File in person.</p>" in addendum
    assert "<p>Bring two copies.</p>" in addendum


@pytest.mark.postgres
@pytest.mark.django_db
def test_terms_page_has_no_addendum_section_without_an_addendum(client):
    Site.objects.update(court_name="Alpha District Court", terms_addendum="")

    html = client.get(reverse("pages:terms")).content.decode()

    assert "Addendum for" not in html


@pytest.mark.postgres
@pytest.mark.django_db
def test_signup_page_links_to_the_terms_and_privacy_pages(client, settings):
    # The court setting: signup has the sentence, not the checkbox.
    settings.DEPLOYMENT_ENV = "prod"

    html = client.get(reverse("account_signup")).content.decode()

    assert f'href="{reverse("pages:terms")}"' in html
    assert f'href="{reverse("pages:privacy")}"' in html
