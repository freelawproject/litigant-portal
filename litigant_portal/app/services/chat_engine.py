import hashlib
import json
from collections.abc import Callable
from datetime import UTC
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo

import litellm
from django.conf import settings
from django.db import transaction
from django.http import StreamingHttpResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from litigant_portal.agents.base import (
    Agent,
    IdentityPrompt,
    Tool,
    ToolOutput,
    TurnTimeContext,
)
from litigant_portal.agents.bedrock import ResolvedBedrockModel
from litigant_portal.agents.citations import citation_ids
from litigant_portal.agents.engine import MODEL_TIMEOUT_SECONDS
from litigant_portal.agents.tools.load_topic_flow import topic_flow_from_path
from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    ChatTurn,
    PromptArtifact,
    UserIdentity,
)
from litigant_portal.app.selectors.bedrock import (
    bedrock_model_target as bedrock_model_target,
)
from litigant_portal.app.selectors.chat_engine import (
    chat_message_list,
)
from litigant_portal.app.selectors.chat_engine import (
    chat_thread_get as chat_thread_get,
)
from litigant_portal.app.selectors.site import site_get_model_target
from litigant_portal.app.selectors.topic_flow import topic_flow_url_kwargs
from litigant_portal.app.services.upload import (
    user_upload_llm_parts,
    user_upload_render_list,
)
from litigant_portal.app.services.utils import (
    is_pool_timeout,
    release_idle_db_connection,
)
from litigant_portal.lp_logger import EVENTS, lp_logger
from litigant_portal.workers.types import (
    ErrorEventType,
    ToolCallEventType,
    ToolResponseEventType,
)

DESCRIPTION_PROMPT = (
    "Write a very short title (at most 6 words) for the following "
    "conversation. Return only the title — no quotes, no trailing "
    "punctuation."
)


def prompt_artifact_content_hash(
    *, system_prompt: str, tool_schemas: list[dict]
) -> str:
    """Hash a canonical representation of the model's instruction state."""
    content = json.dumps(
        {
            "system_prompt": system_prompt,
            "tool_schemas": tool_schemas,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def prompt_artifact_get_or_create(
    *, system_prompt: str, tool_schemas: list[dict]
) -> PromptArtifact:
    """Return the shared artifact for an exact model instruction state."""
    content_hash = prompt_artifact_content_hash(
        system_prompt=system_prompt, tool_schemas=tool_schemas
    )
    artifact, _ = PromptArtifact.objects.get_or_create(
        content_hash=content_hash,
        defaults={
            "system_prompt": system_prompt,
            "tool_schemas": tool_schemas,
        },
    )
    return artifact


def chat_message_create(
    *,
    thread_id,
    data: dict[str, Any],
    model: str,
    turn: ChatTurn | None = None,
    num_tokens: int | None = None,
    hidden: bool = False,
    meta: bool = False,
    cost: float = 0.0,
    prompt_artifact: PromptArtifact | None = None,
    identity_prompt: IdentityPrompt | None = None,
) -> ChatMessage:
    """Add a message to a thread."""
    if num_tokens is None:
        num_tokens = litellm.token_counter(
            model=model, text=data.get("content", "")
        )
    return ChatMessage.objects.create(
        thread_id=thread_id,
        turn=turn,
        data=data,
        hidden=hidden,
        meta=meta,
        num_tokens=num_tokens,
        cost=cost,
        git_sha=settings.GIT_SHA,
        prompt_artifact=prompt_artifact,
        identity_prompt=identity_prompt.for_storage()
        if identity_prompt
        else {},
    )


def chat_thread_delete(
    *, identity: UserIdentity, thread_id: str, thread_type: str
) -> None:
    """Delete a thread (and its messages, via cascade) owned by the identity."""
    chat_thread_get(
        identity=identity, thread_id=thread_id, thread_type=thread_type
    ).delete()


StateUpdates = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


def chat_thread_state_merge(*, thread_id, updates: StateUpdates) -> dict:
    """Merge ``updates`` into a thread's state under a row lock.

    ``updates`` is the dict to merge, or a callable given the locked
    current state and returning that dict (return {} to skip the write).
    Every thread-state write goes through here so no writer can race
    another's read-modify-write.
    """
    with transaction.atomic():
        thread = ChatThread.objects.select_for_update().get(id=thread_id)
        state = thread.state or {}
        merged = updates(state) if callable(updates) else updates
        if merged:
            thread.state = {**state, **merged}
            thread.save(update_fields=["state", "updated_at"])
        return thread.state


def chat_message_inject_hidden(
    *, thread_id, content: str, model: str, role: str = "user"
) -> ChatMessage:
    """Append a hidden message to a thread's history."""
    return chat_message_create(
        thread_id=thread_id,
        data={"role": role, "content": content},
        model=model,
        hidden=True,
    )


def chat_message_inject_meta(
    *,
    thread_id,
    kind: str,
    model: str,
    turn: ChatTurn | None = None,
    num_tokens: int = 0,
    cost: float = 0.0,
) -> ChatMessage:
    """Append an accounting-only meta message to a thread — invisible to the
    LLM and the frontend, counted by chat_thread_usage."""
    return chat_message_create(
        thread_id=thread_id,
        data={"role": "meta", "kind": kind},
        turn=turn,
        model=model,
        num_tokens=num_tokens,
        meta=True,
        cost=cost,
    )


def model_target(agent: Agent, model: str | None) -> ResolvedBedrockModel:
    if "model" in agent.completion_args:
        raise ValueError("The chat service supplies the model")
    required = frozenset(
        {"text", "stream"} | ({"tools"} if agent.tools else set())
    )
    if model:
        return bedrock_model_target(model=model, required=required)
    return site_get_model_target(role="assistant", required=required)


def chat_thread_generate_description(
    *, thread: ChatThread, turn: ChatTurn | None = None
) -> str:
    """Generate and store a short description of a thread's conversation."""
    target = site_get_model_target(role="fast")
    model = target.model
    conversation = "\n".join(
        f"{m.data.get('role')}: {m.data.get('content')}"
        for m in chat_message_list(
            thread=thread,
            through_sequence=turn.sequence if turn else None,
            exclude_hidden=True,
            exclude_meta=True,
        )
        if m.data.get("role") in ("user", "assistant")
        and m.data.get("content")
    )
    options: dict[str, Any] = target.invocation_options(small_task=True)
    if turn is not None:
        options.update(timeout=MODEL_TIMEOUT_SECONDS, num_retries=0)
    release_idle_db_connection()
    response = cast(
        litellm.ModelResponse,
        litellm.completion(
            **options,
            api_key=settings.BEDROCK_API_KEY,
            max_tokens=1024,
            messages=[
                {"role": "system", "content": DESCRIPTION_PROMPT},
                {"role": "user", "content": conversation[:4000]},
            ],
        ),
    )
    usage = getattr(response, "usage", None)
    try:
        cost = target.completion_cost(usage) if usage is not None else 0.0
    except Exception as error:
        lp_logger(type=error, msg="Title cost extraction failed")
        cost = 0.0
    # Book the call's tokens/cost so chat_thread_usage reflects it.
    chat_message_inject_meta(
        thread_id=thread.id,
        kind="thread_description",
        turn=turn,
        model=model,
        num_tokens=usage.total_tokens if usage else 0,
        cost=cost,
    )
    description = (response.choices[0].message.content or "").strip()[:255]
    finish_reason = getattr(response.choices[0], "finish_reason", None)
    if not description or finish_reason == "length":
        lp_logger(type=EVENTS.warning, msg="Thread title empty or truncated")
    if description:
        thread.description = description
        thread.save(update_fields=["description", "updated_at"])
    return description


def _sse(payload: object) -> str:
    """Serialize a payload as a single SSE ``data:`` frame."""
    return f"data: {json.dumps(payload)}\n\n"


def _to_llm_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Project a stored message onto the exact litellm message shape."""
    role = msg.get("role")
    if role == "tool":
        return {
            "role": "tool",
            "tool_call_id": msg.get("tool_call_id"),
            "name": msg.get("name"),
            "content": msg.get("content", ""),
        }
    if role == "assistant":
        out: dict[str, Any] = {
            "role": "assistant",
            "content": msg.get("content", ""),
        }
        if msg.get("tool_calls"):
            out["tool_calls"] = msg["tool_calls"]
        return out
    return {"role": "user", "content": msg.get("content", "")}


def _supplied_citation_ids(
    system_prompt: str, history: list[dict[str, Any]]
) -> set[str]:
    """
    Source IDs supplied in this model request's system and flow messages.

    Inspect the outgoing context, after the agent adapts history, rather
    than querying corpus content that the model might not have received.
    """
    ids = set(citation_ids(system_prompt))
    for msg in history:
        if msg.get("role") == "tool" and msg.get("name") == "LoadTopicFlow":
            ids.update(citation_ids(msg.get("content", "")))
    return ids


def _messages_for_llm(
    system_prompt: str,
    history: list[dict[str, Any]],
    *,
    attachment_cache: dict,
    capabilities: frozenset[str],
    allow_tools: bool = True,
) -> list[dict[str, Any]]:
    """Prepend the (never-stored) system prompt and project to litellm shape,
    and inject attachment content parts or stubs."""
    hydrated = user_upload_llm_parts(
        history=history, cache=attachment_cache, capabilities=capabilities
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt}
    ]
    if history and history[0].get("role") == "assistant":
        # An automatic greeting can precede the person's first message.
        # Preserve a user-first provider history without storing a fake turn.
        messages.append(
            {
                "role": "user",
                "content": "Application event: the conversation was opened "
                "before the following assistant reply.",
            }
        )
    for i, msg in enumerate(history):
        llm_msg = _to_llm_message(msg)
        if i in hydrated:
            llm_msg["content"] = hydrated[i]
        # A tools-disabled request cannot replay structured tool blocks on
        # Bedrock. Retain their meaning as labeled history, not fresh calls.
        if not allow_tools:
            if calls := llm_msg.pop("tool_calls", None):
                llm_msg["content"] = (
                    f"{llm_msg['content']}\nHistorical tool calls: "
                    f"{json.dumps(calls)}"
                )
            if llm_msg["role"] == "tool":
                llm_msg = {
                    "role": "user",
                    "content": f"Historical {llm_msg['name']} result:\n"
                    f"{llm_msg['content']}",
                }
        messages.append(llm_msg)
    return messages


def _render_tool(template: str | bool | None, context: dict) -> dict[str, Any]:
    """Resolve a tool's render template into a frontend rendering directive."""
    # No template (None or False) renders nothing: raw args and result data
    # are for developers, not for the person in the conversation.
    if not isinstance(template, str) or not template:
        return {"render_mode": "skip"}
    return {
        "render_mode": "custom",
        "render_html": render_to_string(template, context),
    }


def _renders_after_reply(tool_class: type[Tool] | None) -> bool:
    """Whether the chat shows this tool's card below the turn's reply."""
    return tool_class is not None and tool_class.render_after_reply


def tool_call_event(
    tool: type[Tool] | None, tool_id: str, name: str, args: dict[str, Any]
) -> ToolCallEventType:
    return cast(
        ToolCallEventType,
        {
            "type": "tool_call",
            "id": tool_id,
            "name": name,
            "args": args,
            "after_reply": _renders_after_reply(tool),
            **_render_tool(
                tool.tool_call_template if tool else None, {"args": args}
            ),
        },
    )


def tool_response_event(
    tool: type[Tool] | None, data: dict[str, Any]
) -> ToolResponseEventType:
    return cast(
        ToolResponseEventType,
        {
            "type": "tool_response",
            "id": data["tool_call_id"],
            "name": data["name"],
            "render_data": data.get("data"),
            **_render_tool(
                tool.tool_result_template if tool else None,
                {"data": data.get("data") or {}},
            ),
        },
    )


def _tool_item(tool_call: dict, results: dict, tools: dict) -> dict[str, Any]:
    """Build a frontend tool descriptor from a stored assistant tool call."""
    fn = tool_call.get("function", {})
    name = fn.get("name", "")
    tool_id = tool_call.get("id") or ""
    try:
        args = json.loads(fn.get("arguments") or "{}")
    except json.JSONDecodeError:
        args = {}

    tool_class = tools.get(name)
    render_data = (results.get(tool_id) or {}).get("data")

    if tool_class is not None:
        call = _render_tool(tool_class.tool_call_template, {"args": args})
        result = _render_tool(
            tool_class.tool_result_template, {"data": render_data or {}}
        )
    else:
        call = {"render_mode": "skip"}
        result = {"render_mode": "skip"}

    return {
        "kind": "tool",
        "id": tool_id,
        "name": name,
        "args": args,
        "render_data": render_data,
        "call_render_mode": call["render_mode"],
        "call_render_html": call.get("render_html", ""),
        "result_render_mode": result["render_mode"],
        "result_render_html": result.get("render_html", ""),
        "after_reply": _renders_after_reply(tool_class),
    }


def conversation_messages(
    thread: ChatThread, *, turn: ChatTurn | None = None, visible: bool = False
) -> list[ChatMessage]:
    """
    Present only paired tool calls and results to the model and browser.
    Stop or a dead worker can leave the last request partly answered.
    The original assistant message stays intact for the audit export.
    """
    messages = list(
        chat_message_list(
            thread=thread,
            through_sequence=turn.sequence if turn else None,
            exclude_meta=True,
            exclude_hidden=visible,
        )
    )
    results: set[str] = set()
    history: list[ChatMessage] = []
    for message in reversed(messages):
        data = message.data
        if data.get("role") == "tool":
            if tool_id := data.get("tool_call_id"):
                results.add(tool_id)
        else:
            if calls := data.get("tool_calls"):
                completed = [
                    call for call in calls if call.get("id") in results
                ]
                if not completed and not data.get("content"):
                    results.clear()
                    continue
                if len(completed) != len(calls):
                    message.data = {**data, "tool_calls": completed}
            results.clear()
        history.append(message)
    history.reverse()
    return history


def chat_thread_render_items(
    *, thread: ChatThread, agent_class: type[Agent]
) -> list[dict[str, Any]]:
    """Project a thread's stored messages into frontend render items."""
    agent = agent_class()
    tools = agent.tools_by_name
    messages = [
        dict(m.data) for m in conversation_messages(thread, visible=True)
    ]
    results = {
        m.get("tool_call_id"): m for m in messages if m.get("role") == "tool"
    }

    items: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "user":
            item: dict[str, Any] = {
                "kind": "user",
                "content": msg.get("content", ""),
            }
            if msg.get("attachments"):
                item["attachments"] = user_upload_render_list(
                    msg["attachments"]
                )
            items.append(item)
        elif role == "assistant":
            content = msg.get("content", "")
            if content:
                item = {"kind": "assistant", "content": content}
                if msg.get("review_warning"):
                    item["review_warning"] = True
                items.append(item)
            for tool_call in msg.get("tool_calls") or []:
                items.append(_tool_item(tool_call, results, tools))
    return items


def _execute_tool(
    *,
    tool_class: type[Tool] | None,
    args: dict[str, Any],
    thread_id: UUID,
    name: str,
) -> ToolOutput:
    """Run a tool, normalizing unknown tools and errors into a ToolOutput."""
    try:
        if tool_class is None:
            raise ValueError(f"Unknown tool: {name}")
        return tool_class(**args)(thread_id=thread_id)
    except Exception as e:
        if is_pool_timeout(e):
            raise
        lp_logger(type=e, msg="Chat tool failed")
        return ToolOutput(result=f"Error: {e}")


def _stream_error_event(thread: ChatThread | None) -> ErrorEventType:
    """Return safe user-facing copy and the best available guided-flow link."""
    url, label = "/", _("Browse the help topics")
    message = _(
        "The assistant is temporarily unavailable. You can browse "
        "the help topics instead."
    )
    try:
        active_path = (
            (thread.state or {}).get("active_topic_flow") if thread else None
        )
        flow = (
            topic_flow_from_path(active_path, graph=False)
            if isinstance(active_path, str)
            else None
        )
        page = topic_flow_url_kwargs(flow) if flow else None
        if page and flow:
            guided_url = reverse("pages:topic_flow", kwargs=page)
            guided_label = flow.name
            guided_message = _(
                "The assistant is temporarily unavailable. You can continue "
                "with the step-by-step guide instead."
            )
            url, label, message = guided_url, guided_label, guided_message
    except Exception as error:
        lp_logger(type=error, msg="Chat fallback resolution failed")
    return {
        "type": "error",
        "message": message,
        "fallback_url": url,
        "fallback_label": label,
    }


def turn_time(
    messages: list[ChatMessage],
    user_message: ChatMessage | None,
    client_timezone: ZoneInfo | None,
    turn: ChatTurn | None,
) -> TurnTimeContext:
    """
    Keep the submission time fixed during a turn. An earlier queued
    reply may belong in history even if it arrived after submission.
    """
    opening = user_message is None
    current_time = (
        user_message.created_at
        if user_message is not None
        else turn.created_at
        if turn
        else timezone.now()
    ).astimezone(UTC)
    previous_messages = [
        m
        for m in reversed(messages)
        if (user_message is None or m.id != user_message.id)
        and not m.hidden
        and m.data.get("role") in {"user", "assistant"}
        and (m.data.get("content") or m.data.get("attachments"))
        and m.created_at <= current_time
    ]
    previous_user_message = next(
        (m for m in previous_messages if m.data.get("role") == "user"),
        None,
    )
    return TurnTimeContext(
        current_time=current_time,
        elapsed_since_previous_user_message=(
            current_time - previous_user_message.created_at.astimezone(UTC)
            if previous_user_message is not None
            else None
        ),
        client_timezone=client_timezone,
        turn_kind=("resume" if previous_messages else "start")
        if opening
        else "message",
        elapsed_since_last_message=(
            current_time - previous_messages[0].created_at.astimezone(UTC)
            if previous_messages
            else None
        ),
    )


def chat_stream(
    *,
    identity: UserIdentity,
    message: str,
    agent_class: type[Agent],
    thread_type: str,
    model: str | None = None,
    thread_id: str | None = None,
    attachment_ids: list[str] | None = None,
    client_timezone: ZoneInfo | None = None,
    client_timezone_invalid: bool = False,
    intent: Literal["message", "open"] = "message",
) -> StreamingHttpResponse:
    """Stream an agent's reply for ``message``, running the tool loop."""
    from litigant_portal.app.services import chat

    events = chat.run(
        identity=identity,
        message=message,
        agent_class=agent_class,
        thread_type=thread_type,
        model=model,
        thread_id=thread_id,
        attachment_ids=attachment_ids,
        client_timezone=client_timezone,
        client_timezone_invalid=client_timezone_invalid,
        intent=intent,
    )
    response = StreamingHttpResponse(
        (_sse(event) for event in events), content_type="text/event-stream"
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response
