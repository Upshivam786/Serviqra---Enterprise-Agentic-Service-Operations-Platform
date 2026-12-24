"""How a text is split into passages (Phase 4 design, section 9)."""

import random
import time

import pytest

from app.models import MediaType
from app.services.text_splitter import MAX_PASSAGE_LENGTH, split

TEXT, MARKDOWN, PDF = MediaType.TEXT, MediaType.MARKDOWN, MediaType.PDF


def sections(text, media_type=MARKDOWN):
    return [(p.section, p.text) for p in split(text, media_type)]


def sentence(number, length=100):
    return f"Sentence {number} ".ljust(length - 1, "x") + "."


def test_markdown_is_split_at_its_headings():
    text = (
        "Before.\n\n# Returns\nWithin 30 days.\n\n## Damaged items ##\nWithin 7 days.\n"
        "### Photos\nSend one.\n## Late\nAsk us.\n# Shipping\nTwo days."
    )
    assert sections(text) == [
        ("Document", "Before."),
        ("Returns", "Within 30 days."),
        ("Returns > Damaged items", "Within 7 days."),
        ("Returns > Damaged items > Photos", "Send one."),
        ("Returns > Late", "Ask us."),
        ("Shipping", "Two days."),
    ]


def test_a_heading_with_nothing_under_it_is_content():
    assert sections("# Returns\n## No refunds on gift cards\n## Late\nAsk.") == [
        ("Returns > No refunds on gift cards", "## No refunds on gift cards"),
        ("Returns > Late", "Ask."),
    ]
    assert sections("# Closed on Sundays") == [("Closed on Sundays", "# Closed on Sundays")]


@pytest.mark.parametrize(
    "line", ["#hashtag", "####### Seven", "    # indented", "#", "# " + "long " * 50, "\\# escaped"]
)
def test_lines_that_are_not_headings(line):
    assert [name for name, _ in sections(f"{line}\nText.")] == ["Document"]


def test_comments_in_code_are_not_headings():
    text = "# Setup\n```\n# a comment\n~~~\n```\nText.\n# Next\nMore."
    assert [name for name, _ in sections(text)] == ["Setup", "Next"]


def test_pdf_pages_are_sections():
    passages = split("One.\f\fThree.", PDF)
    assert [(p.section, p.page, p.text) for p in passages] == [
        ("Page 1", 1, "One."),
        ("Page 3", 3, "Three."),
    ]
    # Headings cannot be told apart in a PDF.
    assert sections("# One\nText.", PDF) == [("Page 1", "# One\nText.")]


def test_plain_text_is_one_section():
    assert sections("# Not a heading\nText.", TEXT) == [("Document", "# Not a heading\nText.")]


def test_neighbours_share_one_sentence():
    text = " ".join(sentence(n) for n in range(40))
    first, second, *_ = split(text, TEXT)
    assert len(first.text) <= MAX_PASSAGE_LENGTH < len(first.text) + 101
    shared = first.text[-100:]
    assert second.text.startswith(shared) and shared.startswith("Sentence 14")


def test_a_passage_is_never_repeated_whole():
    long = "x" * 900 + "."
    assert [p.text for p in split(f"{long}\n\nShort.\n\n{long}", TEXT)] == [
        f"{long}\n\nShort.",
        f"Short.\n\n{long}",
    ]
    assert [p.text for p in split(f"{long}\n\n{long}", TEXT)] == [long, long]


def test_paragraphs_are_kept_whole_when_possible():
    paragraphs = [" ".join(sentence(p * 10 + n) for n in range(6)) for p in range(4)]
    first, second, *_ = split("\n\n".join(paragraphs), TEXT)
    assert first.text == "\n\n".join(paragraphs[:2])
    assert second.text.startswith(sentence(15) + "\n\n" + sentence(20))


def test_a_passage_never_crosses_a_section():
    long = " ".join(sentence(n) for n in range(30))
    for passage in split(f"# A\n{long}\n# B\nShort.\n# C\n{long}", MARKDOWN):
        assert "#" not in passage.text
    assert "Short." in [p.text for p in split(f"# A\n{long}\n# B\nShort.", MARKDOWN)]


@pytest.mark.parametrize("media_type", MediaType)
def test_nothing_is_lost_and_nothing_is_changed(media_type):
    rng = random.Random(7)  # noqa: S311
    pieces = [
        "word ",
        "a",
        ". ",
        "! ",
        "\n",
        "\n\n",
        "\n# Title\n",
        "\f",
        "x" * 700,
        "?) ",
        "```\n",
    ]
    for _ in range(300):
        text = "".join(rng.choices(pieces, k=rng.randint(1, 120)))
        passages = split(text, media_type)
        covered = set()
        for passage in passages:
            assert passage.text == text[passage.start : passage.end]
            assert 0 < len(passage.text) <= MAX_PASSAGE_LENGTH
            assert passage.text == passage.text.strip()
            covered.update(range(passage.start, passage.end))
        missing = "".join(c for i, c in enumerate(text) if i not in covered)
        if media_type is MARKDOWN:
            missing = missing.replace("# Title", "")
        assert not missing.strip()
        starts = [p.start for p in passages]
        assert starts == sorted(set(starts))


@pytest.mark.parametrize(
    "text",
    [
        "x" * 500_000,
        " " * 499_999 + "x",
        "." * 500_000,
        ". " * 250_000,
        "\n" * 499_999 + "x",
        "# a\n" * 125_000,
        "#" * 500_000,
        "```\n" * 125_000,
        ".'" * 250_000,
    ],
)
def test_the_longest_text_stays_fast(text):
    started = time.monotonic()
    split(text, MARKDOWN)
    assert time.monotonic() - started < 5
