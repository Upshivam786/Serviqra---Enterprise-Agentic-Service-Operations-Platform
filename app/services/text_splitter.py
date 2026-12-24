"""Splits a text into the passages that are searched and cited (design, section 9).

Pure. Every passage is an exact piece of the text. Change SPLITTER_VERSION with
the rules: passages of different versions never share an index.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from app.models import MediaType
from app.services.document_files import PAGE_BREAK

SPLITTER_VERSION = 1
MAX_PASSAGE_LENGTH = 1600
WHOLE_DOCUMENT = "Document"  # the section of text that is under no heading
MAX_HEADING_LENGTH = 200  # longer lines are text, or each passage would repeat them
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.*)")
_FENCE = re.compile(r" {0,3}(```|~~~)")
_PARAGRAPH_END = re.compile(r"\n[ \t]*\n\s*")
_SENTENCE_END = re.compile(r"""[.!?]["')\]]*\s+|\n[ \t]*\n\s*""")


@dataclass(frozen=True)
class Passage:
    section: str
    page: int | None
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class _Section:
    name: str
    page: int | None
    start: int
    end: int


def split(text: str, media_type: MediaType) -> list[Passage]:
    if media_type is MediaType.PDF:
        sections = _pages(text)
    elif media_type is MediaType.MARKDOWN:
        sections = _headed_sections(text)
    else:
        sections = iter([_Section(WHOLE_DOCUMENT, None, 0, len(text))])
    return [
        Passage(section.name, section.page, start, end, text[start:end])
        for section in sections
        for start, end in _split_section(text, section.start, section.end)
    ]


def _pages(text: str) -> Iterator[_Section]:
    start = 0
    for number, page in enumerate(text.split(PAGE_BREAK), start=1):
        yield _Section(f"Page {number}", number, start, start + len(page))
        start += len(page) + len(PAGE_BREAK)


def _headed_sections(text: str) -> Iterator[_Section]:
    """Sections named by their path of `#` headings, such as "Returns > Damaged items"."""
    path: list[tuple[int, str]] = []
    heading_start = body_start = position = 0
    fence = None

    def section(end: int, next_level: int) -> Iterator[_Section]:
        name = " > ".join(title for _, title in path) or WHOLE_DOCUMENT
        if text[body_start:end].strip():
            yield _Section(name, None, body_start, end)
        elif path and next_level <= path[-1][0]:
            # Nothing under it, so the heading itself is the content.
            yield _Section(name, None, heading_start, end)

    for line in text.splitlines(keepends=True):
        mark = _FENCE.match(line)
        if mark and fence in (None, mark[1]):
            fence = None if fence else mark[1]
        heading = None if fence or len(line) > MAX_HEADING_LENGTH else _HEADING.match(line)
        title = heading[2].strip().rstrip("#").strip() if heading else ""
        if title:
            level = len(heading[1])
            yield from section(position, level)
            path = [entry for entry in path if entry[0] < level] + [(level, title)]
            heading_start, body_start = position, position + len(line)
        position += len(line)
    yield from section(len(text), 0)


def _split_section(text: str, start: int, end: int) -> Iterator[tuple[int, int]]:
    """Pieces of at most MAX_PASSAGE_LENGTH, each beginning with the last sentence before it."""
    sentences = list(_sentences(text, start, end))
    first = new = 0  # `new`: the first sentence that no earlier piece holds
    while new < len(sentences):
        begin, last, paragraph = sentences[first][0], new, None
        for i in range(new, len(sentences)):
            if sentences[i][1] - begin > MAX_PASSAGE_LENGTH:
                break
            last = i
            if sentences[i][2]:
                paragraph = i
        if last < len(sentences) - 1 and paragraph is not None:
            # End with a paragraph, unless that leaves a very short piece.
            if sentences[paragraph][1] - begin > MAX_PASSAGE_LENGTH // 2:
                last = paragraph
        yield begin, sentences[last][1]
        new = last + 1
        fits = new < len(sentences) and (
            sentences[new][1] - sentences[last][0] <= MAX_PASSAGE_LENGTH
        )
        # Share the last sentence, unless it is the whole piece: that would repeat all of it.
        first = last if fits and last > first else new


def _sentences(text: str, start: int, end: int) -> Iterator[tuple[int, int, bool]]:
    """(start, end, whether it ends a paragraph), without the white space around it."""
    position = start
    while position < end:
        match = _SENTENCE_END.search(text, position, end)
        stop = match.end() if match else end
        ends_paragraph = bool(match and _PARAGRAPH_END.search(match[0]))
        while position < stop:
            piece = text[position : min(stop, position + MAX_PASSAGE_LENGTH)]
            if position + len(piece) < stop:  # too long for one passage
                space = max(piece.rfind(" "), piece.rfind("\n"))
                piece = piece[: space + 1] if space > 0 else piece
            left = position + len(piece) - len(piece.lstrip())
            right = position + len(piece.rstrip())
            position += len(piece)
            if left < right:
                yield left, right, ends_paragraph and position == stop
