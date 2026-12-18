# Chat workers

One `ChatTurn` records a submission in Postgres. One `ChatFlow` lives in the worker process while that turn runs. The chat stream carries visible text to the browser.

## Planned module boundaries

| Module         | Responsibility                                                          |
| -------------- | ----------------------------------------------------------------------- |
| `types.py`     | Turn intents and statuses, chat events and the in-memory `ChatFlow`.    |
| `models.py`    | Turn order, submission identity, execution status and worker route.     |
| `services.py`  | Submit a turn, request Stop and commit status changes.                  |
| `selectors.py` | Look up turns and their routes within the authorized conversation.      |
| `tasks.py`     | Accept a turn ID from Procrastinate and run the chat engine.            |
| `runtime.py`   | Run the worker and keep a process-local registry of active flows.       |
| `sockets.py`   | Route `/ws/chat/{turn_id}` to the owning worker and attach the browser. |

The application validates requests and authorizes access through `ChatThread.identity`. The [state module](../state/README.md) owns case facts and projection.

## Turn lifecycle

Save the input, turn and queue job in one transaction. A retry uses the original submitter and submission ID, even when the first request created the conversation. An opening has no user message.

Assign the sequence under the conversation lock. If B arrives while A runs, the input for B can be saved before the reply to A. Read messages in turn order, then by creation time within each turn. Include earlier history and the current turn only when building model context. Existing messages without a turn keep their original order.

Several turns can be queued in one conversation. Only one can be running or stopping. A queued turn can stop immediately. A running turn can complete, fail, or enter stopping while the worker saves the visible partial reply. Losing the worker interrupts unfinished work.

The event loop owns the socket and draft. A disconnect detaches the browser. Explicit Stop signals the worker thread. Commit the final reply and status before sending `done`. Release the route and flow on every exit. Reconnect reads saved messages, turn status and current case facts without replaying the chat stream or repeating tools.
