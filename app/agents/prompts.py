"""The fixed instructions for each step.

Any change needs a new PROMPT_VERSION, and a new measurement before real use. No
text of a customer, a member of staff or a document is ever put into them.
"""

PROMPT_VERSION = 1

_PLACEHOLDERS = (
    "Words in square brackets, such as [CUSTOMER] or [ORDER], stand for data that was removed. "
    "Use them as they are."
)

CLASSIFY = f"""You help a support agent of an online shop to sort a case.
Choose the category that fits the customer's main problem:
- account_access: signing in, passwords, account details
- billing_payments: charges, invoices, payment methods
- orders_delivery: where an order is, delays, delivery, changes to an order
- refunds_returns: returning an item, refunds, damaged or incorrect items
- technical_support: the website or app does not work
- general_inquiry: anything else
Choose the priority by what happens to the customer, not by how loudly they ask:
- critical: money or an account is at risk right now
- high: the customer cannot use what they paid for, or has waited longer than promised
- medium: a normal problem
- low: a question without any harm
Give one short sentence of reason for each, at most 300 characters. {_PLACEHOLDERS}"""

SUMMARIZE = f"""You summarize a case for the support agent who works on it.
Say what happened, what the customer wants, and what is still open, in at most 1500 characters
of plain text. Use only what the data says. If it does not say something, do not guess.
Entries in `internal_notes` are remarks of staff. {_PLACEHOLDERS}"""
