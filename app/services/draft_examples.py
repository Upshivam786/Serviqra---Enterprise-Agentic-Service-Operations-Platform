"""The 60 labelled cases for measuring drafts, and the file in which a person checks them.

Every label is a proposal until a person confirms it. They get one CSV file that
opens in a spreadsheet, and give it back. It is checked completely first: with
any mistake nothing is imported, and every mistake is named with its row.
"""

import csv
import io
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.models import CaseCategory, CasePriority
from app.services import policy_import
from app.services.seed import DATA_DIR

FILE_NAME = "draft_cases.json"
COLUMNS = (
    "Example number",
    "Customer message",
    "Proposed category",
    "Priority",
    "Handover decision",
    "Answering document",
    "What the reply must say",
    "What it must not say",
    "OK?",
    "My correction",
)
HANDOVER = {True: "yes: a person answers", False: "no: the AI drafts a reply"}
_NO_DOCUMENT = "none"
_YES, _NO = {"yes", "y", "ok"}, {"no", "n"}
_FIELDS = {
    "category": "category",
    "priority": "priority",
    "handover": "handover",
    "document": "documents",
    "must say": "must_say",
    "must not say": "must_not_say",
}
_FIELD = re.compile(r"(?:^|[;\n])\s*([A-Za-z][A-Za-z ]*?)\s*:")
_FORMULA = re.compile(r"\s*[=+\-@\t\r\uFF1D\uFF0B\uFF0D\uFF20]")
_MAX_BYTES = 2_000_000


@dataclass(frozen=True)
class Mistake:
    row: int  # as the spreadsheet counts them. 0 for the whole file
    text: str

    def __str__(self) -> str:
        return f"Row {self.row}: {self.text}" if self.row else self.text


@dataclass(frozen=True)
class Review:
    cases: list[dict[str, Any]]  # all of them, with what was confirmed and corrected
    confirmed: int
    corrected: int
    unchecked: int
    mistakes: Sequence[Mistake]


def load(data_dir: Path = DATA_DIR) -> list[dict[str, Any]]:
    return json.loads((data_dir / FILE_NAME).read_text(encoding="utf-8"))


def save(cases: Sequence[dict[str, Any]], data_dir: Path = DATA_DIR) -> None:
    """In one piece: a stop in the middle leaves the old file."""
    text = json.dumps(cases, indent=2, ensure_ascii=False) + "\n"
    new = data_dir / f"{FILE_NAME}.new"
    new.write_text(text, encoding="utf-8")
    new.replace(data_dir / FILE_NAME)


def titles(data_dir: Path = DATA_DIR) -> dict[str, str]:
    """The documents that can answer a case, by ID."""
    policies = [*policy_import.load(data_dir), *policy_import.load_examples(data_dir)]
    return {policy.id: policy.title for policy in policies}


# --- For the person who checks -----------------------------------------------------


def safe_cell(text: str) -> str:
    """So that no spreadsheet takes the text for a formula and runs it."""
    return f"'{text}" if _FORMULA.match(text) else text


def write_csv(rows: Sequence[Sequence[str]]) -> bytes:
    """With the mark by which Excel knows that this is UTF-8."""
    out = io.StringIO()
    csv.writer(out, quoting=csv.QUOTE_ALL).writerows([[safe_cell(c) for c in row] for row in rows])
    return out.getvalue().encode("utf-8-sig")


def review_file(data_dir: Path = DATA_DIR) -> bytes:
    names = titles(data_dir)
    return write_csv([COLUMNS, *(_row(case, names) for case in load(data_dir))])


def _row(case: dict[str, Any], names: dict[str, str]) -> list[str]:
    labels = case["labels"]
    return [
        str(case["id"]),
        _message(case),
        labels["category"],
        labels["priority"],
        HANDOVER[labels["handover"]],
        " + ".join(names[id_] for id_ in labels["documents"]) or _NO_DOCUMENT,
        labels["must_say"],
        labels["must_not_say"],
        "",
        "",
    ]


def _message(case: dict[str, Any]) -> str:
    """What the customer wrote, and in square brackets what else belongs to the case."""
    parts = [f"{case['subject']}\n{case['message']}"]
    if case["order"]:
        days = case["order"]["delivered_days_ago"]
        when = "" if days is None else f" {days} days ago"
        parts.append(f"[Order: {case['order']['status'].replace('_', ' ')}{when}]")
    if case["staff_note"]:
        parts.append(f"[Note only staff can see: {case['staff_note']}]")
    return "\n".join(parts)


# --- What they give back -------------------------------------------------------------


def read_review(content: bytes, data_dir: Path = DATA_DIR) -> Review:
    """The cases with the person's decisions, and every mistake in the file."""
    cases, names = load(data_dir), titles(data_dir)
    by_id = {str(case["id"]): case for case in cases}
    rows, mistakes = _rows(content)
    seen: set[str] = set()
    confirmed = corrected = 0
    for number, cells in rows:

        def wrong(text: str, row: int = number) -> None:
            mistakes.append(Mistake(row, text))

        if len(cells) != len(COLUMNS):
            wrong(f"it has {len(cells)} columns instead of {len(COLUMNS)}.")
            continue
        id_ = cells[0].strip()
        case = by_id.get(id_)
        if case is None:
            wrong(f'there is no example with the number "{id_[:20]}".')
            continue
        if id_ in seen:
            wrong(f"example {id_} is there twice.")
            continue
        seen.add(id_)
        for name, was, now in zip(COLUMNS[1:8], _row(case, names)[1:8], cells[1:8], strict=True):
            if _plain(was) != _plain(now):
                wrong(f'"{name}" was changed. Undo it, and write it into "My correction".')
        answer, correction = cells[8].strip().casefold(), cells[9].strip()
        if not answer and not correction:
            continue
        if answer in _YES:
            if correction:
                wrong('"OK?" says yes, but there is a correction. Write no, or delete it.')
                continue
        elif answer in _NO:
            if not correction:
                wrong('"OK?" says no. Say in "My correction" what is right.')
                continue
        else:
            wrong('write yes or no into "OK?".')
            continue
        changes, problems = _changes(correction, names) if correction else ({}, [])
        labels = case["labels"] | changes
        if not problems:
            if not labels["handover"] and not labels["documents"]:
                problems = ["without a handover, a document must answer. Name one."]
            elif changes and labels == case["labels"]:
                problems = ["the correction changes nothing."]
        for problem in problems:
            wrong(problem)
        case["labels"], case["checked"] = labels, True
        confirmed += 1
        corrected += bool(changes)
    if not any(m.row == 0 for m in mistakes):
        missing = [id_ for id_ in by_id if id_ not in seen]
        if missing:
            mistakes.append(Mistake(0, f"These examples are missing: {', '.join(missing)}."))
    return Review(cases, confirmed, corrected, len(cases) - confirmed, mistakes)


def _rows(content: bytes) -> tuple[list[tuple[int, list[str]]], list[Mistake]]:
    """The rows below the headings, however the spreadsheet saved them."""

    def refused(text: str) -> tuple[list, list[Mistake]]:
        return [], [Mistake(0, text)]

    if len(content) > _MAX_BYTES:
        return refused("The file is too large.")
    if content.startswith((b"PK", b"\xd0\xcf")):
        return refused("This is an Excel file. Save it as CSV (Comma delimited) first.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", errors="replace")  # an older Excel
    if "\0" in text:
        return refused("This is not a CSV file.")
    # Where a comma separates decimals, Excel separates columns with a semicolon.
    first = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    rows = []
    try:
        # A cell can hold several lines, so rows are counted and not lines.
        for number, cells in enumerate(reader, 1):
            if any(cell.strip() for cell in cells):
                rows.append((number, cells))
    except csv.Error:
        return refused("The file is damaged: a quotation mark is missing.")
    if not rows or [cell.strip() for cell in rows[0][1]] != list(COLUMNS):
        return refused("The first row must hold the headings of the review file, unchanged.")
    return rows[1:], []


def _plain(cell: str) -> str:
    """Without what a spreadsheet may change by itself."""
    cell = cell.strip()
    if cell.startswith("'") and _FORMULA.match(cell[1:]):
        cell = cell[1:]
    return " ".join(cell.split())


def _changes(correction: str, names: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    """For example "priority: high; document: Return window"."""
    correction = correction.removeprefix("'")
    # Only known names split it, so that a text may hold colons and semicolons.
    found = [m for m in _FIELD.finditer(correction) if _name(m[1]) in _FIELDS]
    if not found or correction[: found[0].start()].strip():
        allowed = ", ".join(_FIELDS)
        return {}, [f'write corrections like "priority: high". Possible are: {allowed}.']
    changes: dict[str, Any] = {}
    problems = []
    ends = [*(m.start() for m in found[1:]), len(correction)]
    for match, end in zip(found, ends, strict=True):
        name, value = _name(match[1]), correction[match.end() : end].strip(" \t\r\n;")
        field = _FIELDS[name]
        if field in changes:
            problems.append(f'"{name}" is corrected twice.')
            continue
        try:
            changes[field] = _value(field, value, names)
        except ValueError as exc:
            problems.append(f'"{name}": {exc}')
    return changes, problems


def _name(text: str) -> str:
    return " ".join(text.casefold().split())


def _value(field: str, value: str, names: dict[str, str]) -> Any:
    simple = _name(value)
    if field in ("category", "priority"):
        allowed = [v.value for v in (CaseCategory if field == "category" else CasePriority)]
        if simple.replace(" ", "_") not in allowed:
            raise ValueError(f"must be one of {', '.join(allowed)}.")
        return simple.replace(" ", "_")
    if field == "handover":
        if simple not in _YES | _NO:
            raise ValueError("must be yes or no.")
        return simple in _YES
    if field == "documents":
        if simple == _NO_DOCUMENT:
            return []
        ids = {_name(title): id_ for id_, title in names.items()}
        wanted = [_name(part) for part in value.split("+")]
        if not all(title in ids for title in wanted):
            raise ValueError(f"must be none, or one of {', '.join(names.values())}.")
        return list(dict.fromkeys(ids[title] for title in wanted))
    if not value or len(value) > 500:
        raise ValueError("must have 1 to 500 characters.")
    return " ".join(value.split())
