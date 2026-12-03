"""Turn an uploaded file into plain text a model can read.

Blocking, CPU-bound work -- callers run it in a worker thread. Third-party
parsers (pypdf, python-docx, openpyxl) are imported lazily, so a missing one
only disables its own file type, with a clear message, instead of breaking
the whole feature. Every :class:`AttachmentUnsupported` message is written
for the end user: it is shown verbatim in the chat.
"""

from __future__ import annotations

import csv
import io
import os
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_TEXT_CHARS = 2_000_000
MAX_PDF_PAGES = 500
MAX_SHEET_ROWS = 20_000
MAX_SHEET_COLS = 200
MAX_ZIP_ENTRIES = 10_000
MAX_ZIP_UNCOMPRESSED_BYTES = 300 * 1024 * 1024
_SNIFF_BYTES = 8192
_MIN_PDF_CHARS_PER_PAGE = 20

_TEXT_EXTENSIONS = frozenset(
    {
        ".txt", ".md", ".markdown", ".rst", ".log", ".json", ".jsonl", ".yaml", ".yml", ".xml",
        ".ini", ".conf", ".cfg", ".toml", ".csv", ".tsv", ".html", ".htm", ".py", ".js", ".sh",
    }
)
_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".svg"})
_LEGACY_OFFICE_EXTENSIONS = frozenset({".doc", ".xls", ".ppt", ".pptx", ".odt", ".ods", ".pages", ".numbers"})


class AttachmentUnsupported(Exception):
    """The file can't be turned into text. ``str(exc)`` is user-facing."""


@dataclass
class Converted:
    """*text* is empty for an image, and for a PDF with no text layer -- such a
    file is only useful to a model that can be shown it natively."""

    kind: str
    text: str
    note: str = ""
    media_type: str = ""
    pages: int | None = None


def _image_media_type(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _convert_image(path: Path) -> Converted:
    with open(path, "rb") as handle:
        media_type = _image_media_type(handle.read(16))
    if media_type is None:
        raise AttachmentUnsupported("images must be PNG, JPEG, GIF or WebP files")
    return Converted(kind="image", text="", media_type=media_type)


def convert(path: Path, name: str) -> Converted:
    ext = os.path.splitext(name)[1].lower()
    if ext == ".docx":
        return _convert_docx(path)
    if ext in (".xlsx", ".xlsm"):
        return _convert_xlsx(path)
    if ext == ".pdf":
        return _convert_pdf(path)
    if ext in _IMAGE_EXTENSIONS:
        return _convert_image(path)
    if ext in _LEGACY_OFFICE_EXTENSIONS:
        raise AttachmentUnsupported(f"{ext} files aren't supported -- save it as .docx, .xlsx or PDF and attach that")
    return _convert_text(path, ext)


def _clip(text: str) -> tuple[str, str]:
    if len(text) <= MAX_TEXT_CHARS:
        return text, ""
    return text[:MAX_TEXT_CHARS], f"truncated to the first {MAX_TEXT_CHARS:,} characters"


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _convert_text(path: Path, ext: str) -> Converted:
    with open(path, "rb") as handle:
        head = handle.read(_SNIFF_BYTES)
        if ext not in _TEXT_EXTENSIONS and b"\x00" in head:
            raise AttachmentUnsupported("this file type isn't supported (it looks like a binary file)")
        raw = head + handle.read()
    text, note = _clip(_decode(raw))
    kind = "csv" if ext in (".csv", ".tsv") else "text"
    return Converted(kind=kind, text=text, note=note)


def _check_zip(path: Path, label: str) -> None:
    if not zipfile.is_zipfile(path):
        raise AttachmentUnsupported(f"this doesn't look like a valid {label} file")
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES or sum(e.file_size for e in entries) > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise AttachmentUnsupported(f"this {label} file is too large or complex to read safely")


def _md_cell(text: str) -> str:
    return text.replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()


def _convert_docx(path: Path) -> Converted:
    try:
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph
    except ImportError:
        raise AttachmentUnsupported("Word (.docx) support isn't installed on this system (python-docx)") from None
    _check_zip(path, ".docx")
    try:
        document = Document(str(path))
    except Exception:
        raise AttachmentUnsupported("this .docx file couldn't be opened (is it corrupt or password-protected?)") from None

    lines: list[str] = []
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style = (paragraph.style.name if paragraph.style is not None else "") or ""
            if style == "Title":
                text = f"# {text}"
            elif style.startswith("Heading "):
                level = style.split(" ", 1)[1]
                text = f"{'#' * (int(level) if level.isdigit() else 1)} {text}"
            elif style.startswith("List"):
                text = f"- {text}"
            lines.append(text)
        elif tag == "tbl":
            rows = [[_md_cell(cell.text) for cell in row.cells] for row in Table(child, document).rows]
            if not rows:
                continue
            lines.append("")
            lines.append("| " + " | ".join(rows[0]) + " |")
            lines.append("| " + " | ".join("---" for _ in rows[0]) + " |")
            lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
            lines.append("")
    text, note = _clip("\n".join(lines).strip())
    return Converted(kind="docx", text=text, note=note)


def _convert_xlsx(path: Path) -> Converted:
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise AttachmentUnsupported("Excel (.xlsx) support isn't installed on this system (openpyxl)") from None
    _check_zip(path, ".xlsx")
    try:
        workbook = load_workbook(str(path), read_only=True, data_only=True)
    except Exception:
        raise AttachmentUnsupported("this .xlsx file couldn't be opened (is it corrupt or password-protected?)") from None
    notes: list[str] = []
    parts: list[str] = []
    try:
        for sheet in workbook.worksheets:
            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\n")
            rows = 0
            for row in sheet.iter_rows(values_only=True, max_row=MAX_SHEET_ROWS + 1, max_col=MAX_SHEET_COLS):
                if rows >= MAX_SHEET_ROWS:
                    notes.append(f"sheet '{sheet.title}' truncated to {MAX_SHEET_ROWS:,} rows")
                    break
                cells = ["" if value is None else str(value) for value in row]
                while cells and cells[-1] == "":
                    cells.pop()
                if not cells:
                    continue
                writer.writerow(cells)
                rows += 1
            parts.append(f"## Sheet: {sheet.title}\n{buffer.getvalue().rstrip()}")
    finally:
        workbook.close()
    text, clip_note = _clip("\n\n".join(parts).strip())
    if clip_note:
        notes.append(clip_note)
    return Converted(kind="xlsx", text=text, note="; ".join(notes))


def _convert_pdf(path: Path) -> Converted:
    try:
        from pypdf import PdfReader
    except ImportError:
        raise AttachmentUnsupported("PDF support isn't installed on this system (pypdf)") from None
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted and not reader.decrypt(""):
            raise AttachmentUnsupported("this PDF is password-protected")
        total_pages = len(reader.pages)
        parts: list[str] = []
        for number, page in enumerate(reader.pages[:MAX_PDF_PAGES], start=1):
            parts.append(f"--- page {number} ---\n{(page.extract_text() or '').strip()}")
    except AttachmentUnsupported:
        raise
    except Exception:
        raise AttachmentUnsupported("this PDF couldn't be read (is it corrupt?)") from None
    text = "\n\n".join(parts)
    read_pages = min(total_pages, MAX_PDF_PAGES)
    visible = sum(len(p.split("\n", 1)[1].strip()) if "\n" in p else 0 for p in parts)
    notes = [f"{total_pages} pages"]
    if visible < _MIN_PDF_CHARS_PER_PAGE * max(read_pages, 1):
        return Converted(
            kind="pdf",
            text="",
            note="; ".join(notes + ["no text layer (a scan)"]),
            media_type="application/pdf",
            pages=total_pages,
        )
    if total_pages > MAX_PDF_PAGES:
        notes.append(f"only the first {MAX_PDF_PAGES} pages were read")
    text, clip_note = _clip(text)
    if clip_note:
        notes.append(clip_note)
    return Converted(kind="pdf", text=text, note="; ".join(notes), media_type="application/pdf", pages=total_pages)
