import logging
import sys

from django.contrib.auth.decorators import permission_required
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

from litigant_portal.app.services.utils import is_pool_timeout
from litigant_portal.app.session import anonymous_session_timeout_minutes

logger = logging.getLogger(__name__)


def server_error(request: HttpRequest) -> HttpResponse:
    # Django calls handler500 without an exception argument for failures
    # outside the view, including errors while rendering a 404.
    if is_pool_timeout(sys.exception()):
        return service_unavailable(request)
    return _error_page(request, status=500)


def service_unavailable(request: HttpRequest) -> HttpResponse:
    if request.path_info.startswith("/api/"):
        return JsonResponse(
            {
                "error": _(
                    "Sorry, there is a problem with this site. Try again later."
                )
            },
            status=503,
        )
    return _error_page(request, status=503)


def _error_page(request: HttpRequest, *, status: int) -> HttpResponse:
    """Use only the request and settings, never the database."""
    # Retrying a form post as a link would send a GET the view may refuse.
    retry_url = ""
    if request.method in ("GET", "HEAD"):
        # One leading slash, so "//host" can't become a link off-site.
        retry_url = "/" + request.get_full_path().lstrip("/")
    try:
        html = render_to_string(
            "500.html",
            {
                "status_code": status,
                "retry_url": retry_url,
                "timeout_minutes": anonymous_session_timeout_minutes(),
            },
        )
    except Exception:
        logger.exception("The error page failed to render")
        text = _("Sorry, there is a problem with this site. Try again later.")
        return HttpResponse(
            text + "\n",
            status=status,
            content_type="text/plain; charset=utf-8",
        )
    return HttpResponse(html, status=status)


class SentryTestError(Exception):
    pass


@require_GET
@permission_required("app.manage_site", raise_exception=True)
def sentry_fail(request: HttpRequest) -> HttpResponse:
    """Fail on purpose, so staff can check that errors reach Sentry."""
    raise SentryTestError
