import logging

from django.conf import settings
from django.contrib.auth.decorators import permission_required
from django.http import HttpResponse, HttpResponseServerError
from django.template.loader import render_to_string
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET

logger = logging.getLogger(__name__)


def server_error(request):
    """The 500 page. It runs after something already failed, so it reads
    only the request and settings, never the database."""
    timeout = settings.ANONYMOUS_SESSION_TIMEOUT_SECONDS
    # Retrying a form post as a link would send a GET the view may refuse.
    retry_url = ""
    if request.method in ("GET", "HEAD"):
        # One leading slash, so "//host" can't become a link off-site.
        retry_url = "/" + request.get_full_path().lstrip("/")
    try:
        html = render_to_string(
            "500.html",
            {
                "retry_url": retry_url,
                "timeout_minutes": timeout // 60,
            },
        )
    except Exception:
        logger.exception("The 500 page failed to render")
        text = _("Sorry, there is a problem with this site. Try again later.")
        return HttpResponse(
            text + "\n", status=500, content_type="text/plain; charset=utf-8"
        )
    return HttpResponseServerError(html)


class SentryTestError(Exception):
    pass


@require_GET
@permission_required("app.manage_site", raise_exception=True)
def sentry_fail(request):
    """Fail on purpose, so staff can check that errors reach Sentry."""
    raise SentryTestError
