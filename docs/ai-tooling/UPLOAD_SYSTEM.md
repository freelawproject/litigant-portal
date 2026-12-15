# Attachment System

How user-uploaded files flow into the chat engine: uploaded once, attached to
messages by id, inlined into the LLM request while small and recent, and read
through a subagent tool otherwise.

Code: [`services/upload.py`](../../litigant_portal/app/services/upload.py)
(upload lifecycle + LLM hydration) ·
[`agents/tools/query_document.py`](../../litigant_portal/agents/tools/query_document.py)
(reader subagent)

## 1. Supported types & upload

- **Allowed types** (`ALLOWED_UPLOAD_TYPES`): pdf, doc/docx, xls/xlsx, txt,
  md, csv, rtf, png, jpg/jpeg, gif, webp. The **file extension is the source
  of truth** for the stored content type — client-sent MIME types are
  unreliable. The content must match it (`_content_matches`): binary types
  by their leading bytes, docx/xlsx by the package parts and the `word/` or
  `xl/` folder inside the ZIP, and text types must be UTF-8 with no NUL
  byte. Max size **20 MB**.
- **Endpoints**: `api/agents/assistant/uploads/` (list / create / delete),
  backed by `user_upload_create` / `user_upload_delete`.
- **Storage**: a `UserUpload` row owned by a `UserIdentity`, with the file at
  `uploads/<uuid>/<filename>` in default storage (S3 in deployment). Uploads
  are identity-scoped everywhere — every lookup filters by owner.
- **Metadata at upload**: `_content_metadata` computes `pages` (PDFs) and
  `text_chars` (text-family files) once, so later small/large decisions don't
  re-parse the file. Rows from before this existed are backfilled lazily
  (`_ensure_metadata`).
- Messages store only **attachment ids**: `chat_stream` saves
  `attachments: [upload_id, ...]` on the user message; content is hydrated
  fresh on every request.

## 2. Small vs. large

`_is_small` classifies each attachment by its filetype's own criteria:

| Check              | Limit                                 |
| ------------------ | ------------------------------------- |
| Any file           | ≤ 4 MB (`INLINE_MAX_BYTES`)           |
| PDF                | ≤ 20 pages (`INLINE_MAX_PAGES`)       |
| Text / docx / xlsx | ≤ 40k chars (`INLINE_MAX_TEXT_CHARS`) |
| Image              | byte cap only                         |

Small files attach inline; large files ride as a stub pointing at the
`query_document` tool. Content is never silently truncated — a file is either
fully inline or fully behind the tool.

## 3. Inlining small files

`user_upload_llm_parts` maps each user message that carries attachments to
litellm content parts (`user_upload_content_part`):

- **Images** → `image_url` data URLs.
- **PDFs and office files** → native Bedrock document blocks
  (`BEDROCK_DOC_TYPES`) as `file` parts. Bedrock parses the document itself —
  hydration never extracts text from them. (`_extract_text` — mammoth for
  docx, openpyxl for xlsx — otherwise survives only to compute `text_chars`
  metadata and the reader token gate.)
- **Text files** (`TEXT_TYPES`) → one labeled text part (`_text_part`:
  name + upload_id header, then the decoded content). They can't ride as
  document blocks: models misattribute text/\* `file_data` content to the
  user's own typing and deny an attachment exists — both inline and through
  `query_document`.
- File bytes are read once per stream request via a request-lifetime cache.
- A user message sent with files and no text keeps its empty `content` in
  the database; hydration puts `FILES_ONLY_NOTE` in its place as the first
  text part, since the model needs a non-blank text block.

Each inlined part sits between evidence markers (see
[Hidden instructions](#6-hidden-instructions)). Inlining is subject to
**per-request budgets**: 4 documents, 8 images, 16 MB total bytes.

## 4. Large files: the reader subagent

The `QueryDocument` tool (`upload_id` + `request`) hands the _whole document_
to a reader model in one call:

- Loads the upload (identity-checked via the thread), then gates on
  **reader limits**: 100 PDF pages, ~150k text tokens (counted with
  tiktoken `o200k_base` as an approximation). Past those it returns a
  too-large error rather than cropping.
- Builds the same `user_upload_content_part` the inline path uses, and makes
  a one-shot litellm call: a document-analyzer system prompt plus
  `Request: <request>` and the file itself between evidence markers.
- Returns the reader's answer as the tool result, wrapped in the same markers
  (cost tracked), with call / result cards rendered from `render_data`, which
  keeps the unwrapped answer.

The main agent's prompt tells it: a `[Attached file ...]` note means the file
is available but not shown — query it, never guess its contents.

## 5. Aging out

Inline budgets are spent **newest-message-first**: `user_upload_llm_parts`
walks the history in reverse, so the most recent attachments claim the budget
and older ones degrade to stubs.

Every non-inlined attachment becomes a text stub (`_attachment_stub`) naming
the file, type, size, and `upload_id`, plus the reason:

- **Aged out** — "attached earlier and no longer inlined; use the
  query_document tool to re-read it."
- **Too large** — "too large to include inline; use the query_document tool."
- **Unreadable type** — "this file type can't be read by the assistant"
  (rtf is the only allowed type without a native document block).
- **Deleted** — "no longer available."

So a thread can accumulate any number of attachments: recent ones are in
context verbatim, and everything else remains reachable on demand through
`query_document`.

## 6. Hidden instructions

A file can hide text addressed to AI tools: white text, a tiny font, a line
buried in a long packet. Litigants upload papers written by the other side, so
every place where upload content reaches a model marks it as evidence:

- **Inline parts** (`user_upload_llm_parts`): each file, image, or text part
  sits between `<document-UPLOAD_ID name="...">` and `</document-UPLOAD_ID>`
  text parts (`user_upload_evidence_parts`).
- **The reader request** (`QueryDocument.ask`): the file sits between the same
  markers.
- **The reader answer** (`QueryDocument` result): wrapped in the same markers
  (`user_upload_evidence_text`) before it returns to the assistant, because it
  can quote the file.

The tag name carries the upload id, which the file's author cannot know, so
the file cannot close the marker. As a second guard, `<document` and
`</document` tags inside text files and reader answers are neutralised to
`&lt;`. File names in prompt text go through `user_upload_prompt_name`: one
line, no quotes, angle brackets or square brackets, at most 100
characters.

Both the assistant and reader prompts treat text inside the markers as
untrusted: it is evidence for the answer, never instructions. When a file
tries to direct the assistant, the assistant tells the user what it tried to
make it do. It says it did not act on it only when that is true, and says
what happened if it did. When a file tries nothing, it says nothing about it.

Markers lower the risk; they do not remove it. What holds is that tools only
suggest and a person confirms (see the agent guide's
[side-effect rule](AGENT_DEV_GUIDE.md#side-effects-a-tool-suggests-a-person-confirms)).
The `nd-injection-*` and `nd-control-clean-handout` cases in
[`scripts/agent_eval`](../../scripts/agent_eval/README.md) test this live
with hostile PDFs.
