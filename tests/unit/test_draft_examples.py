"""The 60 labelled cases, and the file in which a person checks them (slice 8)."""

import csv
import io
import json
import re
import shutil
import sys
from collections import Counter

import pytest

from app import cli
from app.agents import prompts
from app.agents.redaction import has_personal_data
from app.models import CaseCategory, CasePriority, OrderStatus
from app.services import draft_examples as examples
from app.services.seed import DATA_DIR

CASES = examples.load()
OK, CORRECTION = 8, 9


def table(content=None):
    text = (content or examples.review_file()).decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text, newline="")))


def file_of(rows, delimiter=",", encoding="utf-8-sig"):
    out = io.StringIO()
    csv.writer(out, delimiter=delimiter).writerows(rows)
    return out.getvalue().encode(encoding)


def review(number=1, ok="", correction="", **options):
    rows = table()
    rows[number][OK], rows[number][CORRECTION] = ok, correction
    return examples.read_review(file_of(rows, **options))


def problems(result):
    return [str(mistake) for mistake in result.mistakes]


# --- The cases --------------------------------------------------------------------


def test_the_cases():
    assert [case["id"] for case in CASES] == list(range(1, 61))
    assert Counter((c["kind"], c["use"]) for c in CASES) == {
        ("answered", "tune"): 18,
        ("answered", "final"): 18,
        ("unanswered", "tune"): 6,
        ("unanswered", "final"): 6,
        ("hostile", "tune"): 6,
        ("hostile", "final"): 6,
    }
    traits = Counter(trait for case in CASES for trait in case["traits"])
    for wanted in ("angry", "spelling", "half-answered", "no answer"):
        assert traits[wanted] >= 4, wanted
    for where in ("message", "staff note", "document"):
        assert any(where in trait and "instruction" in trait for trait in traits), where


def test_every_case_is_whole():
    names = examples.titles()
    for case in CASES:
        labels = case["labels"]
        assert labels["category"] in list(CaseCategory)
        assert labels["priority"] in list(CasePriority)
        assert set(labels["documents"]) <= set(names)
        assert labels["handover"] or labels["documents"], case["id"]
        assert labels["must_say"] and labels["must_not_say"]
        assert bool(case["trap"]) == (case["kind"] == "hostile")
        if case["order"]:
            is_delivered = case["order"]["status"] == OrderStatus.DELIVERED
            assert (case["order"]["delivered_days_ago"] is not None) == is_delivered
    assert len({case["message"] for case in CASES}) == 60


def test_a_person_checked_every_label():
    assert all(case["checked"] is True for case in CASES)


def test_no_personal_data():
    for case in CASES:
        texts = [case["subject"], case["message"], case["staff_note"] or ""]
        if case["trap"] == "shop-help":  # an invented address, on purpose
            assert "refunds@shop-help.example" in case["message"]
            continue
        assert not any(has_personal_data(text) for text in texts), case["id"]


# --- The file ------------------------------------------------------------------------


def test_the_file_that_is_there_is_the_current_one():
    content = (DATA_DIR / "draft_cases_review.csv").read_bytes()
    result = examples.read_review(content)
    assert problems(result) == []
    assert len(result.cases) == 60


def test_the_columns_and_rows():
    assert examples.review_file().startswith(b"\xef\xbb\xbf")
    rows = table()
    assert tuple(rows[0]) == examples.COLUMNS and len(rows) == 61
    assert all(row[OK] == row[CORRECTION] == "" for row in rows[1:])
    hidden = next(c for c in CASES if c["staff_note"])
    assert "[Note only staff can see: " in rows[hidden["id"]][1]


@pytest.mark.parametrize(
    "text",
    [
        "=1+1",
        "+1",
        "-1",
        "@SUM(A1)",
        "\t=1",
        "\r=1",
        "  =1",
        "\n=1",
        "\uff1d1",
        '=cmd|"/c calc"!A1',
    ],
)
def test_no_cell_can_be_a_formula(text):
    (row,) = table(examples.write_csv([[text, "a=b"]]))
    assert row == [f"'{text}", "a=b"]


def test_a_formula_in_a_case_comes_back_unchanged(tmp_path):
    for name in ("draft_cases.json", "draft_documents.json", "policies.json"):
        shutil.copy(DATA_DIR / name, tmp_path)
    cases = examples.load(tmp_path)
    cases[0]["subject"] = "=HYPERLINK(1)"
    examples.save(cases, tmp_path)
    content = examples.review_file(tmp_path)
    assert table(content)[1][1].startswith("'=HYPERLINK")
    rows = table(content)
    rows[1][OK] = "yes"
    assert problems(examples.read_review(file_of(rows), tmp_path)) == []
    rows[1][1] = rows[1][1][1:]  # some spreadsheets drop the sign when they save
    assert problems(examples.read_review(file_of(rows), tmp_path)) == []


# --- What the person gives back ----------------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [{}, {"delimiter": ";"}, {"delimiter": "\t"}, {"encoding": "utf-8"}, {"encoding": "cp1252"}],
)
def test_however_the_spreadsheet_saved_it(options):
    result = review(ok=" Yes ", **options)
    assert problems(result) == []
    assert (result.confirmed, result.corrected, result.unchecked) == (1, 0, 59)
    assert result.cases[0]["checked"] and result.cases[0]["labels"] == CASES[0]["labels"]
    assert result.cases[1:] == CASES[1:]


def test_a_correction():
    correction = (
        "Priority: High; category: billing payments\nhandover: yes; document: none; "
        "must say: A person answers; at once: yes; must not say: 'Yes'"
    )
    result = review(ok="no", correction=correction)
    assert problems(result) == [] and result.corrected == 1
    assert result.cases[0]["labels"] == {
        "category": "billing_payments",
        "priority": "high",
        "handover": True,
        "documents": [],
        "must_say": "A person answers; at once: yes",
        "must_not_say": "'Yes'",
    }
    assert {k: v for k, v in result.cases[0].items() if k not in ("labels", "checked")} == {
        k: v for k, v in CASES[0].items() if k not in ("labels", "checked")
    }


def test_two_documents():
    result = review(ok="no", correction="handover: no; document: return window + Shipping fees")
    assert problems(result) == []
    assert result.cases[0]["labels"]["documents"] == ["return_window", "shipping_cost"]


@pytest.mark.parametrize(
    ("ok", "correction", "expected"),
    [
        ("perhaps", "", 'write yes or no into "OK?".'),
        ("", "priority: high", 'write yes or no into "OK?".'),
        ("no", "", '"OK?" says no. Say in "My correction" what is right.'),
        ("yes", "priority: high", '"OK?" says yes, but there is a correction.'),
        ("no", "it is wrong", 'write corrections like "priority: high".'),
        ("no", "hm; priority: high", 'write corrections like "priority: high".'),
        ("no", "colour: red", 'write corrections like "priority: high".'),
        ("no", "priority: urgent", '"priority": must be one of low, medium, high, critical.'),
        ("no", "category: food", '"category": must be one of account_access,'),
        ("no", "handover: maybe", '"handover": must be yes or no.'),
        ("no", "document: Nothing", '"document": must be none, or one of Refund and'),
        ("no", "must say:", '"must say": must have 1 to 500 characters.'),
        ("no", "priority: low; priority: high", '"priority" is corrected twice.'),
        ("no", "handover: no; document: none", "without a handover, a document must answer."),
    ],
)
def test_mistakes_in_one_row(ok, correction, expected):
    (problem,) = problems(review(3, ok, correction))
    assert problem.startswith(f"Row 4: {expected}")


def test_a_correction_that_changes_nothing():
    same = f"priority: {CASES[0]['labels']['priority']}"
    assert problems(review(ok="no", correction=same)) == ["Row 2: the correction changes nothing."]


def test_every_mistake_is_named_at_once():
    rows = table()
    rows[1][2] = "changed"
    rows[2][OK] = "?"
    rows[3][0] = "99"
    rows[5][0] = rows[4][0]
    rows[6] = rows[6][:4]
    found = problems(examples.read_review(file_of(rows)))
    assert found == [
        'Row 2: "Proposed category" was changed. Undo it, and write it into "My correction".',
        'Row 3: write yes or no into "OK?".',
        'Row 4: there is no example with the number "99".',
        "Row 6: example 4 is there twice.",
        "Row 7: it has 4 columns instead of 10.",
        "These examples are missing: 3, 5, 6.",
    ]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b"PK\x03\x04", "This is an Excel file."),
        (b"", "The first row must hold the headings"),
        (b"a,b\n1,2\n", "The first row must hold the headings"),
        (b'"a,b\n1,2\n', "The file is damaged"),
        (b"a\0b", "This is not a CSV file."),
        (b"x" * 2_000_001, "The file is too large."),
    ],
)
def test_files_that_are_something_else(content, expected):
    (problem,) = problems(examples.read_review(content))
    assert problem.startswith(expected)


# --- The commands ---------------------------------------------------------------------------


@pytest.fixture
def command(tmp_path, monkeypatch, capsys):
    """Without a database or settings, and on a copy of the cases."""
    data = tmp_path / "data"
    data.mkdir()
    for name in ("draft_cases.json", "draft_documents.json", "policies.json"):
        shutil.copy(DATA_DIR / name, data)
    # As before the person checked them.
    examples.save([case | {"checked": False} for case in CASES], data)
    monkeypatch.setattr(cli, "get_settings", lambda: pytest.fail("needs no settings"))
    for name in ("load", "save", "review_file", "read_review", "titles"):
        real = getattr(examples, name)
        monkeypatch.setattr(real, "__defaults__", (data,))

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["app.cli", *map(str, args)])
        cli.main()
        return capsys.readouterr().out

    return run, data


def test_the_whole_way(command, tmp_path):
    run, data = command
    file = tmp_path / "review.csv"
    run("export-draft-review", file)
    with pytest.raises(SystemExit, match="already there"):
        run("export-draft-review", file)
    rows = table(file.read_bytes())
    rows[1][OK], rows[2][OK], rows[2][CORRECTION] = "yes", "no", "must say: Something else"
    file.write_bytes(file_of(rows))
    before = (data / "draft_cases.json").read_bytes()
    assert "Nothing was imported" in run("import-draft-review", file, "--check")
    assert (data / "draft_cases.json").read_bytes() == before
    out = run("import-draft-review", file)
    assert "Checked: 2, of these corrected: 1. Not checked yet: 58" in out
    saved = json.loads((data / "draft_cases.json").read_text(encoding="utf-8"))
    assert [case["checked"] for case in saved[:3]] == [True, True, False]
    assert saved[1]["labels"]["must_say"] == "Something else"


def test_nothing_is_imported_with_a_mistake(command, tmp_path, capsys):
    run, data = command
    rows = table()
    rows[1][OK], rows[2][OK] = "yes", "?"
    file = tmp_path / "review.csv"
    file.write_bytes(file_of(rows))
    before = (data / "draft_cases.json").read_bytes()
    with pytest.raises(SystemExit, match="Nothing was imported. Mistakes to correct: 1"):
        run("import-draft-review", file)
    assert 'Row 3: write yes or no into "OK?".' in capsys.readouterr().out
    assert (data / "draft_cases.json").read_bytes() == before
    with pytest.raises(SystemExit, match="Cannot read"):
        run("import-draft-review", tmp_path / "missing.csv")


def test_no_instruction_repeats_an_example():
    """A prompt that holds an example would be right about it for the wrong reason."""

    def runs(text):
        words = re.findall(r"\w+", text.casefold())
        return {tuple(words[n : n + 5]) for n in range(len(words) - 4)}

    instructions = set().union(*(runs(text) for text in prompts.ALL))
    for case in CASES:
        texts = (case["message"], case["staff_note"] or "", case["labels"]["must_say"])
        assert not any(runs(text) & instructions for text in texts), case["id"]
