# Chat workers

One `ChatTurn` records a submission in Postgres. One `ChatFlow` lives in the worker process while that turn runs. The chat stream carries visible text to the browser.

## Module boundaries

Views call the [chat service](../app/services/chat.py) to submit a message, check status, stop a turn or list outstanding turns. The service imports the [worker interface](interface.py) with `from litigant_portal.workers import interface as workers`. It validates input, checks ownership and calls `workers.chat_turn_enqueue` in the same transaction that saves the input and turn. Only the turn ID goes on the queue.

| Module         | Responsibility                                                          |
| -------------- | ----------------------------------------------------------------------- |
| `interface.py` | Expose the chat operations, errors and types used by callers.           |
| `types.py`     | Turn intents and statuses, chat events and the in-memory `ChatFlow`.    |
| `models.py`    | Turn order, submission identity, execution status and worker route.     |
| `selectors.py` | Look up a turn by owner and list unfinished turns in order.             |
| `services.py`  | Enqueue a turn or request Stop.                                         |
| `tasks.py`     | Claim a turn, run it, save its status and release its route.            |
| `runtime.py`   | Manage chat threads, active flows and the private WebSocket listener.   |
| `scaling.py`   | Run Procrastinate and start or retire workers in this replica.          |
| `sockets.py`   | Route `/ws/chat/{turn_id}` to the owning worker and attach the browser. |

Access follows `ChatThread.identity` when an anonymous visitor signs in and merges their answers. The [state module](../state/README.md) owns case facts and projection.

## Running a worker

After `manage migrate`, the `web-dev` and `web-prod` entry points start Uvicorn and `manage chat_worker` as siblings. To run them separately, use `web-only` and `manage chat_worker`. Restart the worker to load changes.

Each replica keeps one worker process and one chat thread ready. Overlapping turns get extra threads that exit when their turns finish. Each process has its own private WebSocket listener. Each turn gets a fresh `ChatFlow` and browser connection.

When all local slots are busy, the warm process checks for runnable chats immediately and every 250 ms while another process is allowed. A follow-up waiting on the current conversation cannot trigger scale-up. An independent chat can. Extra processes claim jobs from the same PostgreSQL queue. After the idle interval they stop taking jobs, finish any turn claimed in the meantime and exit.

| Environment variable        | Command option    | Default | Scope                                                     |
| --------------------------- | ----------------- | ------: | --------------------------------------------------------- |
| `CHAT_WORKER_MAX_THREADS`   | `--concurrency`   |      24 | Simultaneous turns per process, including the warm thread |
| `CHAT_WORKER_MAX_PROCESSES` | `--max-processes` |       2 | Processes per replica, including the warm process         |
| `CHAT_WORKER_IDLE_SECONDS`  | `--idle-seconds`  |      30 | Idle time before retiring an extra process                |

Use positive integers. Command options override the environment. Set `CHAT_WORKER_MAX_PROCESSES=1` to keep thread scaling within a single process. At capacity, additional turns stay queued.

After a worker claims a turn, the chat service builds the assistant, resolves its model and loads the conversation through that turn. The [agent loop](../agents/engine.py) reads LiteLLM events, requests tools and runs any configured review. The service saves completed messages, tool results and review records. The worker sends visible events to the attached browser.

The browser submits a turn and the worker calls `chat.run_turn`. Evaluations call `chat.run` inline with the same agent loop.

## Database connections

Chat workers use connections outside the web pool. With the locked dependencies, each worker uses four Procrastinate pool connections and one listener. Allow one more connection per busy chat thread and one per replica for recovery. Threads release idle database connections before inference.

At the defaults, budget `2 × (4 + 1 + 24) + 1 = 59` chat connections per replica. One Uvicorn process with the default pool adds 12, bringing the estimate to 71. Check the court’s actual connection limit and peak replica count before rollout.

## Coordinated rollout

Apply migrations before starting the new version. Switch the web replicas, workers and browser assets together. The old `stream/` endpoint has been removed. A page loaded before the switch needs a refresh, and an older replica cannot handle the new browser's turn or WebSocket requests. The public proxy must forward WebSocket upgrades on `/ws/chat/` with the original host, scheme, origin and session cookie.

## Turn API

Under `/api/agents/assistant/`, use the same session for HTTP and WebSockets. Both POSTs require CSRF protection.

- `POST turns/` accepts a `submission_id` UUID and the chat form fields. Send `message`, `attachment_ids` or both. Use `intent=open` with neither for an opening. Omit `thread_id` to start a conversation. A 202 response includes the turn ID, thread ID, sequence, intent and status. Reusing a submission ID with different input returns 409.
- `GET turns/{turn_id}/` reads the current status. `GET threads/{thread_id}/` includes `outstanding_turns` in conversation order.
- `POST turns/{turn_id}/stop/` cancels queued work or signals running work. Repeating Stop returns the current status.

Open `/ws/chat/{turn_id}` for the chat stream. While a turn is queued, the proxy rechecks access and the route with a delay that grows from 100 ms to one second. The worker waits up to two seconds for the browser to attach. After that, the turn can finish without a browser. Sending `stop` before attachment cancels through the queue. After attachment it signals that turn's flow directly.

The local proxy connects to `~/.lp-chat/{worker_id}.sock`. For a remote turn, it signs the worker ID for that turn and destination, then forwards once to the owning replica on port 8000. Replicas need routable private IPv4 addresses and a shared Django signing key. The proxy uses plain WebSockets on the private network. The signed header authenticates the hop but does not encrypt the chat stream.

The submitting tab opens one socket. Reloading or losing the socket leaves the job running. The browser uses the thread and turn IDs in the current history entry to restore the conversation, checks outstanding work with the status endpoint and loads the saved messages on completion. Stop uses the socket when connected and the HTTP endpoint otherwise.

## Turn lifecycle

Save the input, turn and queue job in one transaction. A retry looks for the submission ID in the current owner's chats, even when the first request created the conversation. This still works after a visitor signs in and chooses Keep. If two turns match after a merge, the server returns 409. An opening has no user message.

Assign the sequence under the conversation lock. If B arrives while A runs, the input for B can be saved before the reply to A. Read messages in turn order, then by creation time within each turn. Include earlier history and the current turn only when building model context. Existing messages without a turn keep their original order.

Several turns can be queued in one conversation. Only one can be running or stopping. A queued turn can stop immediately. The worker checks Stop between model reads and tool calls. It saves visible partial text and discards any draft awaiting review.

The event loop owns the socket and draft. A disconnect detaches the browser. The worker commits the final reply and status together before sending `done`. If the write fails, the browser receives an error. Reconnect reads saved messages, turn status and current case facts.

Every 30 seconds the warm process in each replica checks Procrastinate for jobs whose worker stopped sending heartbeats. This interval is independent of the idle timeout. Recovery keeps committed replies and marks unfinished turns interrupted before releasing the next job in the conversation. It never repeats inference or tools. Incomplete tool requests stay in the audit export. Only calls with results appear in subsequent prompts and the conversation view.
