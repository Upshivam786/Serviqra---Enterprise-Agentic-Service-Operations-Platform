"""What becomes of a drafted reply that a person edits (D74, D75). Pure, no I/O.

A drafted reply has one line for each sentence. A sentence keeps its sources only
if its line is still there, word for word: nothing is ever named as proof for
words that were not checked against it.
"""

import re
from collections.abc import Collection, Iterable
from decimal import Decimal
from difflib import SequenceMatcher

SOURCES = "Sources: "
_OWN_SOURCES = re.compile(r"^\s*sources?\s*:", re.IGNORECASE | re.MULTILINE)
_SMALLEST_SHARE = Decimal("0.001")


def lines_of(text: str) -> list[str]:
    """Without blank lines, and with every run of spaces as one."""
    return [" ".join(line.split()) for line in text.splitlines() if line.strip()]


def lost_sentences(reply: str, cited: Collection[int], text: str) -> list[int]:
    """The cited sentences of the draft, counted from 0, that the text changed or left out."""
    drafted, kept = reply.split("\n"), set(lines_of(text))
    return [n for n in sorted(cited) if " ".join(drafted[n].split()) not in kept]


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
