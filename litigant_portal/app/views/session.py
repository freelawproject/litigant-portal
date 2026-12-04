import time

from django.http import HttpRequest, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from litigant_portal.app.session import (
    not_activity,
    session_marker,
    session_seconds_left,
    session_touch,
)


@not_activity
@never_cache
@require_http_methods(["GET", "POST"])
def session_status(request: HttpRequest) -> JsonResponse:
    """Seconds left before the anonymous session ends, and the session's
    marker. GET only reads; POST counts as activity first."""
    now = int(time.time())
    if request.method == "POST":
        session_touch(request, now)
    return JsonResponse(
        {
            "seconds_left": session_seconds_left(request, now),
            "session": session_marker(request),
        }
    )
