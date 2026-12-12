"""Postgres tests for the c-atoms.icon atom, through the pages that use it.

The signed-in home page carries the user-menu chevron (style="solid");
the password-reset-complete page passes a solid style through
auth-status, and the logout page an empty one. Between them they cover
both icon styles and the empty prop.
"""

import re

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

ICON_CLASS = "inline-flex items-center justify-center"
CHEVRON_CLASS = f"{ICON_CLASS} w-4 h-4 text-greyscale-400"
AUTH_STATUS_CLASS = f"{ICON_CLASS} w-12 h-12"


def _icons(content, class_prefix):
    pattern = rf'(<span class="{re.escape(class_prefix)}[^>]*>)\s*(<svg[^>]*>)'
    return re.findall(pattern, content)


def _assert_props_stay_off_the_span(span):
    assert " style=" not in span
    assert " name=" not in span
    assert span.count(" class=") == 1


def _assert_solid(svg):
    assert 'fill="currentColor"' in svg
    assert "stroke=" not in svg


@pytest.fixture
def signed_in(client):
    user = get_user_model().objects.create_user(
        username="icon_user", email="icon@example.com", password="pw"
    )
    client.force_login(user)
    return client


def test_user_menu_chevron_renders_solid_without_its_props_as_attributes(
    signed_in,
):
    content = signed_in.get(reverse("pages:home")).content.decode()

    icons = _icons(content, CHEVRON_CLASS)
    assert icons
    for span, svg in icons:
        _assert_props_stay_off_the_span(span)
        _assert_solid(svg)


def test_solid_auth_status_icon_has_no_style_attribute(client):
    response = client.get(reverse("account_reset_password_from_key_done"))

    [(span, svg)] = _icons(response.content.decode(), AUTH_STATUS_CLASS)
    _assert_props_stay_off_the_span(span)
    _assert_solid(svg)


def test_outline_auth_status_icon_has_no_style_attribute(signed_in):
    response = signed_in.get(reverse("account_logout"))

    [(span, svg)] = _icons(response.content.decode(), AUTH_STATUS_CLASS)
    _assert_props_stay_off_the_span(span)
    assert 'fill="none"' in svg
    assert 'stroke="currentColor"' in svg
