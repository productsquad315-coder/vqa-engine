"""Collects and classifies the inputs to `qa draft`: the ticket/description
plus every --context file, read into a shape ready to hand to the model.

Nothing here calls the network or the model -- it's pure file I/O, so the
"what will be read" disclosure (cli.py's `_cmd_draft`) is built and shown to
the person *before* a single byte goes anywhere.

PDFs are sent to the model as native document blocks (base64), not
text-extracted locally -- Claude reads a PDF's layout, diagrams and scanned
pages directly, which a local text extractor would flatten or lose entirely.
`pypdf` is used only to count pages for the pre-call disclosure, never to
read content; if it isn't installed, the page count is just omitted.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

_TEXT_EXTENSIONS = {".md", ".markdown", ".txt", ".yaml", ".yml", ".log", ".rst"}
_DATA_EXTENSIONS = {".csv", ".json"}
_IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".venv", "venv"}

# A file read as text/data inline in the prompt beyond this is truncated with
# a note, not silently cut -- never pretend less was read than was.
MAX_TEXT_CHARS = 60_000
# The API's own PDF limits (32 MB request, 600 pages) -- checked locally so a
# too-big file is flagged before the call, not after a rejected request.
MAX_PDF_BYTES = 32 * 1024 * 1024
MAX_PDF_PAGES = 600

ContextKind = Literal["text", "data", "pdf", "docx", "image", "unsupported"]


@dataclass
class ContextFile:
    path: Path
    kind: ContextKind
    size_bytes: int
    # Filled in by `read()`. Exactly one of these is set on success,
    # depending on `kind`; `error` is set instead of raising, so one unreadable
    # file never aborts the whole draft over the other inputs.
    text: Optional[str] = None
    truncated: bool = False
    pdf_b64: Optional[str] = None
    pdf_pages: Optional[int] = None
    image_b64: Optional[str] = None
    image_media_type: Optional[str] = None
    error: Optional[str] = None

    @property
    def readable(self) -> bool:
        return self.error is None and self.kind != "unsupported"


def classify(path: Path) -> ContextKind:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".docx":
        return "docx"
    if suffix in _IMAGE_MEDIA_TYPES:
        return "image"
    if suffix in _DATA_EXTENSIONS:
        return "data"
    if suffix in _TEXT_EXTENSIONS:
        return "text"
    return "unsupported"


def collect(context_paths: list[Path]) -> list[ContextFile]:
    """Expands files and directories (recursively) from --context into one
    flat, de-duplicated list. A directory contributes every file under it;
    VCS/dependency noise and dotfiles are skipped."""
    files: list[ContextFile] = []
    seen: set[Path] = set()
    for raw in context_paths:
        for p in _expand(raw):
            resolved = p.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(ContextFile(path=p, kind=classify(p), size_bytes=p.stat().st_size))
    return files


def _expand(path: Path):
    if path.is_file():
        yield path
        return
    if not path.is_dir():
        raise FileNotFoundError(f"--context path does not exist: {path}")
    for child in sorted(path.rglob("*")):
        if child.is_dir():
            continue
        if any(part in _SKIP_DIR_NAMES or part.startswith(".") for part in child.parts):
            continue
        yield child


def read(file: ContextFile) -> None:
    """Fills in the content field matching `file.kind`, in place."""
    try:
        if file.kind in ("text", "data"):
            _read_text(file)
        elif file.kind == "pdf":
            _read_pdf(file)
        elif file.kind == "docx":
            _read_docx(file)
        elif file.kind == "image":
            _read_image(file)
        else:
            file.error = f"unsupported file type ({file.path.suffix or 'no extension'}) -- not read"
    except Exception as exc:  # noqa: BLE001 -- deliberately broad: one bad attachment must not crash the draft
        file.error = f"{type(exc).__name__}: {exc}"


def _truncate(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_TEXT_CHARS:
        return text, False
    return text[:MAX_TEXT_CHARS], True


def _read_text(file: ContextFile) -> None:
    raw = file.path.read_text(encoding="utf-8", errors="replace")
    file.text, file.truncated = _truncate(raw)


def _read_pdf(file: ContextFile) -> None:
    if file.size_bytes > MAX_PDF_BYTES:
        file.error = f"PDF is {file.size_bytes / 1_048_576:.1f} MB, over the API's {MAX_PDF_BYTES // 1_048_576} MB limit -- not sent"
        return
    try:
        from pypdf import PdfReader

        file.pdf_pages = len(PdfReader(str(file.path)).pages)
        if file.pdf_pages > MAX_PDF_PAGES:
            file.error = f"PDF has {file.pdf_pages} pages, over the API's {MAX_PDF_PAGES}-page limit -- not sent"
            return
    except Exception:
        pass  # page count is a nice-to-have for the disclosure line, not required
    file.pdf_b64 = base64.standard_b64encode(file.path.read_bytes()).decode("ascii")


def _read_docx(file: ContextFile) -> None:
    import docx  # python-docx

    doc = docx.Document(str(file.path))
    text = "\n".join(p.text for p in doc.paragraphs)
    file.text, file.truncated = _truncate(text)


def _read_image(file: ContextFile) -> None:
    file.image_media_type = _IMAGE_MEDIA_TYPES[file.path.suffix.lower()]
    file.image_b64 = base64.standard_b64encode(file.path.read_bytes()).decode("ascii")
