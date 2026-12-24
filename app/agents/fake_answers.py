"""The answers of the fake model: made by code from the data alone, always the same."""

import re
from typing import Any

from app.agents.answers import CaseSummary, Classification
from app.models import CaseCategory, CasePriority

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


FAKE_ANSWERS = {Classification: _classification, CaseSummary: _summary}
