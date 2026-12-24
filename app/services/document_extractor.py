"""Takes the raw text out of one uploaded file. Runs as its own process.

`document_files` starts this file by its path with an empty environment, so it
imports nothing from the application. It limits itself before it touches the
file, which arrives on standard input. Nothing in the file is run or followed.

It writes one JSON object: `pages` and the numbers of those with `notes`, or
`error` with a failure code.
"""

import io
import json
import resource
import sys


class Refused(Exception):  # noqa: N818 (an answer, not an error)
    pass


def limit_self(seconds: int, memory_mb: int) -> None:
    memory = memory_mb * 1024 * 1024
    for name, value in (
        (resource.RLIMIT_AS, memory),
        (resource.RLIMIT_CPU, seconds),
        (resource.RLIMIT_FSIZE, 0),  # no files are written
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_NPROC, 0),  # and no processes started
    ):
        resource.setrlimit(name, (value, value))


def has_notes(page) -> bool:
    """Comments and form fields can be seen on the page, but are not part of its text."""
    annotations = page.get("/Annots")
    kinds = [
        annotation.get_object().get("/Subtype")
        for annotation in (annotations.get_object() if annotations is not None else None) or []
    ]
    return any(kind not in ("/Link", "/Popup") for kind in kinds)


def pdf_pages(content: bytes, max_pages: int, max_characters: int) -> dict:
    from pypdf import PdfReader  # here, so that the limits cover it

    reader = PdfReader(io.BytesIO(content))
    if reader.is_encrypted:  # an empty password included
        raise Refused("file_encrypted")
    if len(reader.pages) > max_pages:
        raise Refused("file_too_long")
    pages, notes, length = [], [], 0
    for number, page in enumerate(reader.pages, start=1):
        if has_notes(page):
            notes.append(number)
        pages.append(page.extract_text())
        length += len(pages[-1])
        if length > max_characters:
            raise Refused("file_too_long")
    return {"pages": pages, "notes": notes}


def text_pages(content: bytes, max_characters: int) -> dict:
    text = content.decode("utf-8-sig")
    if len(text) > max_characters:
        raise Refused("file_too_long")
    return {"pages": [text], "notes": []}


def main() -> None:
    kind, *numbers = sys.argv[1:]
    seconds, memory_mb, max_pages, max_characters = map(int, numbers)
    limit_self(seconds, memory_mb)
    try:
        content = sys.stdin.buffer.read()
        if kind == "pdf":
            answer = pdf_pages(content, max_pages, max_characters)
        else:
            answer = text_pages(content, max_characters)
    except Refused as refusal:
        answer = {"error": str(refusal)}
    except Exception:  # whatever a damaged file causes, MemoryError included
        answer = {"error": "file_unreadable"}
    json.dump(answer, sys.stdout)


if __name__ == "__main__":
    main()
