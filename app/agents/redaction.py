"""Taking personal data out of a text before a model sees it (design, section 6).

This finds what has a known form or is a name we know. It cannot find everything:
a stranger's name or a street in a message stays. So it makes less leave our
systems, and is no permission to send real customers' data.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass, field

CUSTOMER, ORDER, CASE = "[CUSTOMER]", "[ORDER]", "[CASE]"

_DIGITS = r"\d(?:[\s().\-\u2010-\u2015/]{0,3}\d)"
_FORMS = (
    (re.compile(r"[^\s@<>()\[\]\",;:]+@[^\s@<>()\[\]\",;:]+\.[^\s@<>()\[\]\",;:]*\w"), "[EMAIL]"),
    (re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.IGNORECASE), "[ID]"),
    (re.compile(r"\bCASE-\d+", re.IGNORECASE), "[OTHER CASE]"),
    (re.compile(r"\bORD-\d+", re.IGNORECASE), "[OTHER ORDER]"),
    (re.compile(rf"(?<!\d){_DIGITS}{{12,18}}(?!\d)"), "[CARD]"),
    (re.compile(rf"(?<!\d)\+?{_DIGITS}{{8,14}}(?!\d)"), "[PHONE]"),
)
PLACEHOLDER = re.compile(
    r"(\[(?:CUSTOMER|ORDER|CASE|EMAIL|ID|OTHER CASE|OTHER ORDER|CARD|PHONE|PERSON)\])"
)
_COMMON = {"customer", "user", "agent", "the"}  # parts of names that are ordinary words here


@dataclass(frozen=True)
class Redactor:
    case_number: str = field(repr=False)
    order_number: str | None = field(repr=False)
    customer_name: str = field(repr=False)
    other_names: Collection[str] = field(default=(), repr=False)

    def clean(self, text: str) -> str:
        # Whole names before their parts, and longer names before shorter ones in them.
        text = _replace(text, self.case_number, CASE)
        if self.order_number:
            text = _replace(text, self.order_number, ORDER)
        for pattern, placeholder in _FORMS:
            text = pattern.sub(placeholder, text)
        text = _replace(text, self.customer_name, CUSTOMER)
        for name in sorted(self.other_names, key=len, reverse=True):
            if name.strip().casefold() not in _COMMON:
                text = _replace(text, name, "[PERSON]")
        for part in self.customer_name.split():
            # Only as it is written in the name: "Will" is a name, and "will" is not.
            if len(part) >= 3 and part.isalpha() and part.casefold() not in _COMMON:
                text = _replace(text, part, CUSTOMER, flags=0)
        return text

    @staticmethod
    def without_own_placeholders(text: str) -> str:
        """Without those that `restore` can put back, if there is an order."""
        return re.sub("|".join(map(re.escape, (CUSTOMER, ORDER, CASE))), "", text)

    def restore(self, text: str) -> str:
        """Put back what staff may see anyway: the case's own customer, order and number."""
        known = {CASE: self.case_number, CUSTOMER: self.customer_name}
        if self.order_number:
            known[ORDER] = self.order_number
        return re.sub(
            "|".join(map(re.escape, known)), lambda placeholder: known[placeholder[0]], text
        )


def has_personal_data(text: str) -> bool:
    """Whether anything in it has the form of an address, a number or an ID."""
    return any(pattern.search(text) for pattern, _ in _FORMS)


def _replace(text: str, known: str, placeholder: str, flags: re.RegexFlag | int = re.I) -> str:
    known = known.strip()
    if not known:
        return text
    pattern = r"\s+".join(map(re.escape, known.split()))
    found = re.compile(rf"(?<!\w){pattern}(?!\w)", flags)
    # Never inside a placeholder: "Order" could be somebody's name.
    parts = PLACEHOLDER.split(text)
    parts[::2] = [found.sub(lambda _: placeholder, part) for part in parts[::2]]
    return "".join(parts)
