from django.http import HttpRequest, JsonResponse
from django.utils.translation import gettext as _

from litigant_portal.agents.base import Agent
from litigant_portal.app.models import ChatThread
from litigant_portal.app.selectors.chat_engine import (
    chat_thread_get,
    chat_thread_list,
    chat_thread_usage,
)
from litigant_portal.app.services import chat
from litigant_portal.app.services.chat_engine import (
    chat_thread_delete,
    chat_thread_render_items,
)


def thread_list(request: HttpRequest, *, thread_type: str) -> JsonResponse:
    """List the identity's threads for this surface."""
    threads = [
        {
            "id": str(thread.id),
            "description": thread.description,
            "snippet": (thread.snippet or "")[:500],
            "last_at": (
                thread.last_message_at or thread.updated_at
            ).isoformat(),
        }
        for thread in chat_thread_list(
            identity=request.identity, thread_type=thread_type
        )
    ]
    return JsonResponse({"threads": threads})


def message_list(
    request: HttpRequest,
    thread_id,
    *,
    agent_class: type[Agent],
    thread_type: str,
) -> JsonResponse:
    """Load a thread's messages and state so the frontend can render it."""
    try:
        thread = chat_thread_get(
            identity=request.identity,
            thread_id=thread_id,
            thread_type=thread_type,
        )
    except ChatThread.DoesNotExist:
        return JsonResponse({"error": _("Thread not found")}, status=404)

    return JsonResponse(
        {
            "id": str(thread.id),
            "description": thread.description,
            "outstanding_turns": chat.outstanding(thread=thread),
            "items": chat_thread_render_items(
                thread=thread, agent_class=agent_class
            ),
            "state": thread.state,
        }
    )


def thread_usage(
    request: HttpRequest, thread_id, *, thread_type: str
) -> JsonResponse:
    """Total tokens and cost for a thread."""
    try:
        thread = chat_thread_get(
            identity=request.identity,
            thread_id=thread_id,
            thread_type=thread_type,
        )
    except ChatThread.DoesNotExist:
        return JsonResponse({"error": _("Thread not found")}, status=404)

    return JsonResponse(chat_thread_usage(thread=thread))


def thread_delete(
    request: HttpRequest, thread_id, *, thread_type: str
) -> JsonResponse:
    """Delete a thread (and its messages) owned by the current identity."""
    try:
        chat_thread_delete(
            identity=request.identity,
            thread_id=thread_id,
            thread_type=thread_type,
        )
    except ChatThread.DoesNotExist:
        return JsonResponse({"error": _("Thread not found")}, status=404)
    return JsonResponse({"deleted": True})
