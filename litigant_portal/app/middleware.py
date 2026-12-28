import secrets
import time
from collections.abc import AsyncIterator, Callable, Iterator

from allauth.account.authentication import get_authentication_records
from allauth.mfa.models import Authenticator
from allauth.mfa.utils import is_mfa_enabled
from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import messages
from django.core.handlers.asgi import ASGIRequest
from django.db import OperationalError
from django.http import (
    Http404,
    HttpRequest,
    HttpResponseBase,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.deprecation import MiddlewareMixin
from django.utils.functional import SimpleLazyObject
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django_ratelimit.core import is_ratelimited

from litigant_portal.app.models import UserIdentity
from litigant_portal.app.services.user import (
    user_identity_anonymous_ensure,
    user_identity_ensure,
)
from litigant_portal.app.services.utils import is_pool_timeout
from litigant_portal.app.session import (
    ANONYMOUS_SESSION_KEY,
    anonymous_session_timeout,
    session_is_expired,
    session_touch,
)
from litigant_portal.app.views.errors import service_unavailable
from litigant_portal.app.views.utils import needs_two_factor


class PoolTimeoutMiddleware(MiddlewareMixin):
    """Handle view failures before Django renders a debug traceback."""

    def process_exception(
        self, request: HttpRequest, exception: Exception
    ) -> HttpResponseBase | None:
        if is_pool_timeout(exception):
            return service_unavailable(request)
        return None


async def _async_chunks(chunks: Iterator[bytes]) -> AsyncIterator[bytes]:
    next_chunk = sync_to_async(
        lambda: next(chunks, None), thread_sensitive=True
    )
    while (chunk := await next_chunk()) is not None:
        yield chunk


class ASGIStreamingMiddleware:
    """
    Keep Django from buffering synchronous file streams under ASGI.
    """

    def __init__(
        self, get_response: Callable[[HttpRequest], HttpResponseBase]
    ) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        response = self.get_response(request)
        if (
            isinstance(request, ASGIRequest)
            and isinstance(response, StreamingHttpResponse)
            and not response.is_async
        ):
            response.streaming_content = _async_chunks(iter(response))
        return response


class NoStoreMiddleware:
    """Tell the browser not to keep a response that sets no Cache-Control
    of its own, so Back after a session ends asks the server again."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if not response.has_header("Cache-Control"):
            add_never_cache_headers(response)
        return response


def _gate_exempt_paths() -> tuple[str, ...]:
    """Path prefixes the site gate leaves alone: static files, media and
    the API."""
    return tuple(
        p for p in (settings.STATIC_URL, settings.MEDIA_URL, "/api/") if p
    )


class SitePasswordMiddleware:
    """Temporary password gate on pages (not /api/), active only when
    SITE_PASSWORD is set — it keeps visitors from mistaking the dev site
    for a live service. To remove: delete this class, its MIDDLEWARE entry,
    the SITE_PASSWORD setting, and templates/site_password.html.

    An open gate is a signed cookie, not session data, so a visitor who
    only reads pages has no session, and a session timeout leaves the gate
    open.

    The password page sets a probe cookie. The right password without it
    means the browser keeps no cookies, and the page says so."""

    COOKIE = "site_password_ok"
    PROBE_COOKIE = "site_password_probe"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        password = settings.SITE_PASSWORD
        if (
            not password
            or request.get_signed_cookie(self.COOKIE, default=None)
            or request.path.startswith(_gate_exempt_paths())
        ):
            return self.get_response(request)
        if request.method == "POST" and "site_password" in request.POST:
            if is_ratelimited(
                request,
                group="site_password",
                key="ip",
                rate="10/m",
                method="POST",
                increment=True,
            ):
                return self._page(request, {"limited": True}, status=429)
            if secrets.compare_digest(
                request.POST["site_password"].encode(), password.encode()
            ):
                if self.PROBE_COOKIE not in request.COOKIES:
                    return self._page(request, {"cookies_blocked": True})
                response = redirect(request.get_full_path())
                response.set_signed_cookie(
                    self.COOKIE,
                    "1",
                    max_age=settings.SESSION_COOKIE_AGE,
                    secure=settings.SESSION_COOKIE_SECURE,
                    httponly=True,
                    samesite="Lax",
                )
                return response
            return self._page(request, {"error": True})
        return self._page(request)

    def _page(self, request, context=None, status=200):
        response = render(
            request, "site_password.html", context, status=status
        )
        response.set_cookie(
            self.PROBE_COOKIE,
            "1",
            secure=settings.SESSION_COOKIE_SECURE,
            httponly=True,
            samesite="Lax",
        )
        return response


class AnonymousSessionKeyMiddleware:
    """Carry the anonymous session's key across login.

    While the visitor is anonymous, their session key is copied into the
    session data. Django's ``login()`` rotates the key but keeps the data,
    so the copy survives for ``AccountAdapter.post_login`` to act on.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        session = request.session
        if (
            not request.user.is_authenticated
            and session.session_key
            and session.get(ANONYMOUS_SESSION_KEY) != session.session_key
        ):
            session[ANONYMOUS_SESSION_KEY] = session.session_key
        return self.get_response(request)


def _two_factor_exempt_paths() -> tuple[str, ...]:
    """Path prefixes a staff account can open before two-factor is set
    up: the setup and confirm pages, sign out, and what every page needs
    to load."""
    return tuple(
        p
        for p in (
            reverse("mfa_activate_totp"),
            reverse("account_reauthenticate"),
            reverse("mfa_reauthenticate"),
            reverse("account_logout"),
            reverse("browser_log"),
            reverse("csp_report"),
            reverse("health"),
            "/i18n/",
            "/jsi18n/",
            settings.STATIC_URL,
            settings.MEDIA_URL,
        )
        if p
    )


def _used_a_code(request) -> bool:
    """Whether this session has passed a code from one of the account's
    current authenticators: at sign-in, at setup, or on the confirm
    page."""
    current = set(
        Authenticator.objects.filter(user=request.user).values_list(
            "pk", flat=True
        )
    )
    return any(
        record.get("method") == "mfa" and record.get("id") in current
        for record in get_authentication_records(request, request.user)
    )


class StaffTwoFactorMiddleware:
    """Send a staff account with no two-factor to the setup page, and a
    staff session that has not passed a code to the code page. The API
    answers 403 instead. Any other account gets a 404 on the two-factor
    pages, unless it still has two-factor to turn off.

    Recovery codes that can no longer be decrypted are never shown: the
    page says so instead."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            response = self.challenge(request)
            if response is None:
                response = self.get_response(request)
        except OperationalError as error:
            if is_pool_timeout(error):
                return service_unavailable(request)
            raise
        if getattr(
            request, "two_factor_unreadable", False
        ) and request.path in (
            reverse("mfa_view_recovery_codes"),
            reverse("mfa_download_recovery_codes"),
        ):
            return render(request, "mfa/recovery_codes/unreadable.html")
        return response

    @staticmethod
    def challenge(request: HttpRequest) -> HttpResponseBase | None:
        user = request.user
        if not user.is_authenticated:
            return None
        staff = needs_two_factor(user)
        if (
            not staff
            and request.path.startswith(reverse("mfa_index"))
            and not is_mfa_enabled(user, [Authenticator.Type.TOTP])
        ):
            raise Http404
        if (
            not settings.STAFF_TWO_FACTOR_REQUIRED
            or not staff
            or request.path.startswith(_two_factor_exempt_paths())
        ):
            return None
        api = request.path.startswith("/api/")
        if not is_mfa_enabled(user, [Authenticator.Type.TOTP]):
            if api:
                return JsonResponse(
                    {"error": _("Set up two-factor sign-in first.")},
                    status=403,
                )
            return redirect("mfa_activate_totp")
        if _used_a_code(request):
            return None
        if api:
            return JsonResponse(
                {"error": _("Type your two-factor code first.")}, status=403
            )
        query = urlencode({"next": request.get_full_path()})
        return redirect(f"{reverse('mfa_reauthenticate')}?{query}")


class AnonymousSessionTimeoutMiddleware:
    """End an anonymous session after ANONYMOUS_SESSION_TIMEOUT_SECONDS
    with no request, so the next person on a shared device does not see
    the answers and chats.

    The ended session is replaced by an empty one, and a message tells
    the visitor why. Logged-in users are not touched. A visitor without a
    session does not get one from here.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not anonymous_session_timeout():
            return self.get_response(request)
        session = request.session
        now = int(time.time())
        if not request.user.is_authenticated and session_is_expired(
            session, now
        ):
            session.flush()
            request.session_ended = True
            # Stored untranslated: this request may not have the language
            # of the page that shows it.
            messages.info(
                request,
                gettext_noop(
                    "Your session ended because this page was not used for "
                    "a while. Your answers and chat are no longer shown "
                    "here. This protects your privacy on a shared phone or "
                    "computer."
                ),
                extra_tags="sticky translate session-ended",
            )
        response = self.get_response(request)
        if not getattr(request, "not_activity", False):
            session_touch(request, now)
        return response


def resolve_identity(request) -> UserIdentity:
    """Resolve the UserIdentity that owns this request's data, creating it if
    needed."""
    if request.user.is_authenticated:
        return user_identity_ensure(user=request.user)
    if not request.session.session_key:
        request.session.create()
    return user_identity_anonymous_ensure(
        session_key=request.session.session_key
    )


class IdentityRequest(HttpRequest):
    identity: UserIdentity


class IdentityMiddleware:
    """Attach a lazy ``request.identity`` UserIdentity."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.identity = SimpleLazyObject(lambda: resolve_identity(request))
        return self.get_response(request)
