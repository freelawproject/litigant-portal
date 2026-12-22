import time
from io import BytesIO

from asgiref.typing import WebSocketScope
from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.auth.models import User
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.handlers.asgi import ASGIRequest
from django.http import HttpResponse

from litigant_portal.app.features import features
from litigant_portal.app.middleware import (
    SitePasswordMiddleware,
    StaffTwoFactorMiddleware,
)
from litigant_portal.app.models import UserIdentity
from litigant_portal.app.selectors.user import (
    user_identity_anonymous_find,
    user_identity_find,
)
from litigant_portal.app.session import session_is_expired, terms_agreed


def socket_identity(scope: WebSocketScope) -> UserIdentity | None:
    """
    Authenticate an upgrade without minting an identity or refreshing the
    anonymous session. Django's HTTP middleware doesn't run for WebSockets.
    """
    scheme = "https" if scope["scheme"] == "wss" else "http"
    request = ASGIRequest(
        {**scope, "method": "GET", "scheme": scheme}, BytesIO()
    )
    origin = f"{request.scheme}://{request.get_host()}"
    if request.headers.get("Origin") != origin:
        return None
    if settings.SESSION_COOKIE_SECURE and not request.is_secure():
        return None
    if settings.SITE_PASSWORD and not request.get_signed_cookie(
        SitePasswordMiddleware.COOKIE, default=None
    ):
        return None

    SessionMiddleware(lambda _: HttpResponse()).process_request(request)
    request.user = get_user(request)
    if request.user.is_authenticated:
        if not isinstance(request.user, User):
            return None
        if StaffTwoFactorMiddleware.challenge(request) is not None:
            return None
        return user_identity_find(user=request.user)
    if session_is_expired(request.session, int(time.time())):
        return None
    if features().new_home_and_terms and not terms_agreed(request):
        return None
    key = request.session.session_key
    return user_identity_anonymous_find(session_key=key) if key else None
