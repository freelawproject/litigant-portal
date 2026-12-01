from allauth.account import app_settings as allauth_settings
from django.conf import settings

# The anonymous session's key. Written by AnonymousSessionKeyMiddleware
# while the visitor is anonymous, read by the answers page after login
# and popped there once a choice is made.
ANONYMOUS_SESSION_KEY = "_anonymous_session_key"

# When the anonymous visitor last made a request, in whole seconds since
# the epoch. Written and checked by AnonymousSessionTimeoutMiddleware.
LAST_ACTIVITY_KEY = "_last_activity"

# Where allauth keeps a half-done sign-in (the two-factor code, the
# confirm email) and the reset or invite key.
ACCOUNT_STEP_KEYS = ("account_login", "_password_reset_key")


def anonymous_session_timeout() -> int:
    """Seconds an anonymous session may sit idle. 0 means no limit."""
    return settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS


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
