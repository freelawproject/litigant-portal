"""Postgres tests: idle anonymous sessions end, the next page says why,
/api/session/ reports the time left, anonymous pages carry the warning
modal, and a half-done account step gets a longer limit.

Sessions are stored in the database, so every test here is
postgres-marked. Each test sets the last activity time in the session
itself instead of waiting.
"""

import json
import re
import time
from urllib.parse import urlencode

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

from litigant_portal.app.models import (
    ChatThread,
    FlowViewState,
    Topic,
    TopicFlow,
    TopicFlowSection,
    UserIdentity,
    Variable,
    VariableAnswer,
)
from litigant_portal.app.permissions import Tier
from litigant_portal.app.services.user import user_create
from litigant_portal.app.session import (
    ACCOUNT_STEP_KEYS,
    ANONYMOUS_SESSION_KEY,
    LAST_ACTIVITY_KEY,
)
from litigant_portal.state.models import VariableDataType
from litigant_portal.state.selectors import flow_state

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

HOME = "/"
STATUS = reverse("session_status")
TIMEOUT = 300
# allauth's own limit for a half-done sign-in.
ACCOUNT_STEP_TIMEOUT = 15 * 60
EMAIL = "u@example.com"
PASSWORD = "a-long-enough-password"
NOTICE = "Your session ended because this page was not used for a while."
# A closable alert: the atom's dismissible form, text first, then Close.
STICKY_ALERT_RE = re.compile(
    r'<div role="\w+"[^>]*x-data="autoDismiss" x-show="show"[^>]*>\s*'
    r'<div class="flex-1">([^<]*)</div>\s*'
    r'<button type="button"[^>]*aria-label="Close"[^>]*x-on:click="dismiss"'
)
TIMED_TOAST_RE = re.compile(
    r'<div x-data="autoDismiss"[^>]*\bauto-dismiss-5000\b[^>]*>'
    r"\s*<div role=\"status\"[^>]*>([^<]*)"
)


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


def test_timeout_isolates_guided_state_and_chat_without_deleting_them(client):
    threads_url = "/api/agents/assistant/threads/"
    client.get(threads_url)
    old_key = client.session.session_key
    identity = UserIdentity.objects.get(session_key=old_key)
    flow = TopicFlow.objects.create(
        topic=Topic.objects.create(court="test", slug="test", title="Test"),
        slug="standard",
        name="Test guide",
        enabled=True,
        layout=["overview"],
    )
    TopicFlowSection.objects.create(
        flow=flow, key="overview", heading="Overview", content="Read this."
    )
    answer = VariableAnswer.objects.create(
        identity=identity,
        variable=Variable.objects.create(name="county", is_private=True),
        value="Cass",
        reviewed=True,
    )
    current = flow_state(identity=identity, flow=flow)
    viewed = {"overview": current.projection.components[0].signature}
    view = FlowViewState.objects.create(
        identity=identity, flow=flow, viewed=viewed
    )
    thread = ChatThread.objects.create(identity=identity)
    thread.messages.create(data={"role": "user", "content": "My question"})
    guide_url = "/t/test/test/standard/"
    assert client.get(guide_url).context["section_links"][0]["complete"]
    assert client.get(threads_url).json()["threads"][0]["id"] == str(thread.pk)

    _session(client, TIMEOUT + 1)
    response = client.get(guide_url)

    assert response.status_code == 200
    assert not response.context["section_links"][0]["complete"]
    assert client.get(threads_url).json()["threads"] == []
    assert client.get(f"{threads_url}{thread.pk}/").status_code == 404
    new_identity = UserIdentity.objects.get(
        session_key=client.session.session_key
    )
    assert new_identity.pk != identity.pk
    fresh = flow_state(identity=new_identity, flow=flow)
    assert fresh.state.facts == {}
    assert fresh.state.viewed == {}
    answer.refresh_from_db()
    view.refresh_from_db()
    thread.refresh_from_db()
    assert {answer.identity_id, view.identity_id, thread.identity_id} == {
        identity.pk
    }
    assert answer.value == "Cass"
    assert view.viewed == viewed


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
    client.get(HOME)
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


def test_the_page_after_a_timeout_shows_a_notice_with_a_close_button(client):
    _session(client, TIMEOUT + 1, answer="Cass")
    content = client.get(HOME).content.decode()
    notices = STICKY_ALERT_RE.findall(content)
    assert len(notices) == 1
    assert notices[0].startswith(NOTICE)
    assert NOTICE not in "".join(TIMED_TOAST_RE.findall(content))


# The request that ends the session is often not a page, and has no
# language of its own. The notice takes the language of the page it shows on.
def test_the_notice_is_translated_when_the_page_shows_it(client, monkeypatch):
    _session(client, TIMEOUT + 1, answer="Cass")
    client.get(reverse("health"))
    monkeypatch.setattr(
        "litigant_portal.app.context_processors.gettext",
        lambda text: f"es:{text}",
        raising=False,
    )
    notices = STICKY_ALERT_RE.findall(client.get(HOME).content.decode())
    assert len(notices) == 1
    assert notices[0].startswith(f"es:{NOTICE}")


def test_the_notice_shows_once(client):
    _session(client, TIMEOUT + 1, answer="Cass")
    client.get(HOME)
    assert NOTICE not in client.get(HOME).content.decode()


def test_a_request_inside_the_limit_shows_no_notice(client):
    _session(client, TIMEOUT - 10, answer="Cass")
    assert NOTICE not in client.get(HOME).content.decode()


def test_a_normal_message_still_shows_as_a_timed_toast(client, settings):
    settings.DEPLOYMENT_ENV = "dev"
    content = client.post(
        reverse("pages:start_over"), follow=True
    ).content.decode()
    toasts = TIMED_TOAST_RE.findall(content)
    assert [t.strip() for t in toasts] == [
        "Started over. Your chats and answers are cleared."
    ]
    assert STICKY_ALERT_RE.findall(content) == []


def test_the_style_guide_shows_the_closable_alert(client, settings):
    settings.DEPLOYMENT_ENV = "dev"
    response = client.get(reverse("pages:style_guide"))
    assert response.status_code == 200
    assert STICKY_ALERT_RE.findall(response.content.decode()) == [
        "Info alert that stays until closed."
    ]


def _stamp(client):
    return client.session[LAST_ACTIVITY_KEY]


def test_get_session_status_does_not_move_the_time_forward(client):
    _session(client, 100, answer="Cass")
    stamp = _stamp(client)
    response = client.get(STATUS)
    assert TIMEOUT - 101 <= response.json()["seconds_left"] <= TIMEOUT - 100
    assert _stamp(client) == stamp
    assert response["Cache-Control"].startswith("max-age=0")


def test_post_session_status_moves_the_time_forward(client):
    _session(client, 100, answer="Cass")
    response = client.post(STATUS)
    assert response.json()["seconds_left"] == TIMEOUT
    assert client.session["answer"] == "Cass"


@pytest.mark.parametrize("method", ["get", "post"])
def test_session_status_on_an_ended_session_answers_zero(client, method):
    _session(client, TIMEOUT + 1, answer="Cass")
    response = getattr(client, method)(STATUS)
    assert response.json()["seconds_left"] == 0
    assert "answer" not in client.session


# A page load after the end must not start a new countdown, or an idle
# page would time out and reload again and again.
def test_a_page_load_after_the_end_starts_no_new_countdown(client, settings):
    _open_gate(client, settings)
    _session(client, TIMEOUT + 1, answer="Cass")
    assert client.get(STATUS).json()["seconds_left"] == 0
    client.get(HOME)
    assert client.get(STATUS).json()["seconds_left"] is None


# The page reloads when the marker changes: a new session has replaced the
# one it was drawn with.
def test_session_status_marks_the_session_without_showing_its_key(client):
    key = _session(client, 100, answer="Cass")
    first = client.get(STATUS).json()["session"]
    assert first and first not in key and key not in first
    assert client.post(STATUS).json()["session"] == first


def test_a_new_session_after_a_timeout_has_another_marker(client, settings):
    settings.DEPLOYMENT_ENV = "dev"
    _session(client, 100, answer="Cass")
    first = client.get(STATUS).json()["session"]
    _session(client, TIMEOUT + 1)
    client.post(reverse("pages:start_over"))
    second = client.get(STATUS).json()["session"]
    assert second and second != first


def test_session_status_without_a_session_answers_no_timeout(client):
    response = client.get(STATUS)
    assert response.json() == {"seconds_left": None, "session": None}
    assert "sessionid" not in response.cookies


def test_session_status_counts_down_to_the_longer_limit(client):
    _session(client, 100, **{ACCOUNT_STEP_KEYS[0]: "x"})
    seconds = client.get(STATUS).json()["seconds_left"]
    assert ACCOUNT_STEP_TIMEOUT - 101 <= seconds <= ACCOUNT_STEP_TIMEOUT - 100


def test_session_status_for_a_logged_in_user_answers_no_timeout(client):
    client.force_login(
        get_user_model().objects.create_user(username="u", password="p")
    )
    assert client.post(STATUS).json()["seconds_left"] is None


def test_session_status_with_the_timeout_off_answers_no_timeout(
    client, settings
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 0
    _session(client, 100, answer="Cass")
    assert client.get(STATUS).json()["seconds_left"] is None


@pytest.mark.parametrize(
    ("url", "body", "content_type"),
    [
        (
            "browser_log",
            urlencode({"options": json.dumps({"type": "info", "msg": "x"})}),
            "application/x-www-form-urlencoded",
        ),
        ("csp_report", json.dumps({"csp-report": {}}), "application/json"),
    ],
    ids=["browser-log", "csp-report"],
)
def test_a_background_request_does_not_move_the_time_forward(
    client, url, body, content_type
):
    _session(client, 100, answer="Cass")
    stamp = _stamp(client)
    response = client.post(reverse(url), body, content_type=content_type)
    assert response.status_code < 300
    assert _stamp(client) == stamp


MODAL_RE = re.compile(
    r'<div x-data="sessionTimeout" data-url="/api/session/"'
    r' data-csrf-token="[^"]+" data-timeout="(\d+)">\s*'
    r'<dialog id="session-timeout"[^>]*x-ref="dialog" x-on:cancel="stillHere"'
)


@pytest.mark.parametrize(
    "url", [HOME, reverse("account_login")], ids=["home", "login"]
)
def test_an_anonymous_page_has_the_modal(client, url):
    content = client.get(url).content.decode()
    assert MODAL_RE.findall(content) == [str(TIMEOUT)]
    assert re.search(
        r'<button[^>]*x-on:click="stillHere"[^>]*>\s*I\'m still here\s*</button>',
        content,
    )


def test_a_logged_in_page_has_no_modal(client):
    client.force_login(
        get_user_model().objects.create_user(username="u", password="p")
    )
    assert 'x-data="sessionTimeout"' not in client.get(HOME).content.decode()


def test_with_the_timeout_off_the_page_has_no_modal(client, settings):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = 0
    assert 'x-data="sessionTimeout"' not in client.get(HOME).content.decode()
