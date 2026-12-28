"""Which sentences of an edited reply keep their sources (D74 to D76)."""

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


NEW = "You get a gift."


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (REPLY, []),
        ("Bye.\nShipping  is free.\n\nYou have 30 days.", []),
        (f"{NEW}\n{REPLY}", [(1, NEW, None)]),
        (REPLY.replace("Shipping", f"{NEW}\nShipping"), [(3, NEW, None)]),
        (f"{REPLY}\n{NEW}", [(5, NEW, None)]),
        # Joined to a sentence with a source, before and after it: both are listed.
        (REPLY.replace("days.", f"days. {NEW}"), [(2, "You have 30 days.", 1), (3, NEW, None)]),
        (REPLY.replace("You", f"{NEW} You"), [(2, NEW, None), (3, "You have 30 days.", 1)]),
        (REPLY.replace("days.", "days. if unused"), [(2, "You have 30 days. if unused", 1)]),
        (REPLY.replace("days.", f"days.{NEW}"), [(2, f"You have 30 days.{NEW}", 1)]),
        # Joined to one the AI wrote without a source: only the new one.
        (REPLY.replace("Bye.", f"Bye. {NEW}"), [(5, NEW, None)]),
        (REPLY.replace("30", "45"), [(2, "You have 45 days.", 1)]),
        (
            REPLY.replace("30 days.", f"45 days.\n{NEW}"),
            [(2, "You have 45 days.", 1), (3, NEW, None)],
        ),
        (REPLY.replace("Hello", "Hi"), [(1, "Hi.", None)]),
        # The sentence with a source stays, so another number is a new claim.
        (f"{REPLY}\nYou have 45 days.", [(5, "You have 45 days.", None)]),
        ("Hello.\nShipping is free.", [(None, None, 1)]),
        (f"{NEW}\nShipping is free.", [(1, NEW, None), (None, None, 1)]),
        ("", [(None, None, 1), (None, None, 2)]),
    ],
)
def test_unproven_sentences(text, found):
    listed = t.unproven_sentences(REPLY, {1, 2}, text)
    assert [(u.position, u.text, u.drafted) for u in listed] == found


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
