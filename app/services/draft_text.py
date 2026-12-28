"""What becomes of a drafted reply that a person edits (D74 to D76). Pure, no I/O.

A drafted reply has one line for each sentence. A sentence keeps its sources only
if its line is still there, word for word: nothing is ever named as proof for
words that were not checked against it. Every other sentence that the draft did
not have is new, and staff are told that nothing proves it.
"""

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher

SOURCES = "Sources: "
_OWN_SOURCES = re.compile(r"^\s*sources?\s*:", re.IGNORECASE | re.MULTILINE)
_SMALLEST_SHARE = Decimal("0.001")
# Splitting too often only lists more: every part of a line is looked at.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?![a-z])")
_SAME_SENTENCE = 0.5  # of the words; below that, it is a new one


@dataclass(frozen=True)
class Unproven:
    """A sentence that staff must confirm, because no source proves it."""

    position: int | None  # in the final text, from 1. None if it was left out
    text: str | None = field(repr=False)
    drafted: int | None  # the sentence of the draft it was, from 0. None if it is new


def lines_of(text: str) -> list[str]:
    """Without blank lines, and with every run of spaces as one."""
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def lost_sentences(reply: str, cited: Collection[int], text: str) -> list[int]:
    """The cited sentences of the draft, counted from 0, that the text changed or left out."""
    drafted, kept = reply.split("\n"), set(lines_of(text))
    return [n for n in sorted(cited) if " ".join(drafted[n].split()) not in kept]


def unproven_sentences(reply: str, cited: Collection[int], text: str) -> list[Unproven]:
    """What the text says without a source and the draft did not, then what it left out.

    Whether a sentence is listed never depends on how alike two sentences are. That
    only decides whether it is called new or changed.
    """
    drafted = [" ".join(line.split()) for line in reply.split("\n")]
    lost = lost_sentences(reply, cited, text)
    known = set(drafted)
    parts: list[str] = []
    for line in lines_of(text):
        parts += [line] if line in known else _SENTENCE_END.split(line)
    known -= {drafted[n] for n in lost}
    listed = {at: part for at, part in enumerate(parts, 1) if part not in known}

    pairs = [(_likeness(drafted[n], part), at, n) for at, part in listed.items() for n in lost]
    was: dict[int, int] = {}
    for likeness, at, n in sorted(pairs, key=lambda pair: (-pair[0], pair[1], pair[2])):
        if likeness >= _SAME_SENTENCE and at not in was and n not in was.values():
            was[at] = n
    return [Unproven(at, part, was.get(at)) for at, part in listed.items()] + [
        Unproven(None, None, n) for n in lost if n not in was.values()
    ]


def _likeness(before: str, after: str) -> float:
    if before in after:
        return 1
    words = [sentence.casefold().split() for sentence in (before, after)]
    return SequenceMatcher(None, *words, autojunk=False).ratio()


def names_sources(text: str) -> bool:
    """Whether it has a line that would look like the one the app adds."""
    return _OWN_SOURCES.search(text) is not None


def sources_line(sources: Iterable[tuple[str, str | None]]) -> str | None:
    """The line under a reply, from titles and sections. None without any."""
    named = [f"{title} ({section})" if section else title for title, section in sources]
    return SOURCES + "; ".join(dict.fromkeys(named)) if named else None


def with_sources(text: str, line: str | None) -> str:
    return f"{text.rstrip()}\n\n{line}" if line else text


def changed_share(before: str, after: str) -> Decimal | None:
    """How much was changed, from 0 to 1. None if only spaces or blank lines were."""
    old, new = lines_of(before), lines_of(after)
    if old == new:
        return None
    # By words: comparing every letter of two long texts would take seconds.
    words = [" ".join(lines).split() for lines in (old, new)]
    share = 1 - Decimal(SequenceMatcher(None, *words, autojunk=False).ratio())
    return max(share.quantize(_SMALLEST_SHARE), _SMALLEST_SHARE)
