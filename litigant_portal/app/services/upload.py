import base64
import io
import logging
import re
import unicodedata
import zipfile
from functools import lru_cache
from pathlib import Path
from typing import Any

import mammoth
import openpyxl
import tiktoken
from django.core.files.uploadedfile import UploadedFile
from django.utils.translation import gettext as _
from pypdf import PdfReader

from litigant_portal.app.models import UserIdentity, UserUpload

logger = logging.getLogger(__name__)

ALLOWED_UPLOAD_TYPES = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".rtf": "application/rtf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

MAX_UPLOAD_SIZE = 20 * 1024 * 1024  # 20 MB

OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
JPEG_SIGNATURE = b"\xff\xd8\xff"

# Leading bytes each binary type must start with.
CONTENT_SIGNATURES = {
    ".pdf": (b"%PDF-",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (JPEG_SIGNATURE,),
    ".jpeg": (JPEG_SIGNATURE,),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".doc": (OLE_SIGNATURE,),
    ".xls": (OLE_SIGNATURE,),
    ".rtf": (b"{\\rtf",),
}

# The parts every Office Open XML file must contain.
OOXML_PACKAGE_PARTS = {"[Content_Types].xml", "_rels/.rels"}

# The folder that holds the main part of each Office Open XML type.
OOXML_FOLDERS = {
    ".docx": "word/",
    ".xlsx": "xl/",
}

IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
TEXT_TYPES = {"text/plain", "text/markdown", "text/csv"}
PDF_TYPE = "application/pdf"
DOCX_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Document types with native Bedrock Converse API support.
BEDROCK_DOC_TYPES = {
    PDF_TYPE,
    DOCX_TYPE,
    XLSX_TYPE,
    "application/msword",
    "application/vnd.ms-excel",
    *TEXT_TYPES,
}

# Thresholds for small vs large attachments.
INLINE_MAX_BYTES = 4 * 1024 * 1024
INLINE_MAX_PAGES = 20
INLINE_MAX_TEXT_CHARS = 40_000

# Threshold reader model's limits for large attachments.
READER_MAX_PAGES = 100
READER_MAX_TEXT_TOKENS = 150_000

# Thresholds for when inline attachments "age" into stubs.
REQUEST_DOC_BUDGET = 4
REQUEST_IMAGE_BUDGET = 8
REQUEST_BYTE_BUDGET = 16 * 1024 * 1024

# Stands in for the text of a user message sent with files only. The stored
# message keeps its empty content; the model needs a non-blank text block.
FILES_ONLY_NOTE = (
    "[The user attached the files below without writing a message.]"
)

MAX_PROMPT_NAME_CHARS = 100

# A document tag written inside a text file, which could pose as a marker.
_DOCUMENT_TAG = re.compile(r"<(?=/?\s*document)", re.IGNORECASE)


class UploadValidationError(Exception):
    """A user upload failed validation (bad type or too large)."""


def _upload_name(filename: str | None) -> str:
    """The name stored for an upload.

    Browsers percent-encode a quote in a file name as ``%22``, and Django
    leaves that encoding in place. Decode it back to a quote. Leave
    ``%0A`` and ``%0D`` encoded; a newline in a file name is rare.
    """
    return (filename or "").replace("%22", '"')


# Upload lifecycle (create/delete/serialize) backs the chat upload picker


def user_upload_create(
    *, identity: UserIdentity, file: UploadedFile
) -> UserUpload:
    """Validate and store an uploaded file for an identity."""
    extension = Path(file.name or "").suffix.lower()
    content_type = ALLOWED_UPLOAD_TYPES.get(extension)
    if content_type is None:
        raise UploadValidationError(
            _(
                "This file type isn't supported (%(ext)s). "
                "Use PDF, Word, Excel, images or text."
            )
            % {"ext": extension or "?"}
        )
    if file.size > MAX_UPLOAD_SIZE:
        raise UploadValidationError(_("File is too large (max 20 MB)."))

    file.seek(0)
    data = file.read()
    file.seek(0)
    if not _content_matches(extension, data):
        if content_type in TEXT_TYPES:
            raise UploadValidationError(
                _(
                    "This file can't be read as text. "
                    "Save it as plain text (UTF-8) and try again."
                )
            )
        raise UploadValidationError(
            _(
                "This file's content doesn't match its type (%(ext)s). "
                "Check the file and try again."
            )
            % {"ext": extension}
        )

    pages, text_chars = _content_metadata(content_type, data)
    return UserUpload.objects.create(
        identity=identity,
        file=file,
        name=_upload_name(file.name),
        content_type=content_type,
        size=file.size,
        pages=pages,
        text_chars=text_chars,
    )


def user_upload_delete(*, identity: UserIdentity, upload_id) -> None:
    """Permanently delete an upload (row and stored file) owned by the
    identity (raises UserUpload.DoesNotExist)."""
    upload = UserUpload.objects.get(id=upload_id, identity=identity)
    upload.file.delete(save=False)
    upload.delete()


def _content_matches(extension: str, data: bytes) -> bool:
    """Whether the file's leading bytes fit its extension."""
    if extension in CONTENT_SIGNATURES:
        return data.startswith(CONTENT_SIGNATURES[extension])
    if extension == ".webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if extension in OOXML_FOLDERS:
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = archive.namelist()
        except Exception:
            return False
        return OOXML_PACKAGE_PARTS.issubset(names) and any(
            name.startswith(OOXML_FOLDERS[extension]) for name in names
        )
    if ALLOWED_UPLOAD_TYPES.get(extension) in TEXT_TYPES:
        if b"\x00" in data:
            return False
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return False
    return True


def _content_metadata(
    content_type: str, data: bytes
) -> tuple[int | None, int | None]:
    """(pages, text_chars) computed once at upload — the size signals that
    classify a file as small (inline) or large (query_document)."""
    kind = _file_kind(content_type)
    if kind == "pdf":
        return _pdf_page_count(data), None
    if kind == "text":
        text = _extract_text(content_type, data)
        return None, len(text) if text is not None else None
    return None, None


def user_upload_serialize(upload: UserUpload) -> dict:
    """JSON shape the chat frontend uses to render an upload."""
    return {
        "id": str(upload.id),
        "name": upload.name,
        "content_type": upload.content_type,
        "size": upload.size,
        "is_image": upload.content_type.startswith("image/"),
        "url": upload.file.url,
        "created_at": upload.created_at.isoformat(),
    }


def user_upload_render_list(upload_ids: list[str]) -> list[dict[str, Any]]:
    """Frontend-facing attachment descriptors for a stored user message."""
    uploads = {
        str(u.id): u for u in UserUpload.objects.filter(id__in=upload_ids)
    }
    items = []
    for upload_id in upload_ids:
        upload = uploads.get(str(upload_id))
        if upload is None:
            items.append(
                {
                    "id": str(upload_id),
                    "name": "(deleted file)",
                    "content_type": "",
                    "size": 0,
                    "is_image": False,
                    "url": "",
                    "missing": True,
                }
            )
        else:
            items.append(user_upload_serialize(upload))
    return items


# LLM hydration helpers
# Turns stored uploads into llm content parts — inlining small files,
# stubbing large or aged ones for the query_document tool


def _file_kind(content_type: str) -> str:
    """Group content types by processing family."""
    if content_type in IMAGE_TYPES:
        return "image"
    if content_type == PDF_TYPE:
        return "pdf"
    if content_type in TEXT_TYPES or content_type in (DOCX_TYPE, XLSX_TYPE):
        return "text"
    return "other"


def _is_small(upload: UserUpload) -> bool:
    """Apply small vs large thresholds by filetype."""
    if upload.size > INLINE_MAX_BYTES:
        return False
    kind = _file_kind(upload.content_type)
    if kind == "pdf":
        return (upload.pages or 0) <= INLINE_MAX_PAGES
    if kind == "text":
        return (upload.text_chars or 0) <= INLINE_MAX_TEXT_CHARS
    return True


def _extract_text(content_type: str, data: bytes) -> str | None:
    """Plain text for text-family and office files, or None on failure."""
    try:
        if content_type in TEXT_TYPES:
            return data.decode("utf-8", errors="replace")
        if content_type == DOCX_TYPE:
            return mammoth.extract_raw_text(io.BytesIO(data)).value
        if content_type == XLSX_TYPE:
            workbook = openpyxl.load_workbook(
                io.BytesIO(data), read_only=True, data_only=True
            )
            lines = []
            for sheet in workbook.worksheets:
                lines.append(f"# Sheet: {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    lines.append(
                        "\t".join("" if v is None else str(v) for v in row)
                    )
            return "\n".join(lines)
    except Exception:
        logger.exception("Attachment text extraction failed")
    return None


def _pdf_page_count(data: bytes) -> int | None:
    """Page count of a PDF, or None if it can't be parsed."""
    try:
        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        logger.exception("PDF page count failed")
        return None


@lru_cache
def _tokenizer() -> tiktoken.Encoding:
    return tiktoken.get_encoding("o200k_base")


def _token_count(text: str) -> int:
    """Approximate LLM token count for gating purposes."""
    return len(_tokenizer().encode(text))


def user_upload_reader_limit_error(
    *, upload: UserUpload, data: bytes
) -> str | None:
    """Check if an attachment exceeds the reader model's limits."""
    kind = _file_kind(upload.content_type)
    if kind == "pdf":
        pages = upload.pages or _pdf_page_count(data) or 0
        if pages > READER_MAX_PAGES:
            return f"{pages} pages (max {READER_MAX_PAGES})"
    if kind == "text":
        text = _extract_text(upload.content_type, data)
        tokens = _token_count(text) if text else 0
        if tokens > READER_MAX_TEXT_TOKENS:
            return (
                f"~{tokens:,} tokens of text (max {READER_MAX_TEXT_TOKENS:,})"
            )
    return None


def _data_url(content_type: str, data: bytes) -> str:
    return f"data:{content_type};base64,{base64.b64encode(data).decode()}"


def user_upload_prompt_name(upload: UserUpload) -> str:
    """The file name as it may appear in prompt text: one line, no quotes
    or brackets, capped."""
    name = "".join(
        " " if unicodedata.category(c).startswith("C") else c
        for c in upload.name
        if c not in '"<>[]'
    )
    name = " ".join(name.split())[:MAX_PROMPT_NAME_CHARS].strip()
    return name or "file"


def _opening_marker(upload: UserUpload) -> str:
    return f'<document-{upload.id} name="{user_upload_prompt_name(upload)}">'


def _closing_marker(upload: UserUpload) -> str:
    return f"</document-{upload.id}>"


def _neutralise_tags(text: str) -> str:
    return _DOCUMENT_TAG.sub("&lt;", text)


def user_upload_evidence_parts(
    *, upload: UserUpload, part: dict[str, Any]
) -> list[dict[str, Any]]:
    """Wrap a content part in markers the file's author cannot forge: the
    tag name carries the upload id."""
    return [
        {"type": "text", "text": _opening_marker(upload)},
        part,
        {"type": "text", "text": _closing_marker(upload)},
    ]


def user_upload_evidence_text(*, upload: UserUpload, text: str) -> str:
    """Text derived from an upload, between the same markers."""
    return "\n".join(
        (
            _opening_marker(upload),
            _neutralise_tags(text),
            _closing_marker(upload),
        )
    )


def _file_part(upload: UserUpload, data: bytes) -> dict[str, Any]:
    return {
        "type": "file",
        "file": {
            "file_data": _data_url(upload.content_type, data),
            "filename": upload.name,
        },
    }


def _text_part(upload: UserUpload, data: bytes) -> dict[str, Any]:
    """Text files ship as labeled plain text, not document blocks: the
    model misattributes text/* file_data content to the user's own typing
    and denies an attachment exists (both inline and via query_document)."""
    return {
        "type": "text",
        "text": (
            f'[Attached file "{user_upload_prompt_name(upload)}" '
            f"({upload.content_type}, upload_id={upload.id})]\n"
            + _neutralise_tags(_extract_text(upload.content_type, data) or "")
        ),
    }


def user_upload_content_part(
    *, upload: UserUpload, data: bytes
) -> dict[str, Any] | None:
    """One llm content part, or None if the type has no native block.

    Images ship as image parts, text files as labeled text parts, and the
    remaining document types as native Bedrock document blocks.
    """
    if _file_kind(upload.content_type) == "image":
        return {
            "type": "image_url",
            "image_url": {"url": _data_url(upload.content_type, data)},
        }
    if upload.content_type in TEXT_TYPES:
        return _text_part(upload, data)
    if upload.content_type in BEDROCK_DOC_TYPES:
        return _file_part(upload, data)
    return None


def _human_size(size: int) -> str:
    kb = size / 1024
    return f"{kb / 1024:.1f} MB" if kb >= 1024 else f"{kb:.0f} KB"


def _attachment_stub(upload: UserUpload, reason: str) -> dict[str, Any]:
    """A text part standing in for a file that isn't inlined."""
    return {
        "type": "text",
        "text": (
            f'[Attached file "{user_upload_prompt_name(upload)}" '
            f"({upload.content_type}, {_human_size(upload.size)}, "
            f"upload_id={upload.id}) — {reason}.]"
        ),
    }


def _read_bytes(upload: UserUpload, cache: dict) -> bytes:
    """File bytes, cached for the lifetime of one stream request."""
    store = cache.setdefault("bytes", {})
    key = str(upload.id)
    if key not in store:
        with upload.file.open("rb") as f:
            store[key] = f.read()
    return store[key]


def _ensure_metadata(upload: UserUpload, cache: dict) -> None:
    """Backfill pages/text_chars for rows uploaded before capture existed."""
    if upload.size > INLINE_MAX_BYTES:
        return
    kind = _file_kind(upload.content_type)
    if kind == "pdf" and upload.pages is None:
        upload.pages = _pdf_page_count(_read_bytes(upload, cache))
        if upload.pages is not None:
            upload.save(update_fields=["pages", "updated_at"])
    elif kind == "text" and upload.text_chars is None:
        text = _extract_text(upload.content_type, _read_bytes(upload, cache))
        if text is not None:
            upload.text_chars = len(text)
            upload.save(update_fields=["text_chars", "updated_at"])


def _hydrate_attachment(
    upload_id: str,
    uploads: dict[str, UserUpload],
    cache: dict,
    budgets: dict[str, int],
    capabilities: frozenset[str],
) -> list[dict[str, Any]]:
    """Inline one attachment between evidence markers, or degrade to a
    stub."""
    upload = uploads.get(upload_id)
    if upload is None:
        return [
            {
                "type": "text",
                "text": (
                    f"[Attached file upload_id={upload_id} "
                    f"is no longer available.]"
                ),
            }
        ]

    _ensure_metadata(upload, cache)
    if not _is_small(upload):
        return [
            _attachment_stub(
                upload,
                "too large to include inline; "
                "use the query_document tool to read it",
            )
        ]

    part = user_upload_content_part(
        upload=upload, data=_read_bytes(upload, cache)
    )
    if part is None:
        return [
            _attachment_stub(
                upload, "this file type can't be read by the assistant"
            )
        ]

    modality = {"image_url": "image", "file": "document"}.get(
        part["type"], "text"
    )
    if modality not in capabilities:
        return [
            _attachment_stub(
                upload,
                "use the query_document tool to read it; "
                "this assistant cannot read this file inline",
            )
        ]

    aged = _attachment_stub(
        upload,
        "attached earlier and no longer inlined; "
        "use the query_document tool to re-read it",
    )
    slot = "images" if part["type"] == "image_url" else "docs"
    if budgets[slot] <= 0 or budgets["bytes"] < upload.size:
        return [aged]
    budgets[slot] -= 1
    budgets["bytes"] -= upload.size
    return user_upload_evidence_parts(upload=upload, part=part)


def user_upload_llm_parts(
    *,
    history: list[dict[str, Any]],
    cache: dict,
    capabilities: frozenset[str],
) -> dict[int, list[dict[str, Any]]]:
    """Inject llm content parts for user messages that carry attachments."""
    ids = {
        str(upload_id)
        for msg in history
        if msg.get("role") == "user"
        for upload_id in msg.get("attachments") or []
    }
    if not ids:
        return {}

    uploads = cache.setdefault("uploads", {})
    missing = ids - uploads.keys()
    if missing:
        for upload in UserUpload.objects.filter(id__in=missing):
            uploads[str(upload.id)] = upload

    budgets = {
        "docs": REQUEST_DOC_BUDGET,
        "images": REQUEST_IMAGE_BUDGET,
        "bytes": REQUEST_BYTE_BUDGET,
    }
    hydrated: dict[int, list[dict[str, Any]]] = {}
    for i in reversed(range(len(history))):
        msg = history[i]
        if msg.get("role") != "user" or not msg.get("attachments"):
            continue
        text = msg.get("content", "") or FILES_ONLY_NOTE
        parts = [{"type": "text", "text": text}]
        for upload_id in msg["attachments"]:
            parts.extend(
                _hydrate_attachment(
                    str(upload_id), uploads, cache, budgets, capabilities
                )
            )
        hydrated[i] = parts
    return hydrated
