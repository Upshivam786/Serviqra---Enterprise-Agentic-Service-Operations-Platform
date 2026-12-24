"""Uploaded files: what is accepted, and the text in them (Phase 4 design, section 7).

Never log anything from here but failure codes: messages of the PDF reader can
hold text from the file.
"""

import json
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from app.core.config import Settings
from app.models import MediaType
from app.services.errors import EmptyFileError, UnsupportedFileError

# Between pages in the extracted text. It cannot occur within one: see `clean`.
PAGE_BREAK = "\f"
MIN_PDF_CHARACTERS = 50
_EXTRACTOR = Path(__file__).with_name("document_extractor.py")
_PDF_MARK = b"%PDF-"
_TEXT_CONTROLS = frozenset("\t\n\r\f")
# Invisible, but not in a Unicode category that is removed as a whole.
_INVISIBLE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


class UnreadableFileError(Exception):
    """The file was stored but cannot be used. Holds only a failure code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ExtractedText:
    text: str
    pages_without_text: list[int]
    pages_with_notes: list[int]


def declared_type(content_type: str | None) -> MediaType:
    """From a Content-Type header. Parameters such as the charset are not needed."""
    name = (content_type or "").split(";")[0].strip().lower()
    try:
        return MediaType(name)
    except ValueError:
        raise UnsupportedFileError from None


def check_type(declared: MediaType, content: bytes) -> None:
    """Refuse a file whose content is not what it is declared to be."""
    if not content:
        raise EmptyFileError
    if content.startswith(_PDF_MARK) is not (declared is MediaType.PDF):
        raise UnsupportedFileError
    if declared is not MediaType.PDF:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise UnsupportedFileError from None
        if any(c < " " and c not in _TEXT_CONTROLS for c in set(text)):
            raise UnsupportedFileError


def clean(text: str) -> str:
    """Remove what a reviewer could not see, and tidy the white space."""
    text = re.sub(r"\r\n?|[\f\v\x85\u2028\u2029]", "\n", text)
    text = _INVISIBLE.sub("", text)
    # Control (Cc), zero-width and direction-changing (Cf) characters, half characters (Cs).
    hidden = {c for c in set(text) if c not in "\t\n" and unicodedata.category(c) in _HIDDEN}
    text = text.translate({ord(c): None for c in hidden})
    # Not with one regular expression: long runs of spaces would make it very slow.
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n")


_HIDDEN = frozenset({"Cc", "Cf", "Cs"})


def extract(media_type: MediaType, content: bytes, settings: Settings) -> ExtractedText:
    """The cleaned text of a file, read in a separate, limited process."""
    answer = _run_extractor(media_type, content, settings)
    pages = [clean(page) for page in answer["pages"]]
    empty = [number for number, page in enumerate(pages, start=1) if not page.strip()]
    if media_type is MediaType.PDF:
        characters = sum(len("".join(page.split())) for page in pages)
        if characters < MIN_PDF_CHARACTERS or len(empty) * 2 > len(pages):
            raise UnreadableFileError("no_selectable_text")
    elif empty:
        raise UnreadableFileError("no_selectable_text")
    return ExtractedText(
        text=PAGE_BREAK.join(pages),
        pages_without_text=empty,
        pages_with_notes=answer["notes"],
    )


def _run_extractor(media_type: MediaType, content: bytes, settings: Settings) -> dict:
    limits = (
        settings.knowledge_read_seconds,
        settings.knowledge_read_memory_mb,
        settings.knowledge_max_pages,
        settings.knowledge_max_characters,
    )
    kind = "pdf" if media_type is MediaType.PDF else "text"
    try:
        done = subprocess.run(  # noqa: S603 (fixed program, numbers only)
            [sys.executable, "-I", str(_EXTRACTOR), kind, *map(str, limits)],
            input=content,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,  # it may quote the file
            env={},
            timeout=settings.knowledge_read_seconds,
            check=True,
        )
        answer = json.loads(done.stdout)
    except (subprocess.SubprocessError, ValueError):
        raise UnreadableFileError("file_unreadable") from None
    if "error" in answer:
        raise UnreadableFileError(answer["error"])
    return answer
