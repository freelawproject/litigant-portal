"""Tests for what reaches Sentry: a real SDK client with the portal's
options and an in-memory transport, then asserts on the captured event.
Also covers the staff-only test error at /api/sentry-fail/.

The request and test-error tests run the whole middleware stack and are
postgres-marked; the logging and settings tests are DB-free.
"""

import json
import logging
import os
import runpy
import sys
from unittest import mock

import pytest
import sentry_sdk
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.handlers.wsgi import WSGIHandler
from django.core.signals import request_started
from django.db import close_old_connections
from django.test import RequestFactory
from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from sentry_sdk.transport import Transport

import litigant_portal.settings
from litigant_portal.app.permissions import (
    COURT_ADMINS_GROUP,
    FLP_STAFF_GROUP,
)
from litigant_portal.app.urls import urlpatterns as portal_urlpatterns
from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.sentry import sentry_options

MARKER = "litigant-marker-7f3a"
TOKEN = "k" * 32


@csrf_exempt
def _failing_view(request, item):
    answer = f"{MARKER}-local"  # noqa: F841
    raise ValueError(f"{MARKER}-message")


urlpatterns = [
    path("sentry-test/<slug:item>/", _failing_view),
    *portal_urlpatterns,
]


class MemoryTransport(Transport):
    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        for item in envelope.items:
            if item.type == "event" and item.payload.json:
                self.events.append(item.payload.json)


def _capture(action):
    transport = MemoryTransport()
    client = sentry_sdk.Client(
        **sentry_options(
            dsn="http://public@localhost/1",
            environment="qa",
            release="abc1234",
        ),
        transport=transport,
    )
    with sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        action()
    client.close()
    return transport.events


def _request(environ):
    def call():
        list(WSGIHandler()(environ, lambda *args: None))

    # As Django's test client does: closing the connection would end the
    # test's transaction.
    request_started.disconnect(close_old_connections)
    try:
        return _capture(call)
    finally:
        request_started.connect(close_old_connections)


@pytest.fixture
def portal(settings):
    settings.ROOT_URLCONF = __name__
    settings.SITE_PASSWORD = ""


def _failing_request():
    environ = (
        RequestFactory(headers={"cookie": f"note={MARKER}-cookie"})
        .post(
            f"/sentry-test/{MARKER}-path/?q={MARKER}-query",
            data={"answer": f"{MARKER}-body"},
        )
        .environ
    )
    return _request(environ)


@pytest.mark.postgres
@pytest.mark.django_db
def test_failing_request_sends_one_event_without_user_data(portal):
    events = _failing_request()

    assert len(events) == 1
    assert MARKER not in json.dumps(events[0])


@pytest.mark.postgres
@pytest.mark.django_db
def test_failing_request_event_keeps_what_finds_the_bug(portal):
    (event,) = _failing_request()

    (exception,) = event["exception"]["values"]
    assert exception["type"] == "ValueError"
    frame = exception["stacktrace"]["frames"][-1]
    assert frame["function"] == "_failing_view"
    assert frame["filename"].endswith("test_sentry.py")
    assert event["request"]["url"] == "/sentry-test/<slug:item>/"
    assert event["environment"] == "qa"
    assert event["release"] == "abc1234"


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        f"/accounts/password/reset/key/1-{TOKEN}/",
        f"/accounts/confirm-email/{TOKEN}/",
    ],
    ids=["invite-or-password-reset", "email-verification"],
)
def test_failing_token_url_keeps_the_token_out_of_the_event(portal, url):
    environ = (
        RequestFactory(headers={"referer": f"http://testserver{url}"})
        .get(url)
        .environ
    )
    with mock.patch(
        "django.middleware.common.CommonMiddleware.process_request",
        side_effect=RuntimeError("broken"),
    ):
        (event,) = _request(environ)

    assert TOKEN not in json.dumps(event)
    assert event["request"]["url"].startswith("/accounts/")


def _log_error(name):
    try:
        raise KeyError(f"{MARKER}-message")
    except KeyError:
        logging.getLogger(name).exception(
            "Attachment text extraction failed for %s",
            f"{MARKER}-arg",
            extra={"note": f"{MARKER}-extra"},
        )


def test_portal_logger_exception_sends_one_event_without_user_data():
    events = _capture(
        lambda: _log_error("litigant_portal.app.services.upload")
    )

    assert len(events) == 1
    assert MARKER not in json.dumps(events[0])
    assert events[0]["exception"]["values"][0]["type"] == "KeyError"
    assert events[0]["logentry"]["message"] == (
        "Attachment text extraction failed for %s"
    )


def test_error_from_another_package_logger_sends_nothing():
    assert _capture(lambda: _log_error("LiteLLM")) == []


def test_browser_log_record_sends_nothing():
    events = _capture(
        lambda: lp_logger(
            type=EVENTS.error, msg="window error", source="browser"
        )
    )

    assert events == []


def _report_exception():
    try:
        raise KeyError(f"{MARKER}-message")
    except KeyError as error:
        lp_logger(type=error, msg="Assistant model discovery failed")


def test_lp_logger_exception_event_keeps_the_code_locations():
    (event,) = _capture(_report_exception)

    (exception,) = event["exception"]["values"]
    assert exception["type"] == "KeyError"
    frame = exception["stacktrace"]["frames"][-1]
    assert frame["function"] == "_report_exception"
    assert frame["filename"] == "test_sentry.py"
    assert MARKER not in json.dumps(event)


def _crash():
    try:
        raise ValueError(f"{MARKER}-message")
    except ValueError:
        with mock.patch("sys.__excepthook__"):
            sys.excepthook(*sys.exc_info())


def test_crash_outside_a_request_sends_one_event_without_user_data():
    events = _capture(_crash)

    assert len(events) == 1
    assert MARKER not in json.dumps(events[0])
    assert events[0]["exception"]["values"][0]["type"] == "ValueError"


def _log_error_on_path(path, source):
    sentry_sdk.get_current_scope().set_transaction_name(path, source=source)
    logging.getLogger("litigant_portal.app").error("Request failed")


def test_unresolved_path_stays_out_of_the_event():
    (event,) = _capture(
        lambda: _log_error_on_path(f"/es/accounts/{TOKEN}/", "url")
    )

    assert TOKEN not in json.dumps(event)


def test_route_pattern_stays_as_the_event_transaction():
    (event,) = _capture(
        lambda: _log_error_on_path("/accounts/confirm-email/{key}/", "route")
    )

    assert event["transaction"] == "/accounts/confirm-email/{key}/"


def _load_settings(environ):
    base = {"SECRET_KEY": "x", "DEPLOYMENT_ENV": "qa", "GIT_SHA": "abc1234"}
    with (
        mock.patch.dict(os.environ, {**base, **environ}, clear=True),
        mock.patch("sentry_sdk.init") as init,
    ):
        runpy.run_path(litigant_portal.settings.__file__)
    return init


def test_empty_dsn_does_not_start_sentry():
    assert not _load_settings({"SENTRY_DSN": ""}).called


def test_dsn_starts_sentry_with_deployment_env_and_git_sha():
    init = _load_settings({"SENTRY_DSN": "http://public@localhost/1"})

    init.assert_called_once()
    options = init.call_args.kwargs
    assert options["dsn"] == "http://public@localhost/1"
    assert options["environment"] == "qa"
    assert options["release"] == "abc1234"


def test_sentry_environment_overrides_deployment_env():
    init = _load_settings(
        {
            "SENTRY_DSN": "http://public@localhost/1",
            "SENTRY_ENVIRONMENT": "nd-pilot",
        }
    )

    assert init.call_args.kwargs["environment"] == "nd-pilot"


SENTRY_FAIL_URL = "/api/sentry-fail/"


def _user(*groups):
    user = get_user_model().objects.create_user(
        username="tester@example.com",
        email="tester@example.com",
        password="a-long-test-passphrase",
    )
    user.groups.add(*Group.objects.filter(name__in=groups))
    return user


@pytest.mark.postgres
@pytest.mark.django_db
@pytest.mark.parametrize(
    "groups",
    [None, (), (COURT_ADMINS_GROUP,)],
    ids=["anonymous", "app-user", "court-admin"],
)
def test_sentry_fail_refuses_everyone_but_flp_staff(portal, client, groups):
    if groups is not None:
        client.force_login(_user(*groups))

    assert client.get(SENTRY_FAIL_URL).status_code == 403


@pytest.mark.postgres
@pytest.mark.django_db
def test_sentry_fail_sends_flp_staff_error_to_sentry(portal, client):
    client.force_login(_user(FLP_STAFF_GROUP))
    session = client.cookies["sessionid"].value
    environ = (
        RequestFactory(headers={"cookie": f"sessionid={session}"})
        .get(SENTRY_FAIL_URL)
        .environ
    )

    (event,) = _request(environ)

    (exception,) = event["exception"]["values"]
    assert exception["type"] == "SentryTestError"
    assert event["request"]["url"] == SENTRY_FAIL_URL
