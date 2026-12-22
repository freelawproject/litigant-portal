import logging
import time
from collections.abc import Callable, Iterator

import pytest
from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test import TransactionTestCase, override_settings
from psycopg_pool import ConnectionPool

from litigant_portal.app.cache import SITE_CACHE_KEY
from litigant_portal.app.models import Site
from litigant_portal.lp_logger import JSONFormatter


@pytest.fixture
def log_output(caplog, capfd) -> Callable[[], str]:
    """Return a reader for all log text so far, lp_logger JSON lines included.

    Under pytest the lp_logger stdout handler writes to pytest's own capture
    file, so capfd misses it; formatting caplog's records rebuilds its lines.
    """
    caplog.set_level(logging.DEBUG)
    formatter = JSONFormatter()

    def read() -> str:
        captured = capfd.readouterr()
        lines = [
            formatter.format(record)
            for record in caplog.records
            if hasattr(record, "event_type")
        ]
        return "\n".join([caplog.text, *lines, captured.out, captured.err])

    return read


@pytest.fixture
def single_connection_pool(
    transactional_db: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ConnectionPool]:
    db = connections[DEFAULT_DB_ALIAS]
    assert isinstance(db, DatabaseWrapper)
    db.close()
    monkeypatch.setitem(db.settings_dict, "CONN_HEALTH_CHECKS", True)
    monkeypatch.setitem(
        db.settings_dict["OPTIONS"],
        "pool",
        {"min_size": 1, "max_size": 1, "timeout": 0.1},
    )
    pool = db.pool
    try:
        # Give PostgreSQL time to connect before testing short checkout waits.
        pool.open(wait=True)
        yield pool
    finally:
        db.close()
        db.close_pool()


@pytest.fixture
def resolved_bedrock_model(monkeypatch):
    """
    Isolate unrelated engine tests from AWS catalog discovery.
    """
    from litigant_portal.agents.bedrock import ResolvedBedrockModel

    monkeypatch.setattr(
        "litigant_portal.app.services.chat_engine.bedrock_model_target",
        lambda *, model, **kwargs: ResolvedBedrockModel(
            model,
            "us-east-1",
            capabilities=frozenset({"text", "image", "document"}),
        ),
    )


@pytest.fixture(autouse=True, scope="session")
def fast_password_hasher():
    """Hash test passwords with MD5 instead of PBKDF2 (#1186).

    Every create_user, set_password and login attempt hashes for real,
    and the rate-limit tests make up to ten failed logins each. No test
    checks which hasher is in use. Session scope so users created in
    setUpTestData, which runs before function fixtures, get it too.
    """
    with override_settings(
        PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"]
    ):
        yield


@pytest.fixture(autouse=True)
def test_cache(settings):
    """Patch settings to isolate tests from Redis."""
    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        }
    }
    settings.RATELIMIT_ENABLE = False
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def ratelimited(settings, monkeypatch):
    """Turn the rate limits on, with a window that cannot end mid-test.

    django-ratelimit counts in fixed windows whose end is jittered per
    key, so on the real clock a counter can reset between two requests
    of the same test.
    """
    settings.RATELIMIT_ENABLE = True
    monkeypatch.setattr(
        "django_ratelimit.core._get_window", lambda value, period: 2**31
    )


@pytest.fixture
def frozen_clock(monkeypatch):
    """Stop the clock at the test's start.

    A sign-in code is good for one 30-second period only, so on the real
    clock a code can expire between the test making it and posting it.
    """
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)


@pytest.fixture
def behind_cloudfront(settings):
    settings.TRUST_CLOUDFRONT_VIEWER_ADDRESS = True


def _uses_database(request) -> bool:
    if request.node.get_closest_marker("django_db"):
        return True
    if request.cls is not None and issubclass(
        request.cls, TransactionTestCase
    ):
        return True
    return bool({"db", "transactional_db"} & set(request.fixturenames))


@pytest.fixture(autouse=True)
def blank_site_without_a_database(request, test_cache):
    """Serve a blank Site from the cache to tests with no database.

    The court_branding context processor reads the Site row on every page
    render, and a test with no database access would fail on that query.
    A blank Site is what an instance without a court looks like, so the
    header falls back to the Free Law Project logo as it always did.
    """
    if not _uses_database(request):
        cache.set(SITE_CACHE_KEY, Site())


@pytest.fixture(autouse=True)
def no_flow_rows_without_a_database(request, monkeypatch):
    """The tester menu lists the flow rows on every page render where
    tester tools are on; a test with no database access gets none."""
    if not _uses_database(request):
        monkeypatch.setattr(
            "litigant_portal.app.context_processors.topic_flow_list",
            lambda: [],
        )


@pytest.fixture(autouse=True)
def test_storage(settings):
    """Use in-memory storage for tests."""
    settings.STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
        },
        "public": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
