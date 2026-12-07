# State reduction and projection

`state/` gives chat, guided pages, review, and document prefill one set of decisions about a person's case. Facts and viewing history are stored; applicability, progress, forms, and deadlines are computed. Adding a court flow changes its authored rules; adding a consumer reuses the projection. A future model backend can implement these same boundaries.

## Ownership

| Module                        | Responsibility                                                                      |
| ----------------------------- | ----------------------------------------------------------------------------------- |
| `models.py`                   | Fact, flow, form, and viewing models; retains Django's `app` label and table names. |
| `types.py`, `rules.py`        | Validated snapshots, actions, conditions, and value rules.                          |
| `reducer.py`, `projector.py`  | Pure state transitions and computed guidance.                                       |
| `selectors.py`, `services.py` | Database reads, adapters, locked writes, and identity-state merge/reset.            |
| `docassemble.py`              | Session client, explicit prefill mapping, and lifecycle placeholder.                |
| `navigator.py`                | Optional System One reducer/projector placeholders.                                 |

HTTP, templates, formatting, and account lifecycle orchestration stay in `app/`. State types describe function inputs and results; Django models store durable records.

## Writes

`reduce(current_state, action)` returns an independent snapshot without database access, clock reads, or input mutation:

- `SetFactsActionType`: human or assistant saves/clears supplied facts. Changed assistant values require review; human saves confirm them.
- `ConfirmFactsActionType`: human-only confirmation of nonempty values last changed no later than the card's `as_of`.
- `MarkViewedActionType`: human-only recording of a component signature within one flow.

Unchanged values retain timestamps, existing evidence, and confirmation; they can gain missing evidence or human confirmation. Clearing removes evidence. Viewing never confirms facts.

Services lock the identity, read a snapshot, validate the action, reduce, and persist changed fields. Django supplies persisted timestamps. Confirmation reprojects under that lock using the card's flow. Identity merge preserves existing target answers and views; reset clears them.

## Reads

`project(state, court_rules, time_context, limit=1)` takes a flow-scoped snapshot, authored rules, and explicit local date. It returns applicable components and questions, missing/unconfirmed answers, forms, deadlines, and the next N unfinished components in authored order. Python candidates have no fit score.

Admin Settings stores separate `Site.chat_projection_limit` and `Site.guided_projection_limit` values, both defaulting to 1. Chat uses its limit for next-step candidates; the guided entry page displays up to its limit of unfinished sections. Each section saves separately. Save and Continue keep the grouped page filled with the earliest unfinished sections; an unsuccessful submission keeps its section visible for review. Explicit section links still show one section. These count components, not individual questions. The application passes the setting into `flow_state`; `FlowStateType.projection_limit` preserves it when state writes or privacy filtering rebuild the projection. The pure projector does not read site settings. Changes take effect on the next request and survive corpus sync and restarts.

With JavaScript, grouped section actions refresh the server-rendered guide while keeping unsaved edits in other applicable sections. Drafts live only in the open page's memory, including private entries, and retain their original signature and timestamp so newer answers and changed questions still trigger review. Saving or skipping a section uses the server response for that section; individual confirmation uses the server result for that field and preserves sibling drafts. Leaving or reloading the page clears drafts. Without JavaScript, each action still returns the correct group, but typing in other sections is lost on navigation.

`applicable_facts` lists all applicable stored facts for chat, including those outside the flow's questions; `answered` is the question subset used by guided pages, review, and prefill. Both respect variable and group conditions. Corpus validation permits each variable on only one question group per flow.

Question groups have authored IDs that stay fixed when their title or position changes. Frozen `legacy_anchor` aliases preserve the numeric links published on `main`. Group IDs and aliases share the flow namespace with other sources; section IDs cannot use block names or the legacy `interview-N` namespace. Earlier branch viewing keys are not converted, so those groups need review again without changing stored answers.

Required answers need human confirmation. Optional questions can be skipped. Information and output components finish when their content signature is viewed. Changed guidance, questions, forms, or deadline dates invalidate that signature. The relative `is_past` flag is excluded: crossing midnight does not invalidate a viewed calendar or its Continue action. Empty question groups and outputs are omitted; an available interview keeps its packet visible.

Conditions use `{variable, value}`, optional `operator`, and nested `all`, `any`, or `not`. Variables retain `asked_when`; components use `when`; checkbox mappings retain `checked_when`. Missing or cleared prerequisites stay unknown under negation. Hidden answers retain values, evidence, review, and timestamps for later restoration.

Guided views parse form input and call `topic_flow_submit`. That service checks applicability, signatures, and permission to continue under the identity lock, saves valid answers alongside errors, and records only the content the person saw. It returns the updated projection and next section selected by `flow_next_component`; the view renders or redirects without deciding progress. Confirmed answers count toward completion across chat and guided pages. Chat refreshes its projection each turn and after relevant tools, with a fixed turn date. Stored prompt snapshots reproject public facts to omit private-dependent guidance and dates; shared prompt artifacts contain no identity projection.

Save forms include an aware `as_of` timestamp and per-field timestamps. Restored drafts retain their own timestamps; confirming a field refreshes only its timestamp. Under the same identity lock, `topic_flow_submit` skips answers written after that timestamp, preserves their review status and evidence, and saves other valid fields. Its result identifies saved and conflicting fields and supplies a fresh timestamp captured before releasing the lock. Conflicts keep the person on the section without acknowledging it; the newer saved answers replace the older submitted entries. A stale content signature prevents all writes and re-renders the current questions with unsaved entries, including private drafts, while still preferring newer saved answers. Saved private inputs stay inside closed native disclosures until the eye control reveals them. Hide closes the disclosure without saving or discarding edits. Section Save submits and confirms their values even while masked. Erasing a revealed input clears its stored answer, including required answers, which then leave the section incomplete. The `confirm_field` action saves only its named field without marking the section viewed or advancing navigation. With JavaScript, a successful field save shows a green check for two seconds before masking again. Without JavaScript, the disclosure and POST remain functional without timed feedback.

Guided entry pages render the next unfinished section without redirecting. A page-specific script translates older fragment-only links into `?component=section#section`; explicit component links and the section menu work without JavaScript. Known but hidden sections redirect to the first unfinished section, or the finished guide when there are none. Unknown sections remain 404. Submissions to hidden sections save nothing and explain that the section no longer applies; grouped submissions return to the grouped guide, while explicit section submissions redirect to the next unfinished section or the finished guide.

## Integration and verification

Views require sign-in for the briefcase and Docassemble prefill; guest answering and confirmation remain available. Docassemble receives explicitly mapped, applicable, reviewed answers with values unchanged. HTTP fallback handling stays in the view. `request_interview` is an unused lifecycle no-op. `navigator.reduce/project` also return `None` and are unwired; Python remains active.

`0038_state` follows `0037` and preserves stored answers and identities. Deployment runs migration followed by `sync_corpus --strict` from the same revision to restore authored conditions and populate question-group keys. Rollback also requires corpus resync from the matching older revision: reversing `0038` restores the old columns, including `on_page=False`, without reconstructing their authored values. Old guided pages remain hidden until that resync. A database reset is not part of either procedure.

This branch still uses one `0038`; a development checkout that applied an earlier version needs manual schema reconciliation before running this revision. Earlier positional viewing history is not automatically migrated.

Run `make test` with the local stack running. The [evaluation tests](../app/tests/test_agent_eval_runtime.py) and [interview-mapping checks](../app/tests/test_corpus_interview_mapping.py) also need a full checkout outside Docker. Automated tests use no live models. The walkthrough records browser and live Docassemble verification separately.
