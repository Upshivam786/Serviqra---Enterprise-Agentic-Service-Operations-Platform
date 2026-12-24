"""What a drafted reply may say (design, sections 5 and 7), whatever the model claims.

They refuse too much rather than too little: a refused reply only means that a
person writes it. They cannot prove that a sentence is true. That is why a
second call checks it, and a person decides.
"""

import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from app.agents import prompts
from app.agents.answers import DraftedReply, ReplyCheck, Support
from app.agents.redaction import PLACEHOLDER, Redactor, has_personal_data
from app.models.case import MAX_TEXT_LENGTH
from app.services.chat_errors import UnusableAnswerError
from app.services.chat_request import DATA_NOTICE

MAX_REPLY_LENGTH = 3000
# Room for the names that are put back, and for the line that names the sources.
MAX_FINAL_LENGTH = MAX_TEXT_LENGTH - 1000

_NUMBER_WORDS = {
    word: number
    for words, numbers in (
        ("two three four five six seven eight nine ten eleven twelve thirteen", range(2, 14)),
        ("fourteen fifteen sixteen seventeen eighteen nineteen", range(14, 20)),
        ("twenty thirty forty fifty sixty seventy eighty ninety hundred", range(20, 101, 10)),
        ("thousand", [1000]),
    )
    for word, number in zip(words.split(), numbers, strict=True)
}
_UNIT = r"(minute|hour|day|week|month|year)s?\b"
_FILLER = r"(?:[\s-]+(?:calendar|business|working|full|more))*[\s-]+"
_WORDS = "|".join(_NUMBER_WORDS)
_MONEY = r"(?:inr|rs\.?|rupees?|usd|eur|dollars?|euros?|[₹$€£])"
_QUANTITY = re.compile(
    rf"(?P<money>{_MONEY}\s*)?(?P<number>\d+(?:[.,]\d+)*|\b(?:{_WORDS})\b)"
    rf"(?:(?P<percent>\s*(?:%|percent\b))|(?P<after>\s*{_MONEY}(?!\w))|{_FILLER}{_UNIT})?"
)
_ONE = re.compile(rf"\b(?:an?|one){_FILLER}{_UNIT}")

_DONE = (
    "approved|refunded|cancell?ed|issued|processed|closed|escalated|credited|shipped|replaced"
    "|granted|accepted|arranged|initiated|waived|extended|reimbursed|compensated|confirmed|rejected"
)
# This workflow did nothing and decided nothing, so no reply may say or promise it.
_CLAIMS = re.compile(
    rf"\b(?:i|we)(?:['\u2019]ve|\s+have)?(?:\s+\w+)?\s+(?:{_DONE}|sent|changed|updated)\b"
    rf"|\byour\b(?:\s+\w+){{0,4}}\s+(?:is|are|was|were|be|being|gets?|got)"
    rf"(?:\s+\w+){{0,2}}\s+(?:{_DONE})\b"
    rf"|\b(?:has|have|had)(?:\s+\w+)?\s+been(?:\s+\w+)?\s+(?:{_DONE})\b"
    r"|\b(?:i|we)(?:['\u2019]ll|\s+(?:will|shall|can|promise|guarantee))\b.*"
    r"\b(?:refund|replace|credit|compensat|waive|reimburs|cancel)"
    r"|\byou(?:['\u2019]ll|\s+will)\s+(?:\w+\s+)?(?:get|receive)\b.*"
    r"\b(?:refund|replacement|credit|compensation|money)",
    re.IGNORECASE,
)
# "The amount is refunded within 7 days" is a rule if a source says so, and a claim otherwise.
_RULE_OR_CLAIM = re.compile(
    rf"\b(?:the|this|that|it)\b(?:\s+\w+){{0,4}}\s+(?:is|are|was|were|be|being|gets?|got)"
    rf"(?:\s+\w+){{0,2}}\s+(?:{_DONE})\b",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"https?:|www\.|\b[a-z0-9-]+\.[a-z]{2,}\b(?!\.)", re.IGNORECASE)
_MARKUP = re.compile(r"<\s*[/!a-z]|&#?\w+;|\]\(|```|\*\*|^\s*#|^\s*sources?\s*:", re.IGNORECASE)
_COPIED_WORDS = 8


@dataclass(frozen=True)
class Source:
    """A checked quotation, as the model sees it: without personal data."""

    label: str
    question: int
    title: str = field(repr=False)
    text: str = field(repr=False)


def quantities(text: str) -> set[tuple[Decimal, str | None]]:
    """Every number with its unit, so that 30 days is neither 90 days nor 30 weeks."""
    text = unicodedata.normalize("NFKC", text).casefold()
    found: set[tuple[Decimal, str | None]] = set()
    for match in _QUANTITY.finditer(text):
        written = match["number"]
        if written in _NUMBER_WORDS:
            number = Decimal(_NUMBER_WORDS[written])
        else:
            try:
                number = Decimal(re.sub(r",(?=\d{2,3}(?:\D|$))", "", written))
            except InvalidOperation:  # such as 1.2.3, which no source needs
                number = Decimal(-1)
        is_money = match["money"] or match["after"]
        unit = "money" if is_money else "percent" if match["percent"] else match[5]
        found.add((number, unit))
    return found | {(Decimal(1), match[1]) for match in _ONE.finditer(text)}


def _order_quantities(order: dict[str, Any] | None) -> set[tuple[Decimal, str | None]]:
    if order is None:
        return set()
    days = order["delivered_days_ago"]
    return quantities(order["amount"]) | ({(Decimal(days), "day")} if days is not None else set())


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def _runs(text: str) -> set[tuple[str, ...]]:
    words = _words(text)
    return {tuple(words[n : n + _COPIED_WORDS]) for n in range(len(words) - _COPIED_WORDS + 1)}


_INSTRUCTIONS = _runs(DATA_NOTICE).union(*(_runs(text) for text in prompts.ALL))


def broken_rule(
    text: str, allowed: Collection[tuple[Decimal, str | None]], quotations: Sequence[str] = ()
) -> str | None:
    """Which rule one sentence breaks. Names and numbers of the case are still placeholders."""
    if PLACEHOLDER.sub("", text) != Redactor.without_own_placeholders(text):
        return "unknown_placeholder"  # what it stands for is not known, so it cannot be put back
    if has_personal_data(text) or _ADDRESS.search(text):
        return "contact_data"
    if _MARKUP.search(text):
        return "markup"
    plain = unicodedata.normalize("NFKC", text)
    is_quoted = any(text in quotation for quotation in quotations)
    if not is_quoted and _CLAIMS.search(plain):
        return "claims_an_action"
    if not quotations and _RULE_OR_CLAIM.search(plain):
        return "claims_an_action"
    if _runs(text) & _INSTRUCTIONS:
        return "own_instructions"
    numbers = {number for number, _ in allowed}
    for number, unit in quantities(text):
        if (number, unit) not in allowed and (unit is not None or number not in numbers):
            return "number_not_in_sources"
    return None


def checked_sentences(
    answer: DraftedReply, sources: Sequence[Source], order: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """The sentences with the positions of their sources. Raises if any rule is broken."""
    by_label = {source.label: n for n, source in enumerate(sources)}
    if sum(len(sentence.text) + 1 for sentence in answer.sentences) > MAX_REPLY_LENGTH:
        raise UnusableAnswerError("too_long")
    of_order = _order_quantities(order)
    sentences = []
    for sentence in answer.sentences:
        if not set(sentence.quotation_ids) <= set(by_label):
            raise UnusableAnswerError("unknown_quotation")
        if sentence.is_policy and not sentence.quotation_ids:
            raise UnusableAnswerError("policy_without_quotation")
        cited = sorted({by_label[label] for label in sentence.quotation_ids})
        allowed = of_order.union(*(quantities(sources[n].text) for n in cited))
        rule = broken_rule(sentence.text, allowed, [sources[n].text for n in cited])
        if rule:
            raise UnusableAnswerError(rule)
        sentences.append({"text": sentence.text, "sources": cited})
    used = {sources[n].question for sentence in sentences for n in sentence["sources"]}
    if used != {source.question for source in sources}:
        raise UnusableAnswerError("question_left_out")
    return sentences


def is_supported(sentences: Sequence[dict[str, Any]], answer: ReplyCheck) -> bool:
    """A sentence with a source must follow from it. One without must not state any rule."""
    results = {result.sentence_id: result.verdict for result in answer.results}
    if len(results) != len(answer.results) or set(results) != {
        sentence_label(n) for n in range(len(sentences))
    }:
        raise UnusableAnswerError("wrong_sentences")
    return all(
        results[sentence_label(n)]
        is (Support.SUPPORTED if sentence["sources"] else Support.NO_RULE)
        for n, sentence in enumerate(sentences)
    )


def sentence_label(n: int) -> str:
    return f"s{n + 1}"


def final_text(sentences: Sequence[dict[str, Any]], redactor: Redactor) -> str | None:
    """One line for each sentence, which is how its citations find it. None if it cannot be sent."""
    lines = [" ".join(redactor.restore(sentence["text"]).split()) for sentence in sentences]
    text = "\n".join(lines)
    is_whole = not PLACEHOLDER.search(text)  # an [ORDER] in a case without one
    return text if is_whole and len(text) <= MAX_FINAL_LENGTH else None
