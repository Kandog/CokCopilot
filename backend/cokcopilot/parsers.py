"""Local text extraction from attached / knowledge-base documents."""

from __future__ import annotations

from pathlib import Path

from . import office

SUPPORTED_IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp"}
SUPPORTED_DOC_EXT = {"pdf", "docx", "docm", "dotx", "xlsx", "xlsm", "xltx", "pptx", "pptm", "ppsx", "rtf",
                     "txt", "md", "csv", "tsv", "json", "xml", "html", "htm"}


def extension(name: str | Path) -> str:
    return Path(name).suffix.lower().lstrip(".")


def is_image(name: str | Path) -> bool:
    return extension(name) in SUPPORTED_IMAGE_EXT


def is_document(name: str | Path) -> bool:
    return extension(name) in SUPPORTED_DOC_EXT


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = [(p.extract_text() or "").rstrip() for p in reader.pages]
    return "\n".join(p for p in pages if p.strip())


_READERS = {
    "pdf": _pdf_text,
    "docx": office.docx_markdown, "docm": office.docx_markdown, "dotx": office.docx_markdown,
    "xlsx": office.xlsx_markdown, "xlsm": office.xlsx_markdown, "xltx": office.xlsx_markdown,
    "pptx": office.pptx_markdown, "pptm": office.pptx_markdown, "ppsx": office.pptx_markdown,
    "rtf": office.rtf_text,
}
# Formats people do have but that can't be read here, and what to save them as instead.
_SAVE_AS = {"doc": "docx", "dot": "docx", "odt": "docx", "pages": "docx", "xls": "xlsx", "xlsb": "xlsx",
            "ods": "xlsx", "numbers": "xlsx", "ppt": "pptx", "pps": "pptx", "odp": "pptx", "key": "pptx"}


def _plain_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if b"\0" in data[:8192]:
        raise ValueError("this isn't a text file or a supported document format")
    return data.decode("utf-8-sig", errors="replace")


def extract_document_text(path: Path) -> str:
    """The document's text; Office files come as Markdown.

    Raises OSError (incl. PermissionError) or ValueError-like errors on failure.
    """
    ext = extension(path)
    if ext in _SAVE_AS:
        raise ValueError(f".{ext} files can't be read; save it as .{_SAVE_AS[ext]} and use that")
    return _READERS.get(ext, _plain_text)(path)
