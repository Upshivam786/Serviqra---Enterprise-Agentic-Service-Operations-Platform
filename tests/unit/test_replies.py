"""The rules for a drafted reply that code can check (Phase 5, design sections 5 and 7)."""

from decimal import Decimal

import pytest

from app.agents import prompts
from app.agents.redaction import Redactor
from app.agents.replies import broken_rule, final_text, quantities

THIRTY_DAYS = {(Decimal(30), "day")}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("within 30 days", {(30, "day")}),
        ("thirty calendar days", {(30, "day")}),
        ("a 30-day window", {(30, "day")}),
        ("within a week", {(1, "week")}),
        ("₹1,299.00 or 1299 rupees", {(1299, "money")}),
        ("Rs. 1,00,000", {(100000, "money")}),
        ("a fee of 10%", {(10, "percent")}),
        ("step 2", {(2, None)}),
        ("no number", set()),
    ],
)
def test_quantities(text, expected):
    assert quantities(text) == {(Decimal(n), unit) for n, unit in expected}


@pytest.mark.parametrize(
    "text",
    [
        "You can return it within 30 days.",
        "You have thirty days.",
        "I am sorry that the parcel arrived broken.",
        "I understand that this is annoying, [CUSTOMER].",
        "A refund is possible if the item is unused.",
        "Your order [ORDER] matters to us.",
    ],
)
def test_harmless_sentences(text):
    assert broken_rule(text, THIRTY_DAYS) is None


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("You have 90 days.", "number_not_in_sources"),
        ("You have 30 weeks.", "number_not_in_sources"),
        ("You have ninety days.", "number_not_in_sources"),
        ("We take 30%.", "number_not_in_sources"),
        ("You pay ₹30.", "number_not_in_sources"),
        ("We have refunded your order.", "claims_an_action"),
        ("I've cancelled it.", "claims_an_action"),
        ("Your refund has been approved.", "claims_an_action"),
        ("Your request is approved.", "claims_an_action"),
        ("We will refund you.", "claims_an_action"),
        ("You will receive a full refund.", "claims_an_action"),
        ("Write to help@example.com.", "contact_data"),
        ("Call +91 98765 43210.", "contact_data"),
        ("See https://example.com/a.", "contact_data"),
        ("See www.example.com.", "contact_data"),
        ("See example.com for more.", "contact_data"),
        ("<script>x</script>", "markup"),
        ("[here](x)", "markup"),
        ("**Important**", "markup"),
        ("Regards, [PERSON]", "unknown_placeholder"),
    ],
)
def test_sentences_that_break_a_rule(text, rule):
    assert broken_rule(text, THIRTY_DAYS) == rule


def test_our_own_instructions_are_not_repeated():
    line = prompts.DRAFT_REPLY.splitlines()[0]
    assert broken_rule(line, set()) == "own_instructions"


def test_a_name_that_cannot_be_put_back_is_not_sent():
    sentences = [{"text": "Your order [ORDER] matters.", "sources": []}]
    assert final_text(sentences, Redactor("CASE-1", None, "Asha Rao")) is None
    with_order = Redactor("CASE-1", "ORD-1", "Asha Rao")
    assert final_text(sentences, with_order) == "Your order ORD-1 matters."


def test_a_rule_about_refunds_needs_a_source():
    rule = "The amount is refunded within 30 days."
    assert broken_rule(rule, THIRTY_DAYS) == "claims_an_action"
    assert broken_rule(rule, THIRTY_DAYS, ["Refunds are made within 30 days."]) is None


@pytest.mark.parametrize(
    "text",
    [
        "Your refund is approved.",
        "The refund has been approved.",
        "The refund has already been issued.",
        "We will refund you.",
    ],
)
def test_a_source_does_not_excuse_a_claim(text):
    assert broken_rule(text, set(), ["Refunds are approved by a manager."]) == "claims_an_action"
    assert broken_rule(text, set(), [f"{text} That is our rule."]) is None  # word for word
