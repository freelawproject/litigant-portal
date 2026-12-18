# Chat workers

One `ChatTurn` records a submission in Postgres. One `ChatFlow` lives in the worker process while that turn runs. The chat stream carries visible text to the browser.

## Module boundaries

Views call the [chat service](../app/services/chat.py) to submit a message, check status, stop a turn or list outstanding turns. The service validates input, checks conversation and upload ownership, and saves the input and turn. It calls `workers.services.enqueue` inside that same transaction. Only the turn ID goes on the queue.

| Module        | Responsibility                                                          |
| ------------- | ----------------------------------------------------------------------- |
| `types.py`    | Turn intents and statuses, chat events and the in-memory `ChatFlow`.    |
| `models.py`   | Turn order, submission identity, execution status and worker route.     |
| `services.py` | Enqueue work, look up status and outstanding turns, and request Stop.   |
| `tasks.py`    | Claim a turn, run it, save its status and release its route.            |
| `runtime.py`  | Run the worker and keep a process-local registry of active flows.       |
| `sockets.py`  | Route `/ws/chat/{turn_id}` to the owning worker and attach the browser. |

Access follows `ChatThread.identity` when an anonymous visitor signs in and merges their answers. The [state module](../state/README.md) owns case facts and projection.

## Running a worker

After `manage migrate`, the `web-dev` and `web-prod` entry points run Uvicorn and `manage chat_worker` as siblings. The separate commands are `web-only` and `manage chat_worker --concurrency 2`. Two slots let us observe two simultaneous turns and a third queued turn. The worker loads changes on restart.

After a worker claims a turn, the chat service builds the assistant, resolves its model and loads the conversation through that turn. The [agent loop](../agents/engine.py) reads LiteLLM events, requests tools and runs any configured review. The service saves completed messages, tool results and review records. The worker sends visible events to the attached browser.

Queued turns enter through `chat.run_turn`. Evaluations and the existing browser view call `chat.run` inline. They share the same agent loop. The browser still uses the SSE endpoint until the cutover.

## Turn API

Under `/api/agents/assistant/`, use the same session for HTTP and WebSockets. Both POSTs require CSRF protection.

- `POST turns/` accepts a `submission_id` UUID and the chat form fields. Send `message`, `attachment_ids` or both. Use `intent=open` with neither for an opening. Omit `thread_id` to start a conversation. A 202 response includes the turn ID, thread ID, sequence, intent and status. Reusing a submission ID with different input returns 409.
- `GET turns/{turn_id}/` reads the current status. `GET threads/{thread_id}/` includes `outstanding_turns` in conversation order.
- `POST turns/{turn_id}/stop/` cancels queued work or signals running work. Repeating Stop returns the current status.

Open `/ws/chat/{turn_id}` for the chat stream. While a turn is queued, the proxy rechecks access and the route with a delay that grows from 100 ms to one second. The worker waits up to two seconds for the browser to attach. After that, the turn can finish without a browser. Sending `stop` before attachment cancels through the queue. After attachment it signals that turn's flow directly.

The local proxy connects to `~/.lp-chat/{worker_id}.sock`. For a remote turn, it signs the worker ID for that turn and destination, then forwards once to the owning replica on port 8000. Replicas need routable private IPv4 addresses and a shared Django signing key. The prototype uses plain WebSockets on the private network. The signed header authenticates the hop but does not encrypt the chat stream.

## Turn lifecycle

Save the input, turn and queue job in one transaction. A retry uses the original submitter and submission ID, even when the first request created the conversation. An opening has no user message.

Assign the sequence under the conversation lock. If B arrives while A runs, the input for B can be saved before the reply to A. Read messages in turn order, then by creation time within each turn. Include earlier history and the current turn only when building model context. Existing messages without a turn keep their original order.

Several turns can be queued in one conversation. Only one can be running or stopping. A queued turn can stop immediately. The worker checks Stop between model reads and tool calls. It saves visible partial text and discards any draft awaiting review.

The event loop owns the socket and draft. A disconnect detaches the browser. The worker commits the final reply and status together before sending `done`. If the write fails, the browser receives an error. Reconnect reads saved messages, turn status and current case facts.

Every 30 seconds each worker checks Procrastinate for jobs whose worker stopped sending heartbeats. Recovery keeps committed replies and marks unfinished turns interrupted before releasing the next job in the conversation. It never repeats inference or tools. Incomplete tool requests stay in the audit export. Only calls with results appear in subsequent prompts and the conversation view.
