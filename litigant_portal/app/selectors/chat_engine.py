import json
import re

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery, Sum
from django.db.models.fields.json import KT

from litigant_portal.app.models import ChatMessage, ChatThread, UserIdentity
from litigant_portal.app.models.chat_engine import USER_CHAT_THREAD_TYPE


def chat_thread_list(
    *, identity: UserIdentity, thread_type: str
) -> QuerySet[ChatThread]:
    """
    An identity's threads, excluding assistant drafts with no user message.
    """
    visible = ChatMessage.objects.filter(
        thread=OuterRef("pk"), hidden=False, meta=False
    ).order_by(F("turn__sequence").desc(nulls_last=True), "-created_at")
    snippet_source = visible.filter(
        data__role__in=["user", "assistant"]
    ).exclude(data__content="")
    threads = ChatThread.objects.filter(
        identity=identity, thread_type=thread_type
    )
    if thread_type == USER_CHAT_THREAD_TYPE:
        threads = threads.filter(Exists(visible.filter(data__role="user")))
    return threads.annotate(
        last_message_at=Subquery(visible.values("created_at")[:1]),
        snippet=Subquery(snippet_source.values(text=KT("data__content"))[:1]),
    ).order_by("-updated_at")


def chat_thread_get(
    *, identity: UserIdentity, thread_id, thread_type: str
) -> ChatThread:
    """A single thread scoped by identity and thread type."""
    return ChatThread.objects.get(
        id=thread_id, identity=identity, thread_type=thread_type
    )


def chat_thread_identity_get(*, thread_id) -> UserIdentity:
    """The identity that owns a thread (raises ChatThread.DoesNotExist).

    Takes no identity input: the engine already checked ownership when it
    resolved the thread, so tools running inside a turn look the owner up
    by thread id alone.
    """
    thread = ChatThread.objects.select_related("identity").get(id=thread_id)
    return thread.identity


def chat_message_list(
    *,
    thread: ChatThread,
    through_sequence: int | None = None,
    exclude_hidden: bool = False,
    exclude_meta: bool = False,
) -> QuerySet[ChatMessage]:
    """A thread's messages, oldest first. The unfiltered default is the
    accounting view (usage sums everything); exclude_meta gives the LLM
    history; exclude_hidden + exclude_meta gives the frontend render view."""
    # A second input can arrive before the first reply. Keep legacy
    # messages first and each turn's input, tools and reply together.
    messages = ChatMessage.objects.filter(thread=thread).order_by(
        F("turn__sequence").asc(nulls_first=True), "created_at"
    )
    if through_sequence is not None:
        messages = messages.filter(
            Q(turn__isnull=True) | Q(turn__sequence__lte=through_sequence)
        )
    if exclude_hidden:
        messages = messages.filter(hidden=False)
    if exclude_meta:
        messages = messages.filter(meta=False)
    return messages


def chat_thread_owner_label(*, thread: ChatThread) -> str:
    """The review label for a thread's owner: email or truncated session key."""
    identity = thread.identity
    if identity.user_id:
        return identity.user.email or identity.user.username
    return f"anonymous (session {identity.session_key_short})"


def chat_thread_export_data(*, thread: ChatThread) -> dict:
    """Full-fidelity audit export: thread metadata plus every message row.

    Built from raw ChatMessage.data with hidden and meta rows included. The
    frontend render path (thread_render_items) is lossy and unsuitable here.
    """
    identity = thread.identity
    messages = list(
        chat_message_list(thread=thread).select_related("prompt_artifact")
    )
    prompt_artifacts = {}
    for message in messages:
        artifact = message.prompt_artifact
        if artifact is None:
            continue
        artifact_id = str(artifact.id)
        prompt_artifacts.setdefault(
            artifact_id,
            {
                "id": artifact_id,
                "content_hash": artifact.content_hash,
                "system_prompt": artifact.system_prompt,
                "tool_schemas": artifact.tool_schemas,
            },
        )
    return {
        "thread_id": str(thread.id),
        "thread_type": thread.thread_type,
        "description": thread.description,
        "created_at": thread.created_at.isoformat(),
        "updated_at": thread.updated_at.isoformat(),
        "owner": {
            # identity_id is the stable handle; the short key is only a hint.
            "identity_id": str(identity.id),
            "user_email": identity.user.email if identity.user_id else None,
            "username": identity.user.username if identity.user_id else None,
            "session_key": identity.session_key_short,
        },
        "prompt_artifacts": list(prompt_artifacts.values()),
        "messages": [
            {
                "id": str(m.id),
                "created_at": m.created_at.isoformat(),
                "hidden": m.hidden,
                "meta": m.meta,
                "num_tokens": m.num_tokens,
                "cost": m.cost,
                "git_sha": m.git_sha,
                "prompt_artifact_id": (
                    str(m.prompt_artifact_id) if m.prompt_artifact_id else None
                ),
                "identity_prompt": m.identity_prompt,
                "data": dict(m.data),
            }
            for m in messages
        ],
    }


def chat_thread_export_markdown(*, thread: ChatThread) -> str:
    """Human-readable audit transcript of every message row."""
    export = chat_thread_export_data(thread=thread)
    messages = export["messages"]
    artifacts_by_id = {
        artifact["id"]: artifact for artifact in export["prompt_artifacts"]
    }
    lines = [
        f"# Chat transcript {export['thread_id']}",
        "",
        f"- Owner: {chat_thread_owner_label(thread=thread)}",
        f"- Started: {export['created_at']}",
        f"- Description: {export['description'] or '(none)'}",
    ]
    if messages:
        lines.append(f"- Deployed SHA: {_sha_label(messages[0]['git_sha'])}")

    previous_sha = messages[0]["git_sha"] if messages else None
    active_prompt_artifact_id = None
    active_identity_text = ""
    for msg in messages:
        if msg["git_sha"] != previous_sha:
            lines += [
                "",
                f"**Deployed SHA changed to {_sha_label(msg['git_sha'])}**",
            ]
            previous_sha = msg["git_sha"]
        prompt_artifact_id = msg["prompt_artifact_id"]
        if (
            prompt_artifact_id is not None
            and prompt_artifact_id != active_prompt_artifact_id
        ):
            lines.append("")
            lines.extend(
                _prompt_artifact_lines(artifacts_by_id[prompt_artifact_id])
            )
            active_prompt_artifact_id = prompt_artifact_id
        # Only a model call can change the identity part, and an empty one
        # on a model call is a definite "no facts were sent", not unknown.
        if prompt_artifact_id is not None:
            identity_text = msg["identity_prompt"].get("text", "")
            if identity_text != active_identity_text:
                lines.append("")
                lines.extend(_identity_prompt_lines(identity_text))
                active_identity_text = identity_text
        lines.append("")
        lines.extend(_message_lines(msg))
    return "\n".join(lines) + "\n"


def _sha_label(git_sha: str) -> str:
    """A blank git_sha means the message predates this feature (#801)."""
    return git_sha or "unknown"


def _prompt_artifact_lines(artifact: dict) -> list[str]:
    tool_schemas = json.dumps(
        artifact["tool_schemas"], indent=2, ensure_ascii=False
    )
    return [
        "## Prompt artifact",
        "",
        f"- ID: `{artifact['id']}`",
        f"- Content hash: `{artifact['content_hash']}`",
        "",
        "### System prompt",
        "",
        *_fenced_block(artifact["system_prompt"], language="text"),
        "",
        "### Tool schemas",
        "",
        *_fenced_block(tool_schemas, language="json"),
    ]


def _identity_prompt_lines(text: str) -> list[str]:
    """The per-identity part appended to the artifact's system prompt."""
    if not text:
        return [
            "### Identity prompt",
            "",
            "None: the prompt had no identity part from here on.",
        ]
    return [
        "### Identity prompt",
        "",
        *_fenced_block(text, language="text"),
    ]


def _fenced_block(content: str, *, language: str) -> list[str]:
    longest_run = max(
        (len(run) for run in re.findall(r"`+", content)), default=0
    )
    fence = "`" * max(3, longest_run + 1)
    return [f"{fence}{language}", content, fence]


def _message_lines(msg: dict) -> list[str]:
    data = msg["data"]
    role = data.get("role", "unknown")
    heading = role
    if role == "tool":
        heading = f"tool result: {data.get('name', 'unknown')}"
    elif role == "meta":
        heading = f"meta: {data.get('kind', 'unknown')}"
    flags = [flag for flag in ("hidden", "meta") if msg[flag]]
    if data.get("review_warning"):
        flags.append("unverified")
    if flags:
        heading += " [" + ", ".join(flags) + "]"
    lines = [f"## {heading} ({msg['created_at']})"]
    if data.get("content"):
        lines += ["", data["content"]]
    for call in data.get("tool_calls") or []:
        function = call.get("function", {})
        name = function.get("name", "unknown")
        lines += ["", f"Tool call: {name}({function.get('arguments', '')})"]
    if data.get("attachments"):
        lines += ["", f"Attachments: {', '.join(data['attachments'])}"]
    if role == "meta":
        lines += [
            "",
            f"(accounting only: {msg['num_tokens']} tokens, cost {msg['cost']})",
        ]
    return lines


def chat_thread_usage(*, thread: ChatThread) -> dict:
    """Total tokens and cost across all of a thread's messages (incl.
    hidden and meta)."""
    totals = chat_message_list(thread=thread).aggregate(
        total_tokens=Sum("num_tokens"), total_cost=Sum("cost")
    )
    return {
        "total_tokens": totals["total_tokens"] or 0,
        "total_cost": totals["total_cost"] or 0.0,
    }
