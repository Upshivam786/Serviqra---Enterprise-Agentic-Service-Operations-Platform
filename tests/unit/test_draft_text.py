"""Which sentences of an edited reply keep their sources (D74, D75)."""

from decimal import Decimal

import pytest

from app.services import draft_text as t

REPLY = "Hello.\nYou have 30 days.\nShipping is free.\nBye."


@pytest.mark.parametrize(
    ("text", "lost"),
    [
        (REPLY, []),
        (REPLY.replace("\n", "\r\n\r\n"), []),
        ("You  have 30 days.\nShipping is free.", []),
        ("Shipping is free.\nYou have 30 days.", []),
        (REPLY.replace("30", "45"), [1]),
        (REPLY.replace("Shipping is", "Shipping is not"), [2]),
        ("Hello. You have 30 days.\nShipping is free.", [1]),
        ("Hello.", [1, 2]),
        ("", [1, 2]),
    ],
)
def test_lost_sentences(text, lost):
    assert t.lost_sentences(REPLY, {1, 2}, text) == lost


def test_the_line_with_sources():
    line = t.sources_line([("Returns", "Part 1"), ("Returns", "Part 1"), ("Fees", None)])
    assert line == "Sources: Returns (Part 1); Fees"
    assert t.sources_line([]) is None
    assert t.with_sources("Hi\n", line) == f"Hi\n\n{line}"
    assert t.with_sources("Hi\n", None) == "Hi\n"
    assert t.names_sources(f"Hi\n{line}") and not t.names_sources("Our sources: none")


def test_the_changed_share():
    assert t.changed_share(REPLY, f"\n{REPLY}\n") is None
    assert t.changed_share("one two three four", "one two three five") == Decimal("0.25")
    assert t.changed_share("one", "two") == 1
    long = "a b c d e " * 500
    assert t.changed_share(long, long + "x") == Decimal("0.001")
