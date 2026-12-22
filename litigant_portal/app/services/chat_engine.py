import hashlib
import json
import logging
from collections.abc import Callable, Iterator
from datetime import UTC
from time import monotonic
from typing import Any, Literal
from zoneinfo import ZoneInfo

import litellm
from django.conf import settings
from django.db import transaction
from django.http import StreamingHttpResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from pydantic import ValidationError

from litigant_portal.agents.base import (
    Agent,
    IdentityPrompt,
    Tool,
    ToolOutput,
    TurnTimeContext,
)
from litigant_portal.agents.citations import citation_ids, citation_ids_unknown
from litigant_portal.agents.judge import AgentJudge, JudgeVerdict
from litigant_portal.agents.tools.load_topic_flow import topic_flow_from_path
from litigant_portal.app.models import (
    ChatMessage,
    ChatThread,
    PromptArtifact,
    UserIdentity,
)
from litigant_portal.app.selectors.bedrock import (
    bedrock_model_target,
)
from litigant_portal.app.selectors.chat_engine import (
    chat_message_list,
    chat_thread_get,
)
from litigant_portal.app.selectors.site import site_get, site_get_model_target
from litigant_portal.app.selectors.topic_flow import topic_flow_url_kwargs
from litigant_portal.app.services.bedrock import (
    bedrock_catalog_invalidate_on_error,
)
from litigant_portal.app.services.upload import (
    user_upload_llm_parts,
    user_upload_render_list,
)
from litigant_portal.app.services.utils import (
    is_pool_timeout,
    release_idle_db_connection,
)
from litigant_portal.lp_logger import lp_logger

logger = logging.getLogger(__name__)

MAX_STEPS = 30
MAX_CORRECTIONS = 2
HEARTBEAT_INTERVAL_SECONDS = 10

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
    data: dict,
    model: str,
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
    num_tokens: int = 0,
    cost: float = 0.0,
) -> ChatMessage:
    """Append an accounting-only meta message to a thread — invisible to the
    LLM and the frontend, counted by chat_thread_usage."""
    return chat_message_create(
        thread_id=thread_id,
        data={"role": "meta", "kind": kind},
        model=model,
        num_tokens=num_tokens,
        meta=True,
        cost=cost,
    )


def chat_thread_generate_description(*, thread: ChatThread) -> str:
    """Generate and store a short description of a thread's conversation."""
    target = site_get_model_target(role="fast")
    model = target.model
    conversation = "\n".join(
        f"{m.data.get('role')}: {m.data.get('content')}"
        for m in chat_message_list(
            thread=thread, exclude_hidden=True, exclude_meta=True
        )
        if m.data.get("role") in ("user", "assistant")
        and m.data.get("content")
    )
    release_idle_db_connection()
    response = litellm.completion(
        **target.invocation_options(small_task=True),
        api_key=settings.BEDROCK_API_KEY,
        max_tokens=1024,
        messages=[
            {"role": "system", "content": DESCRIPTION_PROMPT},
            {"role": "user", "content": conversation[:4000]},
        ],
    )
    try:
        cost = target.completion_cost(response.usage)
    except Exception as error:
        logger.warning(
            "Title cost extraction failed (%s, model=%s)",
            type(error).__name__,
            model,
        )
        cost = 0.0
    usage = getattr(response, "usage", None)
    # Book the call's tokens/cost so chat_thread_usage reflects it.
    chat_message_inject_meta(
        thread_id=thread.id,
        kind="thread_description",
        model=model,
        num_tokens=usage.total_tokens if usage else 0,
        cost=cost,
    )
    description = (response.choices[0].message.content or "").strip()[:255]
    finish_reason = getattr(response.choices[0], "finish_reason", None)
    if not description or finish_reason == "length":
        logger.warning(
            "Thread title empty or truncated (thread=%s, model=%s, finish_reason=%s)",
            thread.id,
            model,
            finish_reason,
        )
    if description:
        thread.description = description
        thread.save(update_fields=["description", "updated_at"])
    return description


def _sse(payload: dict[str, Any]) -> str:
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


def _system_prompt_text(
    shared: str, identity_prompt: IdentityPrompt | None
) -> str:
    """The system message the model sees: shared part plus identity part."""
    if identity_prompt is None:
        return shared
    return f"{shared}\n\n{identity_prompt.text}"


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
    if not template:
        return {"render_mode": "skip"}
    return {
        "render_mode": "custom",
        "render_html": render_to_string(template, context),
    }


def _renders_after_reply(tool_class: type[Tool] | None) -> bool:
    """Whether the chat shows this tool's card below the turn's reply."""
    return tool_class is not None and tool_class.render_after_reply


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


def chat_thread_render_items(
    *, thread: ChatThread, agent_class: type[Agent]
) -> list[dict[str, Any]]:
    """Project a thread's stored messages into frontend render items."""
    agent = agent_class()
    tools = agent.tools_by_name
    messages = [
        dict(m.data)
        for m in chat_message_list(
            thread=thread, exclude_hidden=True, exclude_meta=True
        )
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
    *, tool_class, args: dict, thread_id, name: str
) -> ToolOutput:
    """Run a tool, normalizing unknown tools and errors into a ToolOutput."""
    if tool_class is None:
        return ToolOutput(result=f"Error: Unknown tool: {name}")
    try:
        return tool_class(**args)(thread_id=thread_id)
    except Exception as e:
        if is_pool_timeout(e):
            raise
        lp_logger(type=e, msg="Chat tool failed")
        if isinstance(e, ValidationError):
            summary = _validation_summary(e, fields=tool_class.model_fields)
            return ToolOutput(result=f"Error: {summary}")
        return ToolOutput(
            result=f"Error: the tool failed ({type(e).__name__})."
        )


def _validation_summary(error: ValidationError, *, fields) -> str:
    """Name each bad field and its error type, never text from the input."""
    parts = {}
    for detail in error.errors(include_input=False, include_url=False):
        loc = detail["loc"]
        field = loc[0] if loc and loc[0] in fields else "arguments"
        parts[f"{field}: {detail['type']}"] = None
    return "; ".join(parts)


def _stream_error_event(thread: ChatThread | None) -> dict[str, str]:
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
        if page:
            guided_url = reverse("pages:topic_flow", kwargs=page)
            guided_label = flow.name
            guided_message = _(
                "The assistant is temporarily unavailable. You can continue "
                "with the step-by-step guide instead."
            )
            url, label, message = guided_url, guided_label, guided_message
    except Exception as error:
        lp_logger(
            type=error, msg="chat_engine stream fallback resolution failed"
        )
    return {
        "type": "error",
        "message": message,
        "fallback_url": url,
        "fallback_label": label,
    }


def _judge_candidate(
    *, thread: ChatThread, model: str, messages: list[dict], candidate: str
) -> JudgeVerdict | None:
    """
    Audit one review, including usage when a returned verdict cannot parse.
    """
    verdict = None
    cost, num_tokens = 0.0, 0
    audit: dict[str, Any] = {"role": "meta", "kind": "judge"}
    error_category = "provider_error"
    release_idle_db_connection()
    try:
        target = bedrock_model_target(model=model)
        model = target.model
        response = litellm.completion(
            **target.invocation_options(small_task=True),
            api_key=settings.BEDROCK_API_KEY,
            max_tokens=4096,
            messages=AgentJudge.request(
                {"messages": messages, "state": thread.state}, candidate
            ),
            stream=False,
            timeout=45,
            num_retries=0,
        )
        error_category = "invalid_output"
        if response.usage:
            num_tokens = response.usage.completion_tokens or 0
        try:
            cost = target.completion_cost(response.usage)
        except Exception as error:
            logger.warning(
                "Judge cost extraction failed (%s, model=%s)",
                type(error).__name__,
                model,
            )
        if response.choices:
            audit["content"] = response.choices[0].message.content or ""
        verdict = AgentJudge.review(response)
        audit["verdict"] = verdict.model_dump(mode="json")
    except Exception as error:
        bedrock_catalog_invalidate_on_error(error)
        audit["error"] = "judge_failed"
        audit["error_category"] = (
            "timeout"
            if isinstance(error, (litellm.Timeout, TimeoutError))
            else error_category
        )
        logger.warning(
            "chat_engine judge failed (%s); "
            "releasing draft (thread=%s, model=%s)",
            type(error).__name__,
            thread.id,
            model,
        )
    # A database failure must reach the stream's error handler, not fail open.
    chat_message_create(
        thread_id=thread.id,
        data=audit,
        model=model,
        num_tokens=num_tokens,
        cost=cost,
        meta=True,
    )
    return verdict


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
    if intent not in {"message", "open"} or (
        intent == "open" and (message or attachment_ids)
    ):
        raise ValueError("Invalid chat intent or opening payload")
    opening = intent == "open"
    thread = (
        chat_thread_get(
            identity=identity, thread_id=thread_id, thread_type=thread_type
        )
        if thread_id
        else None
    )
    agent = agent_class()
    required = frozenset(
        {"text", "stream"} | ({"tools"} if agent.tools else set())
    )
    if model:
        target = bedrock_model_target(model=model, required=required)
    else:
        target = site_get_model_target(role="assistant", required=required)
    model = target.model
    thread = thread or ChatThread.objects.create(
        identity=identity, thread_type=thread_type
    )

    if "model" in agent.completion_args:
        raise ValueError(
            f"{agent_class.__name__}.completion_args must not set 'model' — "
            "the model is passed to chat_stream by the caller."
        )

    agent.prepare_thread(thread_id=thread.id)

    user_message = None
    current_time = timezone.now().astimezone(UTC)
    if not opening:
        user_data: dict[str, Any] = {"role": "user", "content": message}
        if attachment_ids:
            user_data["attachments"] = [str(i) for i in attachment_ids]
        user_message = chat_message_create(
            thread_id=thread.id,
            data=user_data,
            model=model,
        )
        current_time = user_message.created_at.astimezone(UTC)

    messages = list(chat_message_list(thread=thread, exclude_meta=True))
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
    time_context = TurnTimeContext(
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
    history: list[dict[str, Any]] = [dict(m.data) for m in messages]
    if opening:
        # Providers require a user turn to elicit a reply. This application
        # event is transient, not a statement attributed to the person.
        history.append(
            {
                "role": "user",
                "content": (
                    "Application event (not a message from the person): the "
                    "conversation was opened. Give the opening reply described "
                    "in the current context. Tools are unavailable for this turn."
                ),
            }
        )

    def event_stream() -> Iterator[str]:
        thread_event: dict[str, Any] = {
            "type": "thread",
            "thread_id": str(thread.id),
        }
        if client_timezone_invalid:
            thread_event["client_timezone_invalid"] = True
        yield _sse(thread_event)

        try:
            thread.refresh_from_db(fields=["state"])
            yield _sse({"type": "state", "state": thread.state})

            attachment_cache: dict = {}
            judge_model = site_get().judge_model
            corrections = 0
            system_prompt = agent.generate_system_prompt(thread_id=thread.id)
            identity_prompt = agent.generate_identity_prompt(
                thread_id=thread.id, time_context=time_context
            )

            for step in range(MAX_STEPS):
                tool_schemas = [] if opening else (agent.tool_schemas or [])
                prompt_artifact = prompt_artifact_get_or_create(
                    system_prompt=system_prompt,
                    tool_schemas=tool_schemas,
                )
                call_args: dict[str, Any] = {
                    **agent.completion_args,
                    **target.invocation_options(),
                    "api_key": settings.BEDROCK_API_KEY,
                    "messages": _messages_for_llm(
                        _system_prompt_text(system_prompt, identity_prompt),
                        agent.history_for_model(history),
                        attachment_cache=attachment_cache,
                        capabilities=target.capabilities,
                        allow_tools=not opening,
                    ),
                    "stream": True,
                    "stream_options": {"include_usage": True},
                }
                if tool_schemas:
                    call_args["tools"] = tool_schemas

                content_parts: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                cost = 0.0
                completion_tokens = None

                if judge_model:
                    call_args.update(timeout=45, num_retries=0)
                    last_heartbeat = monotonic()
                    yield _sse({"type": "heartbeat"})

                release_idle_db_connection()
                for chunk in litellm.completion(**call_args):
                    if judge_model:
                        now = monotonic()
                        if now - last_heartbeat >= HEARTBEAT_INTERVAL_SECONDS:
                            last_heartbeat = now
                            yield _sse({"type": "heartbeat"})
                    usage = getattr(chunk, "usage", None)
                    if usage:
                        try:
                            cost = target.completion_cost(usage)
                            completion_tokens = usage.completion_tokens
                        except Exception as error:
                            lp_logger(
                                type=error,
                                msg="Chat cost/usage extraction failed",
                            )
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta

                    if delta.content:
                        content_parts.append(delta.content)
                        if not judge_model:
                            yield _sse(
                                {
                                    "type": "content_delta",
                                    "content": delta.content,
                                }
                            )

                    for tc in delta.tool_calls or []:
                        while tc.index >= len(tool_calls):
                            tool_calls.append(
                                {
                                    "id": None,
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                }
                            )
                        slot = tool_calls[tc.index]
                        if tc.id:
                            slot["id"] = tc.id
                        if tc.function and tc.function.name:
                            slot["function"]["name"] = tc.function.name
                        if tc.function and tc.function.arguments:
                            slot["function"]["arguments"] += (
                                tc.function.arguments
                            )

                if not content_parts and not tool_calls:
                    logger.warning(
                        "chat_engine model returned an empty response"
                    )
                    yield _sse(_stream_error_event(thread))
                    yield _sse({"type": "done"})
                    return

                if opening and tool_calls:
                    raise ValueError(
                        "Tools are unavailable during chat opening"
                    )

                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": "".join(content_parts),
                }
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                unknown = citation_ids_unknown(
                    assistant_msg["content"],
                    _supplied_citation_ids(
                        call_args["messages"][0]["content"],
                        call_args["messages"][1:],
                    ),
                )
                if unknown:
                    assistant_msg["unknown_citations"] = unknown
                    logger.warning(
                        "chat_engine unknown citation ids %s in thread %s",
                        unknown,
                        thread.id,
                    )
                verdict = None
                if judge_model and not tool_calls:
                    yield _sse({"type": "judging"})
                    verdict = _judge_candidate(
                        thread=thread,
                        model=judge_model,
                        messages=call_args["messages"],
                        candidate=assistant_msg["content"],
                    )
                rejected = verdict is not None and not verdict.approved
                history.append(assistant_msg)

                if rejected:
                    chat_message_create(
                        thread_id=thread.id,
                        data=assistant_msg,
                        model=model,
                        num_tokens=completion_tokens,
                        cost=cost,
                        prompt_artifact=prompt_artifact,
                        identity_prompt=identity_prompt,
                        meta=True,
                    )
                    if corrections < MAX_CORRECTIONS and step < MAX_STEPS - 1:
                        corrections += 1
                        history.append(AgentJudge.correction(verdict))
                        continue
                    logger.warning(
                        "chat_engine judge corrections exhausted; "
                        "releasing last draft (thread=%s)",
                        thread.id,
                    )

                if (
                    judge_model
                    and not tool_calls
                    and (rejected or verdict is None)
                ):
                    assistant_msg = {
                        **assistant_msg,
                        "review_warning": True,
                    }
                # Rejected drafts already own their generation usage in audit rows.
                chat_message_create(
                    thread_id=thread.id,
                    data=assistant_msg,
                    model=model,
                    num_tokens=0 if rejected else completion_tokens,
                    cost=0.0 if rejected else cost,
                    prompt_artifact=prompt_artifact,
                    identity_prompt=identity_prompt,
                )

                if judge_model and assistant_msg["content"]:
                    event = {
                        "type": "content_delta",
                        "content": assistant_msg["content"],
                    }
                    if assistant_msg.get("review_warning"):
                        event["review_warning"] = assistant_msg[
                            "review_warning"
                        ]
                    yield _sse(event)

                if not tool_calls:
                    break

                refresh = False
                for tool_call in tool_calls:
                    fn = tool_call.get("function", {})
                    name = fn.get("name", "")
                    tool_id = tool_call.get("id") or ""
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    tool_class = agent.tools_by_name.get(name)

                    yield _sse(
                        {
                            "type": "tool_call",
                            "id": tool_id,
                            "name": name,
                            "args": args,
                            "after_reply": _renders_after_reply(tool_class),
                            **(
                                _render_tool(
                                    tool_class.tool_call_template,
                                    {"args": args},
                                )
                                if tool_class is not None
                                else {"render_mode": "skip"}
                            ),
                        }
                    )

                    output = _execute_tool(
                        tool_class=tool_class,
                        args=args,
                        thread_id=thread.id,
                        name=name,
                    )
                    refresh = refresh or output.refresh_system_prompt

                    tool_msg: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": tool_id,
                        "name": name,
                        "content": output.result,
                    }
                    if output.render_data is not None:
                        tool_msg["data"] = output.render_data
                    history.append(tool_msg)
                    chat_message_create(
                        thread_id=thread.id,
                        data=tool_msg,
                        model=model,
                        cost=output.cost,
                    )

                    yield _sse(
                        {
                            "type": "tool_response",
                            "id": tool_id,
                            "name": name,
                            "render_data": output.render_data,
                            **(
                                _render_tool(
                                    tool_class.tool_result_template,
                                    {"data": output.render_data or {}},
                                )
                                if tool_class is not None
                                else {"render_mode": "skip"}
                            ),
                        }
                    )

                thread.refresh_from_db(fields=["state"])
                yield _sse({"type": "state", "state": thread.state})

                if refresh:
                    # A tool stored something: the briefcase panel is stale.
                    yield _sse({"type": "briefcase_changed"})
                    system_prompt = agent.generate_system_prompt(
                        thread_id=thread.id
                    )
                    identity_prompt = agent.generate_identity_prompt(
                        thread_id=thread.id, time_context=time_context
                    )

            if not opening and not thread.description:
                try:
                    description = chat_thread_generate_description(
                        thread=thread
                    )
                    if description:
                        yield _sse(
                            {
                                "type": "description",
                                "description": description,
                            }
                        )
                except Exception as error:
                    if is_pool_timeout(error):
                        raise
                    bedrock_catalog_invalidate_on_error(error)
                    lp_logger(
                        type=error,
                        msg="chat_engine description generation failed",
                        context={
                            "status_code": getattr(error, "status_code", None)
                        },
                    )

            thread.save(update_fields=["updated_at"])
            yield _sse({"type": "done"})
        except Exception as error:
            bedrock_catalog_invalidate_on_error(error)
            lp_logger(
                type=error,
                msg="chat_engine stream failed",
                context={"status_code": getattr(error, "status_code", None)},
            )
            yield _sse(
                _stream_error_event(None if is_pool_timeout(error) else thread)
            )
            yield _sse({"type": "done"})

    response = StreamingHttpResponse(
        event_stream(), content_type="text/event-stream"
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response
