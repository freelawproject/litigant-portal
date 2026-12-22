"""Tests for the signed-in blocks on the two-door home page.

``client.force_login()`` skips the account adapter, so a first sign-in
goes through the real signup or login page. All tests render the page
and need postgres.
"""

import re

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.urls import reverse
from django.utils import timezone

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

EMAIL = "new@example.com"
PASSWORD = "a-long-new-passphrase-42"
SIGNED_IN = (
    "You are signed in. We save your chats and answers to your account."
)
TOAST = "Successfully signed in as"
CONFIRMED_TOAST = "You have confirmed"


@pytest.fixture
def new_home(settings):
    settings.DEPLOYMENT_ENV = "dev"


def _signup(client, **extra):
    client.post(
        reverse("account_signup"),
        {
            "email": EMAIL,
            "password1": PASSWORD,
            "password2": PASSWORD,
            "terms": "on",
            **extra,
        },
    )


def _login(client):
    client.post(
        reverse("account_login"), {"login": EMAIL, "password": PASSWORD}
    )


def _confirm_link():
    return re.search(r"https?://\S+", mail.outbox[-1].body).group()


def _home(client):
    return client.get(reverse("pages:home")).content.decode()


def _message(content):
    match = re.search(
        r'<div role="status"[^>]*>\s*' + re.escape(SIGNED_IN), content
    )
    return match and match.group()


def test_first_sign_in_shows_the_message_in_main_before_the_heading(
    client, new_home
):
    _signup(client)

    content = _home(client)

    message = _message(content)
    assert message is not None
    assert "bg-green-100" in message
    main = re.search(r"<main\b.*?</main>", content, re.S).group()
    assert main.index(message) < main.index("<h1")


def test_second_visit_to_home_has_no_message(client, new_home):
    _signup(client)
    _home(client)

    assert _message(_home(client)) is None


def test_signing_in_again_shows_no_message(client, new_home):
    _signup(client)
    _home(client)
    client.post(reverse("account_logout"))

    _login(client)

    content = _home(client)
    assert client.session.get("_auth_user_id")
    assert _message(content) is None
    assert TOAST in content


def test_first_sign_in_to_home_has_no_sign_in_toast(client, new_home):
    _signup(client)

    assert TOAST not in _home(client)


def test_first_sign_in_to_another_page_keeps_the_sign_in_toast(
    client, new_home
):
    _signup(client, next=reverse("pages:chat"))

    assert TOAST in client.get(reverse("pages:chat")).content.decode()


def test_first_sign_in_to_another_page_shows_no_message_on_home_later(
    client, new_home
):
    _signup(client, next=reverse("pages:chat"))

    assert _message(_home(client)) is None


def test_anonymous_visitor_sees_no_message(client, new_home):
    assert _message(_home(client)) is None


def test_account_that_signed_in_before_sees_no_message(client, new_home):
    get_user_model().objects.create_user(
        username=EMAIL,
        email=EMAIL,
        password=PASSWORD,
        last_login=timezone.now(),
    )

    _login(client)

    assert client.session.get("_auth_user_id")
    assert _message(_home(client)) is None


def test_old_home_keeps_the_message_for_the_new_home(client, settings):
    settings.DEPLOYMENT_ENV = "prod"
    _signup(client)

    content = _home(client)
    assert _message(content) is None
    assert TOAST in content

    settings.DEPLOYMENT_ENV = "dev"
    assert _message(_home(client)) is not None


def test_confirming_the_email_in_the_signup_browser_shows_the_message(
    client, new_home, settings
):
    settings.ACCOUNT_EMAIL_VERIFICATION = "mandatory"
    _signup(client)

    assert _message(_home(client)) is None

    response = client.post(_confirm_link())

    assert response["Location"] == reverse("pages:home")
    content = _home(client)
    assert _message(content) is not None
    assert TOAST not in content
    assert CONFIRMED_TOAST not in content


def test_confirming_in_another_browser_shows_the_message_at_sign_in(
    client, new_home, settings
):
    settings.ACCOUNT_EMAIL_VERIFICATION = "mandatory"
    _signup(client)
    other = type(client)()
    other.post(_confirm_link())

    login_page = other.get(reverse("account_login")).content.decode()
    assert CONFIRMED_TOAST in login_page

    _login(other)

    assert _message(_home(other)) is not None
