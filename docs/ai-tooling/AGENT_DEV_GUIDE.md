# Agent Developer Guide

The [agent loop](../../litigant_portal/agents/engine.py) calls the model,
runs tools and reviews answers. The [chat service](../../litigant_portal/app/services/chat.py)
prepares the agent, supplies conversation history and saves completed messages.
[Workers](../../litigant_portal/workers/README.md) run queued turns and deliver
the chat stream. Evaluations call the same service inline.

Everything domain-specific lives in an **agent**: a small bundle of config,
a state schema, a system-prompt function, and some tools (plus, optionally, the
frontend templates those tools render with). You build new behavior by
**configuring these ingredients**, not by editing the engine.

> **The division of labor:** the engine is the stage and the lighting rig; an
> agent is the script and the cast. You can write an entirely new play — new
> agent, new tools, new on-screen components — without ever touching the stage.

| The portal provides                          | An agent author provides                |
| -------------------------------------------- | --------------------------------------- |
| The streaming loop & tool-calling loop       | `completion_args` (the LLM config)      |
| Persisting messages & projecting history     | `state_schema` (a Pydantic model)       |
| SSE events (`content_delta`, `tool_call`, …) | `generate_system_prompt(thread_id)`     |
| Rendering tool templates → HTML              | `tools = [...]` (Tool subclasses)       |
| Reloading a thread for the frontend          | tool templates under `templates/tools/` |
| Calling the per-message lifecycle hook       | `prepare_thread(thread_id)` (optional)  |

Chat helpers: [`services/chat_engine.py`](../../litigant_portal/app/services/chat_engine.py) ·
Abstraction: [`agents/base.py`](../../litigant_portal/agents/base.py) ·
Active agent: [`agents/assistant.py`](../../litigant_portal/agents/assistant.py) ·
Tools: [`agents/tools/`](../../litigant_portal/agents/tools/) ·
Generic views: [`views/chat_engine.py`](../../litigant_portal/app/views/chat_engine.py) ·
Example surface: [`views/assistant.py`](../../litigant_portal/app/views/assistant.py)

---

## How the pieces flow

```mermaid
flowchart LR
  subgraph agent["Agent instance (your code)"]
    S["Thread state<br/>(state_schema)"]
    P["System prompt<br/>generate_system_prompt(thread)"]
    T["Tools<br/>Tool.__call__(thread)"]
  end

  S -->|"read in"| P
  P -->|"sent as the system message"| C["Conversation<br/>(user ⇄ assistant turns)"]
  C -->|"assistant decides to call"| T
  T -->|"result → next model turn"| C
  T -->|"mutate"| S
  T -. "refresh_system_prompt" .-> P
  S -->|"rendered live"| A["Artifact panel<br/>(right sidebar, page, …)"]
```

Read it as a loop:

1. **State feeds the system prompt.** `generate_system_prompt` reads the
   thread's state (and the user, and the conversation — all reachable from the
   thread) and produces the instructions the model sees.
2. **The system prompt frames the conversation.** It is prepended on every
   request and steers the back-and-forth with the user.
3. **The conversation produces tool calls.** When the model decides to act, the
   engine runs the matching tool.
4. **Tools feed back into state** (and return a result to the model, and render
   data to the browser). The next turn's system prompt sees the updated state —
   immediately, if the tool asks for it via `refresh_system_prompt`.
5. **State is rendered elsewhere too.** Because state is just JSON on the thread,
   the frontend can show it anywhere — e.g. the right-hand artifact sidebar.

---

## Optional answer review

Set **Judge model** in admin Settings to enable answer review. Leave it disabled to retain token streaming. The chat service reads `site_get().judge_model` when the turn starts. With review enabled, the engine buffers each generation, releases tool-bearing prose before dispatching tools and sends final candidates to `agents/judge.py`. The judge requests JSON in the prompt and validates the verdict with Pydantic.

Judge requests contain text only: the candidate answer, textual conversation and tool results, and saved state. Native image/file blocks from every turn are replaced with an exclusion marker; attachment bytes and native file references are never forwarded to the judge. The original conversation is unchanged. The judge cannot inspect excluded attachments; it can use attachment information already represented in the supplied text.

The `judging` SSE event uses the existing waiting indicator. A released final answer is stored before display. Rejected drafts are `meta=True` audit rows, excluded from subsequent conversation history; draft and findings remain in request-local history for up to two corrections. Judge completions have separate meta rows with verdicts, findings, and usage, available in the admin JSON export. Exhaustion releases the last draft; a judge call or parse failure also releases the answer. Both paths log a server warning and show a separate notice: "Warning: This answer could not be fully verified and may contain errors." The released message stores `review_warning: true`, carried through content events and reload items. Display and copying use the current template wording in the page's language, including for older messages that stored a warning string. Markdown exports mark the heading `[unverified]`; JSON exports preserve the stored metadata. The answer text and rejected audit drafts remain unchanged, and the warning metadata is excluded from model input. Database write failures use the existing error path and do not release the answer or notice.

With judging enabled, `heartbeat` events mark each generation's start and received provider progress, throttled to one progress event every 10 seconds. They clear the previous checking state and reset the browser's 60-second stall watchdog without appending messages or scrolling; `judging` restores the checking state and keeps that watchdog armed. Generations and judge calls use a 45-second provider timeout with no retries, not a total turn deadline. Generation failures use the guided fallback. Judge failures retain `error: "judge_failed"` and include `error_category` (`timeout`, `provider_error`, or `invalid_output`) in the admin JSON export. Verdict parsing accepts one surrounding bare or JSON code fence, including whitespace around the boundary fences, while retaining strict validation and the original audit content. Correction messages are labeled as internal review feedback.

Both the waiting copy and the warning copy for exhausted corrections or judge failures are provisional pending team agreement. Jessica's fail-open sign-off remains a team decision; do not enable judged chat for a pilot court before that sign-off. For the comparison, use the existing eval `current` system in separate runs with the Site judge setting off and on, keeping cases, references, and grading fixed. The eval config's `judge_model` selects the external grader, not this runtime judge.

Include the review coverage limit in Jessica's pilot review: prose accompanying a tool call, including `RecordFact` or `ReviewFacts`, is released without judge approval and may contain substantive answers. The judge reviews the final generation only. This is separate from releasing a final answer after a judge error; sign-off on fail-open should not imply acceptance of the coverage limit. The judged configuration also changes generation timeouts and retries, so the eval comparison measures both effects. Use the [eval handoff checklist](../../scripts/agent_eval/README.md#judged-chat-handoff) to present them separately. Per-network-operation timeouts do not guarantee a maximum server silence or total turn duration.

## Anatomy of an agent

An agent is a configuration object. It binds together five ingredients. The
[`Agent`](../../litigant_portal/agents/base.py) base class is deliberately tiny —
it holds config and a prompt method, and that's it. **Streaming and tool
execution are the engine's job, not the agent's.**

### 1. The LLM config — `completion_args`

A plain dict of litellm completion kwargs for tuning the call — `temperature`,
`max_tokens`, `reasoning_effort`, and so on.

```python
completion_args = {"max_tokens": 1000}
```

These are spread into `litellm.completion(...)`. **Don't put `model` here** — you'll get an error if you try.
The chat service resolves the site's assistant preference through `site_get_model_target`, returning a concrete route from the families curated in `agents/bedrock.py`. Setting `model` in `completion_args` raises. Queued turns use site defaults. Evaluations can pass a model string to `chat.run` for a strict override. The engine adds no default chat token limit, so an agent's explicit limit is preserved and an omitted limit uses provider behavior.

Unset assistant/fast roles use the first available Balanced/Economy model, currently GPT Terra/GPT Luna instead of the previous GPT Luna/Claude Haiku defaults. An unset assistant can fall back from Balanced to Economy; the fast role stays in Economy. Judging remains disabled until selected. Admin labels include the resolved release: family selections can advance when discovery refreshes and can differ across accounts. `AWS_REGION` is optional and defaults to `us-east-1`, while `BEDROCK_ALLOWED_GEOGRAPHY` is optional and defaults to `US`.

Attachment hydration respects the resolved chat target's capabilities. Unsupported native documents or images become stubs for `QueryDocument`, which prefers the selected assistant when capable and otherwise uses the first enabled capable model in Economy, Balanced, then Best order. The saved assistant selection is unchanged.

### 2. The state — `state_schema`

State is an **arbitrary object you define** with a Pydantic model. It is stored
as JSON on `ChatThread.state` and is the agent's memory across turns: an active
topic flow, a partially-filled intake form, a draft document, or flags,
whatever your agent needs.

```python
class LitigantAssistantState(AgentState):
    active_topic_flow: str | None = None
```

`AgentState` is just a `BaseModel` with `extra="allow"`. Validate the thread's
raw JSON into it with `LitigantAssistantState.model_validate(thread.state or {})`, mutate,
then `thread.state = state.model_dump()` and save.

### 3. The system prompt — `generate_system_prompt(thread_id)`

A method that builds the system prompt **on the fly** from a thread. It is given
the `thread_id`, loads the thread, and from there it can reach:

- **state** — `thread.state` (the agent's memory),
- **the user** — `thread.identity` (and anything attached to it),
- **the conversation** — `thread.messages`.

See `LitigantAssistant.generate_system_prompt` in
[`agents/assistant.py`](../../litigant_portal/agents/assistant.py) for the
shared court instructions. Per-person context belongs in the identity prompt
described below.

> The system prompt is **never stored** in message history. It is regenerated
> for every request (and again mid-turn whenever a tool sets
> `refresh_system_prompt=True`). This is what lets state changes show up in the
> model's instructions instantly.

### Optional identity prompt: `generate_identity_prompt`

`generate_system_prompt` is the **shared** prompt: the engine hashes it and
stores it in a `PromptArtifact` row that other threads and identities reuse,
so nothing about the person may go in it. Anything per-person (the litigant
assistant puts its stored-facts section here) comes from
`generate_identity_prompt`, which returns an `IdentityPrompt(text, values)` or
`None` (the default). The engine appends `text` to the shared prompt for the
model. It saves a snapshot with the assistant message, which is deleted
with the thread. If the prompt includes facts subject to privacy rules,
supply a `render_snapshot` callable. The engine calls it at each message
save. It uses the current variable privacy flags to mask private values in
`text` and omit them from `values`. Without a callable, the engine saves
the supplied `text` and `values`. Both prompt methods are regenerated
together on a refresh.

Use this signature for overrides, including those that do not use timing:

```python
from litigant_portal.agents.base import IdentityPrompt, TurnTimeContext


def generate_identity_prompt(
    self, *, thread_id, time_context: TurnTimeContext | None = None
) -> IdentityPrompt | None:
    return None
```

The engine always passes both `thread_id` and `time_context` as keyword arguments. An override that accepts only `thread_id` will fail. The optional default supports direct callers that do not supply timing.

`TurnTimeContext` is a frozen dataclass with these fields:

| Field                                 | Type                                    | Meaning                                                                                                                                                               |
| ------------------------------------- | --------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `current_time`                        | `datetime`                              | The current user message's timestamp, or the server time when an automatic opening starts, represented in UTC.                                                        |
| `elapsed_since_previous_user_message` | `timedelta \| None`                     | The UTC-calculated interval since the previous actual user message in this thread, excluding hidden and meta messages; `None` when there is no previous user message. |
| `client_timezone`                     | `ZoneInfo \| None`                      | The validated browser timezone for presentation, or `None` when unavailable. The litigant assistant explicitly identifies its UTC fallback in the internal context.   |
| `turn_kind`                           | `Literal["message", "start", "resume"]` | An ordinary message, a first opening, or a return to an existing conversation. Defaults to `"message"` for direct callers.                                            |
| `elapsed_since_last_message`          | `timedelta \| None`                     | Time since the latest earlier visible user or assistant message with content or attachments, excluding tool, hidden, and audit records.                               |

The engine creates fresh time context once per turn and passes the same object to every identity-prompt refresh during that turn. A tool's `refresh_system_prompt=True` refreshes facts and instructions without advancing the timestamp or elapsed interval. Keep this conversation-specific timing in the identity prompt, outside the shared `PromptArtifact`. The litigant assistant converts UTC to client-local time for presentation and keeps numeric offsets and conversion details internal. If the browser timezone is missing, empty, unknown, or malformed, chat continues with UTC. The fallback prompt instructs the assistant to append `(UTC)` when stating the current date or time from that context, without describing it as the user's local time.

The stream POST and `chat_stream` accept `intent="message"` (default) or `intent="open"`. Openings carry no message text or attachments. Entering chat or selecting New chat generates a brief greeting; returning to a conversation regenerates its current applicable facts and flow projection before replying. A supplied `?q=` message takes precedence. Repeated clicks on the selected conversation and browser-tab focus do not generate additional replies. Rejoining a running response reattaches its buffer; when another conversation is responding, only the latest selected opening waits for it to finish.

Opening turns execute no tools and persist only assistant output with its normal usage and privacy-filtered identity snapshot. The model receives a transient, labeled application event; it is never stored as a user's statement. Historical tool records become labeled text only in tools-disabled model requests, leaving the transcript intact. Assistant-first histories receive a transient application-event prefix for provider compatibility. Thread title generation waits for an actual user message. Failed openings use the existing fallback without automatic retries.

Manual QA: start a new chat and check for one short, open greeting; send a message and confirm the normal tool-enabled conversation works. Return to a flow-backed conversation after changing answers in the guided interface, checking that the next step reflects current progress. Repeat after a short gap, a longer gap, completed progress, and a retired flow; check that the tone is natural and the assistant neither repeats completed steps nor assumes an unavailable flow. Also switch conversations during a reply and verify only the final selection gets an opening. Automated tests mock model output; they do not establish greeting quality or legal accuracy.

For an unusable supplied timezone, the view passes `client_timezone_invalid=True` to `chat_stream`; its default is `False`. The engine adds the flag to the initial `thread` event only when true; normal events omit it. The flag stays outside the time context and saved conversation data. On receiving `True`, the browser calls `lpLogger` once with a fixed warning and continues the reply, even if the conversation is not currently displayed. The logger writes to the browser console and attempts a sanitized server report; the view does not also log the warning. No raw timezone or exception details are sent. Missing or empty metadata emits no warning. Reporting remains best effort, subject to connectivity and the browser logging endpoint's rate limit.

### Optional: the per-message hook — `prepare_thread(thread_id)`

The chat service calls `prepare_thread(thread_id=...)` **once per turn, including openings**,
before building the first prompt. A queued message is already stored at
that point. The default is a no-op. Override it to reconcile state
against the current world before the turn starts — e.g. the litigant
assistant clears its `active_topic_flow` when the flow it names has been
renamed, disabled, or deleted. This is the place for state writes with a
per-turn cadence: `generate_system_prompt` can run several times per turn
and should stay a pure read, while `prepare_thread` runs exactly once.

### 4. The tools — `tools = [...]`

Tools live **one per file** in the nested `agents/tools/` module; an agent
imports the ones it needs into its `tools` list. A tool is a Pydantic model
whose fields _are_ the input schema; it implements `__call__(thread_id)` and
returns a `ToolOutput`. Like the prompt generator, a tool gets the thread, so it
can **read and manipulate state**.

For example, [`LoadTopicFlow`](../../litigant_portal/agents/tools/load_topic_flow.py)
accepts a `topic_flow` path, validates that the flow exists, updates the
thread's `active_topic_flow`, and requests an identity-prompt refresh. The
refreshed context contains the flow's currently applicable guidance and
computed progress. The assistant's `history_for_model` hook replaces older
successful flow payloads in the outgoing request, preserving stored history.

The engine auto-generates the function schema from the model (`get_schema()`),
dispatches calls by class name, and runs the loop. You never write loop code.

#### The `ToolOutput` contract

Every tool returns a `ToolOutput` with three ingredients:

| Field                   | Goes to      | Purpose                                                                         |
| ----------------------- | ------------ | ------------------------------------------------------------------------------- |
| `result`                | the model    | The tool's answer, fed back as the tool message content.                        |
| `render_data`           | the frontend | Arbitrary JSON streamed for rendering (and persisted).                          |
| `refresh_system_prompt` | the engine   | If `True`, regenerate the system prompt before the next step (default `False`). |

```python
return ToolOutput(
    result=f"Loaded {self.topic_flow}.",
    render_data={"topic_flow": self.topic_flow},
)
```

#### Side effects: a tool suggests, a person confirms

The model can call a tool because of text it read in an upload, a document
reader answer, or any other tool result, not only because the user asked.
Prompt rules lower that risk; they do not remove it. So every tool must be
safe when the model was fooled:

- **A tool may save a suggestion; only a person confirms it.**
  [`RecordFact`](../../litigant_portal/agents/tools/record_fact.py) saves at
  once, without asking, but always as unreviewed. Only the user sets a fact
  reviewed, on the `facts/confirm/` page endpoint, and only reviewed facts
  prefill the docassemble interview.
- **Anything that leaves the thread stops at a suggestion.** A new tool that
  would send, file, share, delete, pay, or confirm must leave the final step
  to a person on a page endpoint. Enforce it in code, never in the prompt.
- **Mark upload content in tool results.** A tool that returns text taken
  from an upload wraps it with `user_upload_evidence_text` (or
  `user_upload_evidence_parts` for content parts), as `QueryDocument` does.
  See [Hidden instructions](UPLOAD_SYSTEM.md#6-hidden-instructions).

[`test_assistant_tools_cannot_confirm.py`](../../litigant_portal/app/tests/test_assistant_tools_cannot_confirm.py)
fails if any assistant tool can mark a fact reviewed. Extend it when a new
tool gets a side effect.

### 5. Tool rendering — default box, custom template, or nothing

A tool call or result shows in the conversation only when its tool gives it a
template. Two class attributes control it, `tool_call_template` and
`tool_result_template`:

| Value                        | Behavior                                                      |
| ---------------------------- | ------------------------------------------------------------- |
| `None` _(default)_ / `False` | Render **nothing**.                                           |
| `"tools/your_template.html"` | Render a **custom Django template** under `templates/tools/`. |

Raw args and result data are never shown to the user. A call to a tool name the
agent doesn't have renders nothing too.

The call template receives `{ args }` (the tool's inputs); the result template
receives `{ data }` (the tool's `render_data`). The engine renders them to HTML
server-side and ships the HTML in the SSE event, so a custom template is just
ordinary Django + cotton.

> The **call** card is transient — the frontend shows it only while that tool is
> the last thing on screen (perfect for a "working…" spinner). The **result**
> card persists.

Cards show in the order their tools ran, so a tool's card lands above the reply
the model writes after it. For a card the person acts on (a review step, a next
action), set `render_after_reply = True`: the chat keeps it below the rest of
that turn, both while streaming and on reload. `ReviewFacts` is the example.

---

## Registering an agent: thread types and view surfaces

Import the agent directly from its module, then give it a **surface**: a thin view module that binds the generic chat views to this agent. Keep concrete agents out of `agents/__init__.py` so standalone tools can import the shared Bedrock catalog without Django.

Two pieces make this work:

- **`thread_type`** — a string column on `ChatThread` (indexed, e.g.
  `"user_chat"`). Every thread query in the engine — list, get, stream,
  delete — is scoped by it, so each surface sees only its own threads.
- **Generic views** — [`views/chat_engine.py`](../../litigant_portal/app/views/chat_engine.py)
  provides `stream`, `thread_list`, `message_list`, `thread_usage`, and
  `thread_delete` as abstract views. Each takes the surface's bindings as
  keyword args: `agent_class` and `thread_type`. Streaming resolves the
  site's model preference in the service.

A surface module fills in those blanks and adds the HTTP concerns (method
decorators, rate limits) plus any surface-specific endpoints.
[`views/assistant.py`](../../litigant_portal/app/views/assistant.py) is the live
example — it binds `LitigantAssistant` and adds the upload endpoints:

```python
# litigant_portal/app/views/assistant.py
from litigant_portal.agents.assistant import LitigantAssistant
from litigant_portal.app.models.chat_engine import USER_CHAT_THREAD_TYPE


@require_POST
@ratelimit(key="ip", rate="20/m", method="POST", block=True)
def stream(request: HttpRequest):
    return chat_engine.stream(
        request,
        agent_class=LitigantAssistant,
        thread_type=USER_CHAT_THREAD_TYPE,
    )


@require_GET
@ratelimit(key="ip", rate="60/m", method="GET", block=True)
def thread_list(request: HttpRequest) -> JsonResponse:
    return chat_engine.thread_list(request, thread_type=USER_CHAT_THREAD_TYPE)
```

Mount the surface under its own URL namespace in `urls.py`:

```python
path(
    "api/agents/assistant/",
    include(
        (assistant_patterns, "litigant_portal.app"), namespace="assistant"
    ),
)
```

So a new agent surface is one view module of thin wrappers plus one URL
include — no engine or generic-view edits.

---

## What the engine does with all this (for reference)

You won't edit this, but it helps to know the contract.

- **Per step** it builds `[system prompt] + history`, streams the model's
  content, accumulates any tool calls, persists the assistant message, runs each
  tool, persists each tool result, and repeats until the model stops calling
  tools (bounded by `MAX_STEPS`).
- **It streams SSE events** the frontend already knows how to render:
  `thread`, `content_delta`, `tool_call`, `tool_response`, `state`, `done`,
  `error`. The `tool_call`/`tool_response` events carry a render directive —
  `render_mode` (`default` | `custom` | `skip`) plus `render_html` for custom
  templates — so **new tools render with zero new frontend code**.
- **State is pushed to the browser** via the `state` event after any step that
  ran tools, and returned on reload — which is how the artifact sidebar stays in
  sync.
- **A saved fact is announced** with a `briefcase_changed` event, emitted after
  `state` whenever a tool in that step set `refresh_system_prompt`. The chat
  page re-fetches the briefcase panel on it, so a stored answer shows up while
  the reply is still streaming.

### One canonical store, two projections

Messages are stored once, as a **superset** of the litellm message (a tool
message keeps a `data` field for `render_data` alongside the API fields). The
engine then derives two views explicitly:

- **`_to_llm_message`** — whitelists only API-valid keys, so frontend-only
  fields can never leak into the completion request.
- **`chat_thread_render_items`** — pairs each assistant tool call with its
  result by `tool_call_id` and re-renders the templates, so a **reloaded**
  thread looks identical to a freshly streamed one.

---

## Conversation history: hidden, meta & compaction messages

Message capabilities that extend the history model without changing how agents
are authored. All are engine behavior driven by per-message flags — agents and
tools opt in, the engine does the rest.

Messages are stored once; the `chat_message_list` selector carves out each
projection with two flags (`exclude_hidden`, `exclude_meta`):

| Projection              | Call                                        | Used for                                     |
| ----------------------- | ------------------------------------------- | -------------------------------------------- |
| Accounting (everything) | `chat_message_list(thread=…)`               | `chat_thread_usage` token/cost totals        |
| LLM history             | `…(exclude_meta=True)`                      | what `chat_stream` feeds to litellm          |
| Render view             | `…(exclude_hidden=True, exclude_meta=True)` | `chat_thread_render_items`, sidebar snippets |

### Hidden messages

A **hidden message** lives in the history the model sees but is **never returned
to the frontend**. It's the `hidden` boolean on `ChatMessage`: the model reads
it like any other turn, but it gets no bubble, no card, and never seeds a
sidebar snippet.

### Meta messages

A **meta message** (`meta` boolean, `role: "meta"` data) is an accounting-only
record — it reaches neither the model nor the frontend, but its `num_tokens`
and `cost` count in `chat_thread_usage`. The engine uses one to book the cost
of the thread-title completion (`kind: "thread_description"`).

**Injecting one** — `chat_message_inject_meta` (in `services/chat_engine.py`),
mirroring `chat_message_inject_hidden`. Use it for any side completion whose
spend should show up in usage:

```python
from litigant_portal.app.services.chat_engine import chat_message_inject_meta

chat_message_inject_meta(
    thread_id=thread_id,
    kind="my_side_completion",
    model=model,
    num_tokens=response.usage.total_tokens,
    cost=litellm.completion_cost(completion_response=response),
)
```

Like hidden injection, it never bumps the thread's `updated_at`.

Use it for context the model should have but the user shouldn't see as a chat
turn: injected retrieval results, scaffolding/setup instructions, a note a tool
records for later reasoning, or developer guidance mid-conversation.

**Injecting one** — `chat_message_inject_hidden` (in `services/chat_engine.py`):

```python
from litigant_portal.app.services.chat_engine import chat_message_inject_hidden

chat_message_inject_hidden(
    thread_id=thread_id,
    content="<retrieved statute text the model should ground on>",
    model=model,
    role="user",  # default; "assistant" / "system" also valid
)
```

It takes the `model` (to count tokens, like every message) and is keyed by
`thread_id`. The message is stored with `hidden=True` and deliberately does
**not** bump the thread's `updated_at` — injecting context never reorders the
sidebar or changes the snippet.

### Compaction messages _(designed; not yet implemented)_

A **compaction message** is an engine-generated summary that lets a thread grow
indefinitely while keeping per-request token cost bounded. It would be flagged
`is_compacted=True`, with content that condenses everything before it.

- When a thread crosses a **token threshold**, the engine would generate a
  summary of the conversation so far and store it as a compaction message.
- On history retrieval **for the model**, it would read **only from the most
  recent compaction message onward** — the summary standing in for all prior
  turns. Older messages stay in the database but cost nothing per request.
- The **frontend would still show the full history** (with a subtle "summarized
  earlier" divider), so the user experiences one continuous, effectively
  infinite chat.

Like hidden messages, this keeps the LLM view lean and intentional while the
render view stays complete — the same "one store, two projections" principle the
engine already uses for tool data and hidden messages.

---

## TL;DR for building a new agent

1. Create `agents/<your_agent>.py`.
2. Define a `state_schema` (subclass `AgentState`).
3. Write `generate_system_prompt(thread_id)` — read state/user/conversation off
   the thread.
4. Write one `Tool` subclass per action, one file each under `agents/tools/`;
   return `ToolOutput(result, render_data, refresh_system_prompt)`; mutate
   state through the thread.
5. (Optional) Add `templates/tools/*.html` for custom call/result cards;
   without them the tool runs with nothing shown.
6. Subclass `Agent`, set `completion_args`, `state_schema`, and `tools`
   (each imported by its module path under `tools/`); export the agent from
   `agents/__init__.py`.
7. Give it a surface: a view module that binds the generic `views/chat_engine.py`
   views with your `agent_class` and a unique `thread_type` (see
   `views/assistant.py`), mounted under `api/agents/<name>/` in `urls.py`.

No engine edits. No frontend edits (unless you _want_ custom cards). That's the
point.
