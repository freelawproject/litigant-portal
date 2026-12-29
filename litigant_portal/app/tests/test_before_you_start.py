"""Tests for the "Before you start" step behind
``features.new_home_and_terms``.

The switch is on in dev and qa, so a test turns it on with
``DEPLOYMENT_ENV="dev"``. All tests render the page and need postgres.
"""

import html
import re
import time
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from litigant_portal.app.models import (
    TopicFlow,
    UserIdentity,
    UserProfile,
    VariableAnswer,
)
from litigant_portal.app.permissions import COURT_ADMINS_GROUP, FLP_STAFF_GROUP
from litigant_portal.app.services.user import user_terms_accept
from litigant_portal.app.session import (
    LAST_ACTIVITY_KEY,
    TERMS_AGREED_AT_KEY,
    TERMS_AGREED_KEY,
    terms_agree,
    terms_agreed,
)
from litigant_portal.app.terms import TERMS_VERSION
from litigant_portal.app.urls import assistant_patterns
from litigant_portal.app.views import topic_flow as topic_flow_views
from litigant_portal.state.services import topic_create

pytestmark = [pytest.mark.postgres, pytest.mark.django_db]

STEP = "/before-you-start/"
GUIDE = "/t/alpha/pets/standard/"
# The chat endpoints, and the two answer endpoints that live with the pages.
ASSISTANT_URLS = [
    reverse(
        f"assistant:{route.name}",
        kwargs=dict.fromkeys(route.pattern.converters, uuid.uuid4()),
    )
    for route in assistant_patterns
]
ANSWER_URLS = ["/chat/briefcase/", "/facts/confirm/"]
PLAIN_INTERVIEW = "https://da.example.gov/interview?i=petition"
FLOATING_NOTICE = "Your session ended because this page was not used"
COOKIES_BLOCKED = (
    "Your browser is blocking cookies. Allow cookies for this site to "
    "continue."
)
OPEN_PAGES = ["home", "terms", "privacy", "help", "about", "accessibility"]
MINUTES_SENTENCE = (
    r"After (\d+) (minutes?) without activity, your answers and chat are "
    r"no longer shown here\."
)


@pytest.fixture
def step_on(settings):
    settings.DEPLOYMENT_ENV = "dev"


@pytest.fixture
def guide(db):
    topic = topic_create(title="Pets", court="alpha")
    TopicFlow.objects.create(
        topic=topic, slug="standard", name="Standard", enabled=True
    )


def _asked(response):
    """The ``next`` of a redirect to the step, None for anything else."""
    if response.status_code != 302:
        return None
    location = urlsplit(response["Location"])
    if location.path != STEP:
        return None
    return parse_qs(location.query)["next"][0]


def _refusals(client, url):
    """How GET and POST of ``url`` answer: "refused" for the terms 403,
    else the status code."""
    answers = []
    for method in (client.get, client.post):
        response = method(url)
        refused = (
            response.status_code == 403
            and response.headers["Content-Type"] == "application/json"
            and response.json().get("code") == "terms_required"
        )
        answers.append("refused" if refused else response.status_code)
    return answers


def _step(client, query=""):
    return client.get(STEP + query).content.decode()


def _text(fragment):
    text = re.sub(r"<svg.*?</svg>|<[^>]+>", " ", fragment, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _main(content):
    return re.search(r"<main\b.*?</main>", content, re.S).group()


def _links(content):
    return {
        _text(inner): html.unescape(href)
        for href, inner in re.findall(
            r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', content, re.S
        )
    }


def _time_out(client, settings, seconds=300):
    """Agree, then leave the session idle past the limit."""
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = seconds
    session = client.session
    session[TERMS_AGREED_KEY] = TERMS_VERSION
    session[LAST_ACTIVITY_KEY] = int(time.time()) - seconds - 1
    session.save()


def _ended_box(content):
    match = re.search(
        r'<div role="status"[^>]*>(?:(?!</div>).)*Your session ended.*?</div>',
        _main(content),
        re.S,
    )
    return match and match.group()


def _agree(client):
    session = client.session
    session[TERMS_AGREED_KEY] = TERMS_VERSION
    session.save()


def _user(version=None, group=None):
    user = get_user_model().objects.create_user(
        username="pat", email="pat@example.com", password="pw"
    )
    if version:
        user_terms_accept(user=user, version=version)
    if group:
        user.groups.add(Group.objects.get(name=group))
    return user


def test_step_is_routed_at_before_you_start():
    assert reverse("pages:before_you_start") == STEP


def test_step_shows_the_heading_the_links_and_both_buttons(client, step_on):
    main = _main(_step(client))

    assert _text(re.search(r"<h1\b.*?</h1>", main, re.S).group()) == (
        "Before you start"
    )
    links = _links(main)
    assert links["Terms of Use"] == reverse("pages:terms")
    assert links["Privacy Policy"] == reverse("pages:privacy")
    assert links["Go back"] == reverse("pages:home")
    assert "By continuing, you agree to our Terms of Use and Privacy" in (
        _text(main)
    )
    form = re.search(
        rf'<form\b[^>]*method="post"[^>]*action="{STEP}"[^>]*>.*?</form>',
        main,
        re.S,
    ).group()
    assert _text(re.search(r"<button\b.*?</button>", form, re.S).group()) == (
        "Agree and continue"
    )


def test_step_says_forms_are_filled_in_with_an_account(client, step_on):
    text = _text(_main(_step(client)))

    assert "You are not signed in." in text
    assert (
        "With a free account, your answers are kept, and they can fill in "
        "your court forms for you." in text
    )


@pytest.mark.parametrize(
    ("seconds", "shown"),
    [
        (300, ("5", "minutes")),
        (150, ("2", "minutes")),
        (120, ("2", "minutes")),
        (60, ("1", "minute")),
    ],
    ids=["five", "rounds-down", "two", "one-is-singular"],
)
def test_step_gives_the_timeout_in_whole_minutes(
    client, step_on, settings, seconds, shown
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = seconds

    text = _text(_main(_step(client)))

    assert re.search(MINUTES_SENTENCE, text).groups() == shown


@pytest.mark.parametrize("seconds", [0, 40], ids=["off", "under-a-minute"])
def test_step_leaves_out_the_timeout_when_off_or_under_a_minute(
    client, step_on, settings, seconds
):
    settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS = seconds

    text = _text(_main(_step(client)))

    assert "without activity" not in text
    assert "With a free account, your answers are kept" in text


def test_step_keeps_next_in_the_form_and_the_sign_up_link(client, step_on):
    main = _main(_step(client, "?next=/chat/%3Fq%3Dhello"))

    assert re.search(
        r'<input\b[^>]*type="hidden"[^>]*name="next"[^>]*'
        r'value="/chat/\?q=hello"',
        main,
    )
    signup = urlsplit(_links(main)["Create a free account"])
    assert signup.path == reverse("account_signup")
    assert parse_qs(signup.query) == {"next": ["/chat/?q=hello"]}


def test_agreeing_stores_the_version_and_goes_to_next(client, step_on):
    response = client.post(STEP, {"next": "/chat/?q=hello"})

    assert response.status_code == 302
    assert response["Location"] == "/chat/?q=hello"
    assert client.session[TERMS_AGREED_KEY] == TERMS_VERSION


@pytest.mark.parametrize(
    "next_url",
    ["https://evil.example/chat/", "//evil.example/chat/", ""],
    ids=["other-site", "two-slashes", "none"],
)
def test_agreeing_goes_home_when_next_is_not_on_this_site(
    client, step_on, next_url
):
    response = client.post(STEP, {"next": next_url})

    assert response.status_code == 302
    assert response["Location"] == reverse("pages:home")
    assert client.session[TERMS_AGREED_KEY] == TERMS_VERSION


def test_visitor_who_agreed_goes_straight_to_next(client, step_on):
    _agree(client)

    response = client.get(STEP + "?next=/chat/")

    assert response.status_code == 302
    assert response["Location"] == "/chat/"


def test_visitor_who_agreed_to_an_older_version_sees_the_step(client, step_on):
    session = client.session
    session[TERMS_AGREED_KEY] = "2020-01-01"
    session.save()

    response = client.get(STEP + "?next=/chat/")

    assert response.status_code == 200


def test_signed_in_user_who_agreed_goes_straight_to_next(client, step_on):
    client.force_login(_user(TERMS_VERSION))

    response = client.get(STEP + "?next=/chat/")

    assert response.status_code == 302
    assert response["Location"] == "/chat/"
    assert TERMS_AGREED_KEY not in client.session


def test_step_for_a_signed_in_user_has_no_signed_out_text(client, step_on):
    client.force_login(_user())

    main = _main(_step(client, "?next=/chat/"))

    assert _text(re.search(r"<h1\b.*?</h1>", main, re.S).group()) == (
        "Before you start"
    )
    text = _text(main)
    assert "By continuing, you agree to our Terms of Use and Privacy" in text
    assert "Agree and continue" in text
    assert "Go back" in text
    assert "not signed in" not in text
    assert "without activity" not in text
    assert "Create a free account" not in text
    assert reverse("account_signup") not in main


def _title(content):
    return _text(re.search(r"<title>(.*?)</title>", content, re.S).group(1))


def test_step_says_the_terms_changed_to_a_user_who_agreed_before(
    client, step_on
):
    client.force_login(_user("2020-01-01"))

    content = _step(client, "?next=/chat/")
    main = _main(content)

    assert _text(re.search(r"<h1\b.*?</h1>", main, re.S).group()) == (
        "We updated our terms"
    )
    assert _title(content).startswith("We updated our terms")
    text = _text(main)
    assert "To continue, agree to our new Terms of Use and our Privacy" in text
    assert "Before you start" not in content
    assert "By continuing" not in text
    links = _links(main)
    assert links["Terms of Use"] == reverse("pages:terms")
    assert links["Privacy Policy"] == reverse("pages:privacy")
    assert "Agree and continue" in text


@pytest.mark.parametrize(
    "profile", [False, True], ids=["no-profile", "blank-version"]
)
def test_step_says_before_you_start_to_a_user_who_never_agreed(
    client, step_on, profile
):
    user = _user()
    if profile:
        UserProfile.objects.create(user=user)
    client.force_login(user)

    content = _step(client)

    assert _title(content).startswith("Before you start")
    assert "We updated our terms" not in content
    assert "By continuing, you agree to our Terms of Use" in _text(
        _main(content)
    )


def test_step_says_before_you_start_to_a_visitor_with_an_older_version(
    client, step_on
):
    session = client.session
    session[TERMS_AGREED_KEY] = "2020-01-01"
    session.save()

    content = _step(client)

    assert _title(content).startswith("Before you start")
    assert "We updated our terms" not in content


def test_step_reads_the_profile_once(client, step_on):
    client.force_login(_user("2020-01-01"))

    with CaptureQueriesContext(connection) as queries:
        client.get(STEP)

    reads = [q for q in queries if "app_userprofile" in q["sql"]]
    assert len(reads) == 1


def test_agreeing_to_changed_terms_stores_the_current_version(client, step_on):
    user = _user("2020-01-01")
    client.force_login(user)

    client.post(STEP, {"next": "/chat/"})
    response = client.get(STEP + "?next=/chat/")

    assert UserProfile.objects.get(user=user).terms_version == TERMS_VERSION
    assert response.status_code == 302
    assert response["Location"] == "/chat/"


def test_signed_in_user_agreeing_stores_it_on_the_account(client, step_on):
    user = _user()
    client.force_login(user)
    before = timezone.now()

    response = client.post(STEP, {"next": "/chat/?q=hello"})

    assert response.status_code == 302
    assert response["Location"] == "/chat/?q=hello"
    profile = UserProfile.objects.get(user=user)
    assert profile.terms_version == TERMS_VERSION
    assert profile.terms_accepted_at >= before
    assert TERMS_AGREED_KEY not in client.session


def test_signed_in_user_who_agreed_is_not_asked_in_a_new_session(
    step_on, guide
):
    user = _user()
    first = Client()
    first.force_login(user)
    first.post(STEP, {"next": GUIDE})
    second = Client()
    second.force_login(user)

    assert second.get(GUIDE).status_code == 200
    assert second.get("/chat/").status_code == 200
    assert "refused" not in _refusals(second, "/chat/briefcase/")


def test_step_does_not_give_a_reader_a_session(client, step_on, settings):
    client.get(STEP)

    assert settings.SESSION_COOKIE_NAME not in client.cookies


@pytest.mark.parametrize("method", ["get", "post", "put"])
def test_step_is_not_found_with_the_switch_off(client, method):
    response = getattr(client, method)(STEP, {"next": "/chat/"})

    assert response.status_code == 404
    assert TERMS_AGREED_KEY not in client.session


def test_step_refuses_other_methods(client, step_on):
    assert client.put(STEP).status_code == 405


@pytest.mark.parametrize(
    "url",
    [GUIDE, GUIDE + "?component=fees", "/chat/", "/chat/?q=hello+there"],
    ids=["guide", "guide-section", "chat", "chat-question"],
)
def test_guide_and_chat_ask_an_anonymous_visitor_first(
    client, step_on, guide, url
):
    assert _asked(client.get(url)) == url


def test_guide_download_asks_first_and_returns_to_the_file(
    client, step_on, guide
):
    url = GUIDE + "download/calendar/"

    assert _asked(client.get(url)) == url


def test_interview_handoff_asks_first_and_returns_to_the_guide(
    client, step_on, guide
):
    assert _asked(client.post(GUIDE + "interview/")) == GUIDE


def test_guide_post_before_agreeing_saves_nothing(client, step_on, guide):
    response = client.post(GUIDE, {"action": "save", "full_name": "Pat"})

    assert _asked(response) == GUIDE
    assert not UserIdentity.objects.exists()
    assert not VariableAnswer.objects.exists()


@pytest.mark.parametrize(
    "url", [GUIDE, "/chat/?q=hello+there"], ids=["guide", "chat-question"]
)
def test_agreeing_on_the_step_lands_on_the_page_asked_for(
    client, step_on, guide, url
):
    step = client.get(url, follow=True)
    hidden = re.search(
        r'<input\b[^>]*name="next"[^>]*value="([^"]*)"',
        _main(step.content.decode()),
    ).group(1)

    landed = client.post(STEP, {"next": html.unescape(hidden)}, follow=True)

    assert landed.redirect_chain == [(url, 302)]
    assert landed.status_code == 200


def test_visitor_who_agreed_is_not_asked_again(client, step_on, guide):
    _agree(client)

    assert client.get(GUIDE).status_code == 200
    assert client.get("/chat/").status_code == 200


def test_older_terms_version_is_asked_again(client, step_on, guide):
    session = client.session
    session[TERMS_AGREED_KEY] = "2020-01-01"
    session.save()

    assert _asked(client.get(GUIDE)) == GUIDE


def test_signed_in_user_who_agreed_is_not_asked(client, step_on, guide):
    client.force_login(_user(TERMS_VERSION))

    assert client.get(GUIDE).status_code == 200
    assert client.get("/chat/").status_code == 200


@pytest.mark.parametrize(
    "version", [None, "2020-01-01"], ids=["never-agreed", "older-version"]
)
@pytest.mark.parametrize("url", [GUIDE, "/chat/"], ids=["guide", "chat"])
def test_signed_in_user_who_has_not_agreed_is_asked(
    client, step_on, guide, version, url
):
    client.force_login(_user(version))

    assert _asked(client.get(url)) == url


@pytest.mark.parametrize(
    "group",
    [FLP_STAFF_GROUP, COURT_ADMINS_GROUP],
    ids=["staff", "court-admin"],
)
def test_staff_and_court_admins_are_asked_but_admin_opens(
    client, step_on, guide, group
):
    client.force_login(_user(group=group))

    assert _asked(client.get("/chat/")) == "/chat/"
    assert client.get(reverse("pages:admin_dashboard")).status_code == 200


def test_signed_in_user_is_not_asked_with_the_switch_off(client, guide):
    client.force_login(_user())

    assert client.get(GUIDE).status_code == 200
    assert client.get("/chat/").status_code == 200
    assert "refused" not in _refusals(client, "/chat/briefcase/")


def test_terms_agreed_reads_the_profile_once_per_request(
    django_assert_num_queries,
):
    request = RequestFactory().get("/chat/")
    request.user = _user(TERMS_VERSION)

    with django_assert_num_queries(1):
        assert terms_agreed(request)
        assert terms_agreed(request)


def test_terms_agreed_is_true_after_agreeing_in_the_same_request():
    request = RequestFactory().get("/chat/")
    request.user = _user()
    assert not terms_agreed(request)

    terms_agree(request)

    assert terms_agreed(request)


def test_nobody_is_asked_with_the_switch_off(client, guide):
    assert client.get(GUIDE).status_code == 200
    assert client.get("/chat/").status_code == 200


def _sign_in(client):
    response = client.post(
        reverse("account_login"),
        {"login": "pat@example.com", "password": "pw"},
    )
    assert "_auth_user_id" in client.session
    return response


@pytest.mark.parametrize(
    "version", [None, "2020-01-01"], ids=["never-agreed", "older-version"]
)
def test_agreement_on_the_step_is_kept_at_sign_in(
    client, step_on, guide, version
):
    user = _user(version)
    client.post(STEP, {"next": GUIDE})

    _sign_in(client)

    assert UserProfile.objects.get(user=user).terms_version == TERMS_VERSION
    assert client.get(GUIDE).status_code == 200


def test_kept_agreement_records_when_the_visitor_agreed(client, step_on):
    user = _user()
    before = int(time.time())
    client.post(STEP, {"next": "/chat/"})
    session = client.session
    assert before <= session[TERMS_AGREED_AT_KEY] <= int(time.time())
    session[TERMS_AGREED_AT_KEY] = before - 600
    session.save()

    _sign_in(client)

    profile = UserProfile.objects.get(user=user)
    assert profile.terms_accepted_at == datetime.fromtimestamp(
        before - 600, tz=UTC
    )


def test_sign_in_without_agreeing_stores_nothing(client, step_on, guide):
    user = _user()

    _sign_in(client)

    assert not UserProfile.objects.filter(user=user).exists()
    assert _asked(client.get(GUIDE)) == GUIDE


def test_sign_in_with_an_older_session_agreement_stores_nothing(
    client, step_on, guide
):
    user = _user()
    session = client.session
    session[TERMS_AGREED_KEY] = "2020-01-01"
    session.save()

    _sign_in(client)

    assert not UserProfile.objects.filter(user=user).exists()
    assert _asked(client.get(GUIDE)) == GUIDE


def test_sign_in_stores_nothing_with_the_switch_off(client):
    user = _user()
    _agree(client)

    _sign_in(client)

    assert not UserProfile.objects.filter(user=user).exists()


@pytest.mark.parametrize("name", OPEN_PAGES)
def test_open_pages_never_ask(client, step_on, name):
    assert client.get(reverse(f"pages:{name}")).status_code == 200


@pytest.mark.parametrize("name", OPEN_PAGES)
def test_open_pages_never_ask_a_signed_in_user(client, step_on, name):
    client.force_login(_user())

    assert client.get(reverse(f"pages:{name}")).status_code == 200


@pytest.mark.parametrize("url", ASSISTANT_URLS + ANSWER_URLS)
def test_endpoint_refuses_a_visitor_who_has_not_agreed(client, step_on, url):
    answers = _refusals(client, url)

    # The other method is not allowed on the route.
    assert sorted(answers, key=str) == [405, "refused"]
    assert not UserIdentity.objects.exists()


def test_every_chat_route_is_in_the_refusal_test():
    assert len(ASSISTANT_URLS) == len(assistant_patterns) >= 8


def test_refusal_says_why(client, step_on):
    response = client.get(reverse("assistant:thread_list"))

    assert response.json() == {
        "error": "Agree to the Terms of Use to continue.",
        "code": "terms_required",
    }


@pytest.mark.parametrize("url", ASSISTANT_URLS + ANSWER_URLS)
def test_endpoint_does_not_refuse_a_visitor_who_agreed(client, step_on, url):
    _agree(client)

    assert "refused" not in _refusals(client, url)


def test_chat_list_works_after_agreeing(client, step_on):
    _agree(client)

    assert client.get(reverse("assistant:thread_list")).status_code == 200


def test_endpoints_do_not_refuse_a_signed_in_user_who_agreed(client, step_on):
    client.force_login(_user(TERMS_VERSION))

    assert client.get(reverse("assistant:thread_list")).status_code == 200
    assert client.get("/chat/briefcase/").status_code == 200


@pytest.mark.parametrize("url", [ASSISTANT_URLS[0], "/chat/briefcase/"])
def test_endpoint_refuses_a_signed_in_user_who_has_not_agreed(
    client, step_on, url
):
    client.force_login(_user())

    assert "refused" in _refusals(client, url)


@pytest.mark.parametrize("url", ASSISTANT_URLS + ANSWER_URLS)
def test_endpoint_does_not_refuse_with_the_switch_off(client, url):
    assert "refused" not in _refusals(client, url)


def test_step_after_a_timeout_explains_it_above_the_card(
    client, step_on, guide, settings
):
    _time_out(client, settings)

    content = client.get(GUIDE, follow=True).content.decode()

    box = _ended_box(content)
    assert _text(box).startswith(
        "Your session ended To protect your privacy, your answers and chat "
        "are no longer shown here after 5 minutes without activity."
    )
    signup = urlsplit(
        _links(box)["Create a free account to keep your answers"]
    )
    assert signup.path == reverse("account_signup")
    assert parse_qs(signup.query) == {"next": [GUIDE]}
    main = _main(content)
    assert main.index(box) < main.index("<h1")
    assert "erased" not in content


def test_step_after_a_timeout_has_no_floating_copy_or_first_paragraph(
    client, step_on, guide, settings
):
    _time_out(client, settings)

    content = client.get(GUIDE, follow=True).content.decode()

    assert FLOATING_NOTICE not in content
    assert "You are not signed in." not in content
    assert content.count("Your session ended") == 1


@pytest.mark.parametrize(
    ("seconds", "reason"),
    [
        (120, "are no longer shown here after 2 minutes without activity."),
        (60, "are no longer shown here after 1 minute without activity."),
        (40, "your answers and chat are no longer shown here. Create"),
    ],
    ids=["two", "one-is-singular", "under-a-minute-has-no-number"],
)
def test_timeout_box_gives_the_minutes_from_the_setting(
    client, step_on, guide, settings, seconds, reason
):
    _time_out(client, settings, seconds)

    box = _ended_box(client.get(GUIDE, follow=True).content.decode())

    assert reason in _text(box)


def test_timeout_box_shows_once(client, step_on, guide, settings):
    _time_out(client, settings)
    client.get(GUIDE, follow=True)

    content = _step(client)

    assert _ended_box(content) is None
    assert "You are not signed in." in content


def test_step_without_a_timeout_has_no_box(client, step_on):
    assert "Your session ended" not in _step(client)


def test_timeout_on_another_page_still_shows_the_floating_message(
    client, step_on, settings
):
    _time_out(client, settings)

    content = client.get(reverse("pages:home")).content.decode()

    assert FLOATING_NOTICE in content
    assert _ended_box(content) is None


@pytest.fixture
def plain_interview(monkeypatch):
    """The guide has an interview, at ``PLAIN_INTERVIEW``."""
    monkeypatch.setattr(
        topic_flow_views, "_interview_target", lambda **kwargs: ("target",)
    )
    monkeypatch.setattr(
        topic_flow_views,
        "interview_launch_url",
        lambda target: PLAIN_INTERVIEW,
    )


def test_interview_without_a_csrf_token_asks_first(
    step_on, guide, plain_interview
):
    client = Client(enforce_csrf_checks=True)

    assert _asked(client.post(GUIDE + "interview/")) == GUIDE


def test_interview_without_a_csrf_token_opens_after_agreeing(
    step_on, guide, plain_interview
):
    client = Client(enforce_csrf_checks=True)
    _agree(client)

    response = client.post(GUIDE + "interview/")

    assert response["Location"] == PLAIN_INTERVIEW


def test_interview_without_a_csrf_token_opens_with_the_switch_off(
    guide, plain_interview
):
    client = Client(enforce_csrf_checks=True)

    response = client.post(GUIDE + "interview/")

    assert response["Location"] == PLAIN_INTERVIEW


def _blocked_box(content):
    match = re.search(
        r'<div role="alert"[^>]*>(?:(?!</div>).)*</div>',
        _main(content),
        re.S,
    )
    return match and _text(match.group())


def test_agreeing_without_a_csrf_cookie_shows_the_step_and_says_why(step_on):
    client = Client(enforce_csrf_checks=True)

    response = client.post(STEP, {"next": "/chat/?q=hello"})

    assert response.status_code == 403
    main = _main(response.content.decode())
    assert _text(re.search(r"<h1\b.*?</h1>", main, re.S).group()) == (
        "Before you start"
    )
    assert "Agree and continue" in _text(main)
    assert _blocked_box(response.content.decode()) == COOKIES_BLOCKED
    assert re.search(
        r'<input\b[^>]*type="hidden"[^>]*name="next"[^>]*'
        r'value="/chat/\?q=hello"',
        main,
    )
    assert TERMS_AGREED_KEY not in client.session


def test_agreeing_again_from_that_page_with_cookies_goes_to_next(step_on):
    client = Client(enforce_csrf_checks=True)
    content = client.post(STEP, {"next": "/chat/"}).content.decode()
    token = re.search(
        r'name="csrfmiddlewaretoken" value="([^"]+)"', content
    ).group(1)

    response = client.post(
        STEP, {"next": "/chat/", "csrfmiddlewaretoken": token}
    )

    assert response.status_code == 302
    assert response["Location"] == "/chat/"
    assert client.session[TERMS_AGREED_KEY] == TERMS_VERSION


def test_agreeing_without_a_csrf_token_keeps_the_default_page(step_on):
    client = Client(enforce_csrf_checks=True)
    client.get(STEP)

    response = client.post(STEP, {"next": "/chat/"})

    assert response.status_code == 403
    assert COOKIES_BLOCKED not in response.content.decode()
    assert "Agree and continue" not in response.content.decode()


def test_no_csrf_cookie_with_the_switch_off_keeps_the_default_page():
    response = Client(enforce_csrf_checks=True).post(STEP)

    assert response.status_code == 403
    assert COOKIES_BLOCKED not in response.content.decode()
    assert "Agree and continue" not in response.content.decode()


def test_step_does_not_say_cookies_are_blocked_on_a_get(client, step_on):
    assert COOKIES_BLOCKED not in _step(client)


def _refused(response):
    return (
        response.status_code == 403
        and response.headers["Content-Type"] == "application/json"
        and response.json()["code"] == "terms_required"
    )


def test_guide_save_by_script_is_refused_and_not_redirected(
    client, step_on, guide
):
    response = client.post(GUIDE, {"action": "save", "_via_fetch": "1"})

    assert _refused(response)
    assert not UserIdentity.objects.exists()
    assert not VariableAnswer.objects.exists()


def test_guide_save_by_script_is_not_refused_after_agreeing(
    client, step_on, guide
):
    _agree(client)

    response = client.post(GUIDE, {"action": "save", "_via_fetch": "1"})

    assert response.status_code != 403


def test_guide_save_by_script_is_not_refused_with_the_switch_off(
    client, guide
):
    response = client.post(GUIDE, {"action": "save", "_via_fetch": "1"})

    assert response.status_code != 403


def test_guide_page_marked_as_script_still_redirects(client, step_on, guide):
    assert _asked(client.get(GUIDE + "?_via_fetch=1")) == GUIDE + (
        "?_via_fetch=1"
    )


def test_timeout_box_survives_a_guide_save_by_script(
    client, step_on, guide, settings
):
    _time_out(client, settings)

    saved = client.post(GUIDE, {"action": "save", "_via_fetch": "1"})
    content = client.get(GUIDE, follow=True).content.decode()

    assert _refused(saved)
    assert "Your session ended" in _text(_ended_box(content))
    assert FLOATING_NOTICE not in content
    assert not UserIdentity.objects.exists()
    assert not VariableAnswer.objects.exists()
