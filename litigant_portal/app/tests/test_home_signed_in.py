"""Tests for the signed-in blocks on the two-door home page: the first
sign-in message and the pick-up card.

``client.force_login()`` skips the account adapter, so a first sign-in
goes through the real signup or login page, and a forced login is a
person signing in again. All tests render the page and need postgres.
"""

import re

import pytest
from django.contrib.auth import get_user_model
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from litigant_portal.app.models import ChatThread, UserIdentity, Variable
from litigant_portal.app.services.chat_engine import chat_message_create
from litigant_portal.app.services.user import user_identity_ensure
from litigant_portal.app.session import TERMS_AGREED_KEY
from litigant_portal.app.terms import TERMS_VERSION
from litigant_portal.state.services import variable_answer_set

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

EMAIL = "new@example.com"
PASSWORD = "a-long-new-passphrase-42"
SIGNED_IN = (
    "You are signed in. We save your chats and answers to your account."
)
PICK_UP = "Pick up where you left off"
CHATS_ROW = "Your previous chats"
ANSWERS_ROW = "Your saved answers"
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


def _signed_in_again(client):
    user = get_user_model().objects.create_user(username=EMAIL, email=EMAIL)
    client.force_login(user)
    return user_identity_ensure(user=user)


def _guest(client):
    session = client.session
    session[TERMS_AGREED_KEY] = TERMS_VERSION
    session.save()
    client.get("/api/agents/assistant/threads/")
    return UserIdentity.objects.get(session_key=client.session.session_key)


def _chat(identity):
    thread = ChatThread.objects.create(
        identity=identity, thread_type="user_chat", description="Name change"
    )
    chat_message_create(
        thread_id=thread.id,
        data={"role": "user", "content": "How do I change my name?"},
        model="gpt-5-mini",
        num_tokens=0,
    )


def _answer(identity):
    variable_answer_set(
        identity=identity,
        variable=Variable.objects.create(name="full_name", label="Full name"),
        value="Sam Doe",
    )


def _card(content):
    match = re.search(
        r'<section\b[^>]*class="[^"]*pick-up-card.*?</section>', content, re.S
    )
    return match and match.group()


def _rows(card):
    return [
        (
            target,
            re.sub(
                r"<svg.*?</svg>|<[^>]+>|\s+", " ", inner, flags=re.S
            ).strip(),
        )
        for target, inner in re.findall(
            r'<button\b[^>]*popovertarget="([^"]*)"[^>]*>(.*?)</button>',
            card,
            re.S,
        )
    ]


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
    _chat(user_identity_ensure(user=get_user_model().objects.get()))

    content = _home(client)

    assert _message(content) is None
    assert _card(content) is not None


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


def test_signed_in_again_with_chats_and_answers_shows_both_rows(
    client, new_home
):
    identity = _signed_in_again(client)
    _chat(identity)
    _answer(identity)

    card = _card(_home(client))

    assert PICK_UP in card
    assert SIGNED_IN in card
    assert _rows(card) == [
        ("frame-left", CHATS_ROW),
        ("frame-right", ANSWERS_ROW),
    ]


def test_signed_in_again_with_chats_only_shows_the_chats_row(client, new_home):
    _chat(_signed_in_again(client))

    assert _rows(_card(_home(client))) == [("frame-left", CHATS_ROW)]


def test_signed_in_again_with_answers_only_shows_the_answers_row(
    client, new_home
):
    _answer(_signed_in_again(client))

    assert _rows(_card(_home(client))) == [("frame-right", ANSWERS_ROW)]


def test_signed_in_again_with_nothing_saved_shows_no_card(client, new_home):
    _signed_in_again(client)

    content = _home(client)

    assert _card(content) is None
    assert _message(content) is None


def test_anonymous_visitor_with_chats_sees_no_card(client, new_home):
    _chat(_guest(client))

    content = _home(client)

    assert "Name change" in content
    assert _card(content) is None


def test_first_sign_in_with_chats_shows_the_message_not_the_card(
    client, new_home
):
    _signup(client)
    user = get_user_model().objects.get(email=EMAIL)
    _chat(user_identity_ensure(user=user))

    content = _home(client)

    assert _message(content) is not None
    assert _card(content) is None


def test_card_title_is_an_h2_before_the_page_heading(client, new_home):
    _chat(_signed_in_again(client))

    content = _home(client)

    card = _card(content)
    assert re.search(rf"<h2\b[^>]*>\s*{PICK_UP}\s*</h2>", card)
    main = re.search(r"<main\b.*?</main>", content, re.S).group()
    assert main.index(card) < main.index("<h1")


def test_home_marks_the_card_to_hide_where_the_regions_are_open(
    client, new_home
):
    _chat(_signed_in_again(client))

    content = _home(client)

    assert re.search(
        r'<div class="site-frame-shortcut[^"]*">\s*<section\b[^>]*pick-up-card',
        content,
    )


def test_old_home_shows_no_card(client, settings):
    settings.DEPLOYMENT_ENV = "prod"
    _chat(_signed_in_again(client))

    assert _card(_home(client)) is None


def test_style_guide_shows_the_card_with_both_rows(client, new_home):
    content = client.get(reverse("pages:style_guide")).content.decode()

    card = _card(content)
    assert _rows(card) == [
        ("frame-left", CHATS_ROW),
        ("frame-right", ANSWERS_ROW),
    ]
    assert 'class="site-frame-shortcut' not in content
