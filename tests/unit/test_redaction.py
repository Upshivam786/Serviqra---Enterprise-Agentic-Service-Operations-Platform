"""What is taken out of a text before a model sees it."""

import pytest

from app.agents.redaction import Redactor

REDACTOR = Redactor(
    case_number="CASE-000012",
    order_number="ORD-1001",
    customer_name="Asha Will-Rao",
    other_names=["Ravi Kumar", "Ravi"],
)


@pytest.mark.parametrize(
    ("text", "cleaned"),
    [
        ("Mail me: asha.rao+shop@example.co.in, thanks", "Mail me: [EMAIL], thanks"),
        ("<a@b.example>", "<[EMAIL]>"),
        ("Write to a.b@c.example. Thanks", "Write to [EMAIL]. Thanks"),
        ("Call +91 98765 43210 today", "Call [PHONE] today"),
        ("or (022) 2345-6789.", "or ([PHONE]."),
        ("9876543210", "[PHONE]"),
        ("Card 4111 1111 1111 1111 was used", "Card [CARD] was used"),
        ("Card 4111-1111-1111-1111", "Card [CARD]"),
        ("378282246310005", "[CARD]"),
        ("id 2c7860ea-ee2d-5b8d-b005-25d0b633195c!", "id [ID]!"),
        ("About CASE-000012 and case-000013", "About [CASE] and [OTHER CASE]"),
        ("ORD-1001, not ORD-1002 or ORD-10011", "[ORDER], not [OTHER ORDER] or [OTHER ORDER]"),
        ("asha  will-rao wrote", "[CUSTOMER] wrote"),
        ("Regards, Asha", "Regards, [CUSTOMER]"),
        ("Ravi Kumar told me, and RAVI too", "[PERSON] told me, and [PERSON] too"),
    ],
)
def test_known_forms_and_names(text, cleaned):
    assert REDACTOR.clean(text) == cleaned


@pytest.mark.parametrize(
    "text",
    [
        "It will arrive in 30 days and cost INR 1,299.00",
        "Ordered on 2026-12-24, twice",
        "I waited 14 days, 3 calls, 2 mails",
        "Travis is not Ravish",
        "",
    ],
)
def test_ordinary_text_stays(text):
    assert REDACTOR.clean(text) == text


def test_only_the_case_own_values_come_back():
    text = "Dear [CUSTOMER], [ORDER] in [CASE]: [EMAIL] [PERSON] [OTHER ORDER]"
    assert REDACTOR.restore(text) == (
        "Dear Asha Will-Rao, ORD-1001 in CASE-000012: [EMAIL] [PERSON] [OTHER ORDER]"
    )
    without = Redactor(case_number="CASE-000012", order_number=None, customer_name="A")
    assert without.restore("[ORDER]") == "[ORDER]"


def test_sample_names_keep_the_word_customer():
    redactor = Redactor(case_number="CASE-000001", order_number=None, customer_name="Customer 1")
    assert redactor.clean("Customer 1 is a customer") == "[CUSTOMER] is a customer"


def test_names_that_are_words_of_ours():
    redactor = Redactor(
        case_number="CASE-000001",
        order_number="ORD-1001",
        customer_name="Phone Order",
        other_names=["customer", "Card", "Person"],
    )
    text = "customer Phone Order, ORD-1001, +91 98765 43210, Card and [Person]"
    assert redactor.clean(text) == "customer [CUSTOMER], [ORDER], [PHONE], [PERSON] and [[PERSON]]"


def test_nothing_personal_is_shown():
    assert "Asha" not in repr(REDACTOR) and "ORD" not in repr(REDACTOR)
