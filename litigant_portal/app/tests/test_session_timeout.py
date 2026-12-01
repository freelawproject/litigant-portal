"""Postgres tests: idle anonymous sessions end, and a half-done account
step gets a longer limit.

Sessions are stored in the database, so every test here is
postgres-marked. Each test sets the last activity time in the session
itself instead of waiting.
"""

import time

import pytest
from allauth.account.forms import default_token_generator
from allauth.account.utils import user_pk_to_url_str
from allauth.mfa.totp.internal.auth import (
    TOTP,
    format_hotp_value,
    generate_totp_secret,
    hotp_value,
)
from django.contrib.auth import get_user_model
from django.shortcuts import resolve_url
from django.urls import reverse

from litigant_portal.app.models import UserIdentity, Variable, VariableAnswer
from litigant_portal.app.models.choices import VariableDataType
from litigant_portal.app.permissions import Tier
from litigant_portal.app.services.user import user_create
from litigant_portal.app.session import (
    ACCOUNT_STEP_KEYS,
    ANONYMOUS_SESSION_KEY,
    LAST_ACTIVITY_KEY,
)

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

HOME = "/"
TIMEOUT = 300
# allauth's own limit for a half-done sign-in.
ACCOUNT_STEP_TIMEOUT = 15 * 60
EMAIL = "u@example.com"
PASSWORD = "a-long-enough-password"


@pytest.fixture(autouse=True)
def timeout(settings):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = TIMEOUT


def _session(client, idle_seconds, **data):
    session = client.session
    session.update(data)
    session[LAST_ACTIVITY_KEY] = int(time.time()) - idle_seconds
    session.save()
    return session.session_key


def test_an_idle_anonymous_session_is_gone_on_the_next_request(client):
    old_key = _session(client, TIMEOUT + 1, answer="Cass")
    client.get(HOME)
    assert "answer" not in client.session
    assert client.session.session_key != old_key


def test_a_request_inside_the_limit_moves_the_time_forward(client):
    _session(client, TIMEOUT - 10, answer="Cass")
    before = int(time.time())
    client.get(HOME)
    assert client.session["answer"] == "Cass"
    assert client.session[LAST_ACTIVITY_KEY] >= before


def test_a_logged_in_user_with_an_old_time_is_not_touched(client):
    user = get_user_model().objects.create_user(username="u", password="p")
    client.force_login(user)
    _session(client, TIMEOUT + 1, answer="Cass")
    client.get(HOME)
    assert client.session["_auth_user_id"] == str(user.pk)
    assert client.session["answer"] == "Cass"


def test_zero_turns_the_timeout_off(client, settings):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 0
    _session(client, TIMEOUT + 1, answer="Cass")
    client.get(HOME)
    assert client.session["answer"] == "Cass"


def _open_gate(client, settings):
    settings.SITE_PASSWORD = "letmein-test"
    client.post(HOME, {"site_password": "letmein-test"})


def test_the_site_gate_stays_open_after_a_timeout(client, settings):
    _open_gate(client, settings)
    _session(client, TIMEOUT + 1, answer="Cass")
    response = client.get(HOME)
    assert b"This site is under development" not in response.content
    assert "answer" not in client.session


def test_a_visitor_without_a_session_gets_no_session_cookie(client, settings):
    response = client.get(HOME)
    assert settings.SESSION_COOKIE_NAME not in response.cookies


# A view that makes the session must also start the clock, or a visitor
# who saves one answer and leaves would never time out.
def test_a_session_made_during_the_request_gets_a_time(client, settings):
    settings.DEPLOYMENT_ENV = "dev"
    before = int(time.time())
    client.post(reverse("pages:start_over"))
    assert client.session[LAST_ACTIVITY_KEY] >= before


def test_the_code_step_of_a_sign_in_outlasts_the_normal_limit(
    client, frozen_clock
):
    user_create(email=EMAIL, password=PASSWORD, role=Tier.COURT_ADMIN)
    secret = generate_totp_secret()
    TOTP.activate(get_user_model().objects.get(email=EMAIL), secret)
    client.post(
        reverse("account_login"), {"login": EMAIL, "password": PASSWORD}
    )
    _session(client, TIMEOUT + 1)

    code = format_hotp_value(hotp_value(secret, int(time.time()) // 30))
    client.post(reverse("mfa_authenticate"), {"code": code})

    assert "_auth_user_id" in client.session


def test_the_set_password_page_outlasts_the_normal_limit(client):
    user = get_user_model().objects.create_user(
        username=EMAIL, email=EMAIL, password=PASSWORD
    )
    link = reverse(
        "account_reset_password_from_key",
        kwargs={
            "uidb36": user_pk_to_url_str(user),
            "key": default_token_generator.make_token(user),
        },
    )
    set_password_url = client.get(link)["Location"]
    _session(client, TIMEOUT + 1)

    response = client.get(set_password_url)

    assert not response.context.get("token_fail")
    assert "password1" in response.context["form"].fields


@pytest.mark.parametrize("key", ACCOUNT_STEP_KEYS)
def test_an_account_step_still_ends_after_its_own_limit(client, key):
    _session(client, ACCOUNT_STEP_TIMEOUT + 1, **{key: "x"})
    client.get(HOME)
    assert key not in client.session


def test_login_after_a_timeout_does_not_offer_the_old_answers(
    client, settings
):
    get_user_model().objects.create_user(
        username=EMAIL, email=EMAIL, password=PASSWORD
    )
    old_key = _session(client, TIMEOUT + 1)
    identity = UserIdentity.objects.create(session_key=old_key)
    VariableAnswer.objects.create(
        identity=identity,
        variable=Variable.objects.create(
            name="county", data_type=VariableDataType.TEXT
        ),
        value="Cass",
    )
    session = client.session
    session[ANONYMOUS_SESSION_KEY] = old_key
    session.save()

    response = client.post(
        reverse("account_login"), {"login": EMAIL, "password": PASSWORD}
    )

    assert response["Location"] == resolve_url(settings.LOGIN_REDIRECT_URL)
    assert ANONYMOUS_SESSION_KEY not in client.session
