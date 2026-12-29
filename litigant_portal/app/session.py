import time
from collections.abc import Callable
from functools import wraps
from typing import Any, Concatenate

from allauth.account import app_settings as allauth_settings
from django.conf import settings
from django.utils.crypto import salted_hmac

from litigant_portal.app.selectors.user import user_terms_version_find
from litigant_portal.app.services.user import user_terms_accept
from litigant_portal.app.terms import TERMS_VERSION

# The anonymous session's key. Written by AnonymousSessionKeyMiddleware
# while the visitor is anonymous, read by the answers page after login
# and popped there once a choice is made.
ANONYMOUS_SESSION_KEY = "_anonymous_session_key"

# When the anonymous visitor last made a request, in whole seconds since
# the epoch. Written and checked by AnonymousSessionTimeoutMiddleware.
LAST_ACTIVITY_KEY = "_last_activity"

# Set by the account adapter on an account's first sign-in to the new
# home page, popped by that page.
FIRST_SIGN_IN_KEY = "_first_sign_in"

# Where allauth keeps a half-done sign-in (the two-factor code, the
# confirm email) and the reset or invite key.
ACCOUNT_STEP_KEYS = ("account_login", "_password_reset_key")

# The Terms of Use version an anonymous visitor agreed to on the
# "Before you start" step.
TERMS_AGREED_KEY = "_terms_agreed"

# When they agreed, in whole seconds since the epoch.
TERMS_AGREED_AT_KEY = "_terms_agreed_at"


def anonymous_session_timeout() -> int:
    """Seconds an anonymous session may sit idle. 0 means no limit."""
    return settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS


def anonymous_session_timeout_minutes() -> int:
    """The same limit in whole minutes, rounded down."""
    return anonymous_session_timeout() // 60


def session_timeout(session) -> int:
    """The limit for this session: allauth's own limit for a sign-in while
    an account step is half done, when that is longer."""
    timeout = anonymous_session_timeout()
    if timeout and any(key in session for key in ACCOUNT_STEP_KEYS):
        return max(timeout, allauth_settings.LOGIN_TIMEOUT)
    return timeout


def session_is_expired(session, now: int) -> bool:
    last = session.get(LAST_ACTIVITY_KEY)
    timeout = session_timeout(session)
    return bool(timeout and last is not None and now - last > timeout)


def session_touch(request, now: int) -> None:
    """Move the last activity time forward, for an anonymous visitor who
    has a session."""
    if not request.user.is_authenticated and not request.session.is_empty():
        request.session[LAST_ACTIVITY_KEY] = now


def session_seconds_left(request, now: int) -> int | None:
    """Seconds before the session ends: 0 when it ended on this request,
    None when there is nothing to time out."""
    timeout = anonymous_session_timeout()
    if not timeout or request.user.is_authenticated:
        return None
    if getattr(request, "session_ended", False):
        return 0
    last = request.session.get(LAST_ACTIVITY_KEY)
    if last is None:
        return None
    return max(0, session_timeout(request.session) - (now - last))


def session_marker(request) -> str | None:
    """A value that changes when the session is replaced by another, and
    does not give the session key away. None without a session."""
    key = request.session.session_key
    if not key:
        return None
    digest = salted_hmac("session-marker", key, algorithm="sha256")
    return digest.hexdigest()[:16]


def terms_version_agreed(request) -> str | None:
    """The Terms of Use version this visitor agreed to, None if never: on
    the account for a signed-in user, read once per request, else in the
    session."""
    if not request.user.is_authenticated:
        return request.session.get(TERMS_AGREED_KEY)
    if not hasattr(request, "_terms_version_cache"):
        request._terms_version_cache = user_terms_version_find(
            user=request.user
        )
    return request._terms_version_cache


def terms_agreed(request) -> bool:
    """Whether this visitor agreed to the current Terms of Use."""
    return terms_version_agreed(request) == TERMS_VERSION


def terms_agree(request) -> None:
    """Store an agreement to the current Terms of Use: on the account for
    a signed-in user, else in the session."""
    if request.user.is_authenticated:
        user_terms_accept(user=request.user, version=TERMS_VERSION)
        vars(request).pop("_terms_version_cache", None)
    else:
        request.session[TERMS_AGREED_KEY] = TERMS_VERSION
        request.session[TERMS_AGREED_AT_KEY] = int(time.time())


def session_first_sign_in_pop(session) -> bool:
    """Whether this is the first page after the account's first sign-in.
    True only once."""
    return bool(session.pop(FIRST_SIGN_IN_KEY, False))


def not_activity[**P, R](
    view: Callable[Concatenate[Any, P], R],
) -> Callable[Concatenate[Any, P], R]:
    """Keep requests to this view from moving the last activity time.
    For background requests the visitor did not make."""

    @wraps(view)
    def wrapped(request: Any, /, *args: P.args, **kwargs: P.kwargs) -> R:
        request.not_activity = True
        return view(request, *args, **kwargs)

    return wrapped
