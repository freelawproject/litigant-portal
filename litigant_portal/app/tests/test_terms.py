"""Tests for the Terms of Use page.

The text guard is DB-free and runs in the fast suite; the page and
acceptance tests are postgres-marked.
"""

import hashlib
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from litigant_portal.app.models import Site, UserProfile
from litigant_portal.app.services.user import user_terms_accept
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


def _user():
    return get_user_model().objects.create_user(
        username="new@example.com", email="new@example.com"
    )


@pytest.mark.postgres
@pytest.mark.django_db
def test_accepting_the_terms_stores_the_version_and_the_time():
    user = _user()
    before = timezone.now()

    user_terms_accept(user=user, version="2026-12-01")

    profile = UserProfile.objects.get(user=user)
    assert profile.terms_version == "2026-12-01"
    assert before <= profile.terms_accepted_at <= timezone.now()


@pytest.mark.postgres
@pytest.mark.django_db
def test_accepting_newer_terms_replaces_the_stored_acceptance():
    user = _user()
    UserProfile.objects.create(user=user, name="Sam Doe")
    user_terms_accept(user=user, version="2026-12-01")
    first = UserProfile.objects.get(user=user).terms_accepted_at

    user_terms_accept(user=user, version="2027-03-15")

    profile = UserProfile.objects.get(user=user)
    assert profile.terms_version == "2027-03-15"
    assert profile.terms_accepted_at > first
    assert profile.name == "Sam Doe"


@pytest.mark.postgres
@pytest.mark.django_db
def test_a_profile_starts_with_no_stored_acceptance():
    profile = UserProfile.objects.create(user=_user())

    assert profile.terms_accepted_at is None
    assert profile.terms_version == ""
