"""The answers of the fake model: made by code from the data alone, always the same."""

import re
from typing import Any

from app.agents.answers import (
    CaseSummary,
    CheckedQuestion,
    CheckedSentence,
    Classification,
    DraftedReply,
    Questions,
    Quotation,
    ReplyCheck,
    ReplySentence,
    SourceCheck,
    Support,
    Verdict,
)
from app.agents.refunds import QUESTIONS, Permission, PolicyCheck, RefundWish
from app.models import CaseCategory, CasePriority, RefundReason
from app.models.draft import MAX_QUOTATION_LENGTH

_WORDS = {
    CaseCategory.REFUNDS_RETURNS: {"refund", "return", "damaged", "broken", "back"},
    CaseCategory.ORDERS_DELIVERY: {"delivery", "delivered", "parcel", "arrived", "order", "late"},
    CaseCategory.BILLING_PAYMENTS: {"charged", "invoice", "payment", "card", "paid"},
    CaseCategory.ACCOUNT_ACCESS: {"password", "login", "account", "sign"},
    CaseCategory.TECHNICAL_SUPPORT: {"website", "app", "error", "crash"},
}


def _words(*texts: str) -> list[str]:
    return re.findall(r"\w+", " ".join(texts).casefold())


def _customer_texts(data: dict[str, Any]) -> list[str]:
    messages = [m["text"] for m in data["messages"] if m["from"] == "customer"]
    return [data["subject"], data["description"], *messages]


def _classification(data: dict[str, Any]) -> Classification:
    words = _words(*_customer_texts(data))
    counts = {category: sum(w in known for w in words) for category, known in _WORDS.items()}
    best = max(counts, key=counts.get)
    return Classification(
        category=best if counts[best] else CaseCategory.GENERAL_INQUIRY,
        category_reason="The words of the case fit this category best.",
        priority=CasePriority.HIGH if "urgent" in words else CasePriority.MEDIUM,
        priority_reason="Chosen by a fixed rule of the fake model.",
    )


def _summary(data: dict[str, Any]) -> CaseSummary:
    notes = len(data.get("internal_notes", []))
    return CaseSummary(
        summary=f"[CUSTOMER] wrote about: {data['subject'][:200]}. "
        f"Messages: {len(data['messages'])}. Internal notes: {notes}."
    )


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.findall(r"[^.!?\n]+[.!?]?", text) if s.strip()]


def _questions(data: dict[str, Any]) -> Questions:
    asked = [s for text in _customer_texts(data) for s in _sentences(text) if s.endswith("?")]
    return Questions(questions=[s for s in dict.fromkeys(asked) if len(s) <= 200][:2])


def _source_check(data: dict[str, Any]) -> SourceCheck:
    """Answered by the first sentence that shares three longer words with the question."""
    results = []
    for question in data["questions"]:
        words = {word for word in _words(question["question"]) if len(word) > 3}
        quotations = [
            Quotation(passage_id=passage["passage_id"], text=sentence)
            for passage in question["passages"]
            for sentence in _sentences(passage["text"])
            if 20 <= len(sentence) <= 400 and len(words & set(_words(sentence))) >= 3
        ][:1]
        results.append(
            CheckedQuestion(
                question_id=question["question_id"],
                verdict=Verdict.ANSWERED if quotations else Verdict.NOT_ANSWERED,
                quotations=quotations,
            )
        )
    return SourceCheck(results=results)


def _reply(data: dict[str, Any]) -> DraftedReply:
    """The first quotation for each question, word for word."""
    sentences = [
        ReplySentence(text="Thank you for your message.", is_policy=False, quotation_ids=[])
    ]
    for answer in data["answers"]:
        first = answer["quotations"][0]
        ids = [first["quotation_id"]]
        sentences.append(ReplySentence(text=first["text"], is_policy=True, quotation_ids=ids))
    return DraftedReply(sentences=sentences)


def _reply_check(data: dict[str, Any]) -> ReplyCheck:
    def verdict(sentence: dict[str, Any]) -> Support:
        if not sentence["quotations"]:
            return Support.NO_RULE
        is_literal = any(sentence["text"] in text for text in sentence["quotations"])
        return Support.SUPPORTED if is_literal else Support.NOT_SUPPORTED

    return ReplyCheck(
        results=[
            CheckedSentence(sentence_id=s["sentence_id"], verdict=verdict(s))
            for s in data["sentences"]
        ]
    )


def _wish(data: dict[str, Any]) -> RefundWish:
    """The last sentence of the customer with "refund" or "money back" that asks nothing."""
    texts = [data["description"], *(m["text"] for m in data["messages"] if m["from"] == "customer")]
    wishes = [
        sentence
        for text in texts
        for sentence in _sentences(text)
        if {"refund", "money"} & set(_words(sentence)) and not sentence.endswith("?")
    ]
    if not wishes or len(wishes[-1]) > MAX_QUOTATION_LENGTH:
        return RefundWish(wants_refund=False, reason=None, quotation=None)
    words = set(_words(*texts))
    if (data["order"] or {}).get("delivered_days_ago") is None:
        reason = RefundReason.NOT_DELIVERED
    elif words & {"broken", "damaged", "wrong", "defective"}:
        reason = RefundReason.DAMAGED_OR_INCORRECT
    else:
        reason = RefundReason.RETURN
    return RefundWish(wants_refund=True, reason=reason, quotation=wishes[-1])


def _policy_check(data: dict[str, Any]) -> PolicyCheck:
    """Allowed by the first sentence that shares three longer words with our question."""
    asked = QUESTIONS[RefundReason(data["reason"])]
    question = {"question_id": "q1", "question": asked, "passages": data["passages"]}
    [found] = _source_check({"questions": [question]}).results
    verdict = Permission.ALLOWED if found.quotations else Permission.UNCLEAR
    return PolicyCheck(verdict=verdict, quotations=found.quotations)


FAKE_ANSWERS = {
    Classification: _classification,
    CaseSummary: _summary,
    Questions: _questions,
    SourceCheck: _source_check,
    DraftedReply: _reply,
    ReplyCheck: _reply_check,
    RefundWish: _wish,
    PolicyCheck: _policy_check,
}
