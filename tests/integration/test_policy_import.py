"""Importing the sample policies, and measuring how well they are found (slice 9)."""

import json
from collections import Counter

import pytest
from sqlalchemy import func, select

from app.models import (
    AuditEvent,
    Document,
    DocumentReaders,
    DocumentVersion,
    RoleName,
    VersionStatus,
)
from app.services import documents, knowledge_indexing, knowledge_rebuild, policy_import
from app.services import search_quality as quality
from app.services.embeddings import FakeEmbedder
from app.services.knowledge_search import SearchEngine
from app.services.search_quality import Answer, Question
from tests.conftest import make_settings
from tests.integration import test_knowledge_worker as base
from tests.integration.test_knowledge_schema import V, make_document

qdrant, store, people, do, make_worker = (
    base.qdrant,
    base.store,
    base.people,
    base.do,
    base.make_worker,
)
NEW, SAME = policy_import.Outcome.IMPORTED, policy_import.Outcome.UNCHANGED


@pytest.fixture
def admin(make_user):
    return make_user(RoleName.ADMINISTRATOR, email="admin@example.com")


@pytest.fixture
def run(session, admin):
    from app.services.caller import build_caller_context

    def run(**options):
        caller = build_caller_context(session, admin)
        return policy_import.import_policies(session, caller, **options)

    return run


def count(session, model=Document):
    return session.scalar(select(func.count()).select_from(model))


# --- Importing ------------------------------------------------------------------


def test_the_sample_policies(session, admin, run):
    assert set(run().values()) == {NEW}
    rows = session.scalars(select(Document)).all()
    assert len(rows) == 8 and all(row.is_sample for row in rows)
    assert {row.title for row in rows if row.readers is DocumentReaders.STAFF} == {
        "Customer privacy",
        "Refund processing",
    }
    assert {row.readers for row in rows} == {DocumentReaders.STAFF, DocumentReaders.EVERYONE}
    versions = session.scalars(select(DocumentVersion)).all()
    assert {version.status for version in versions} == {V.UPLOADED}  # not approved
    assert {version.uploaded_by_user_id for version in versions} == {admin.id}
    actions = Counter(session.scalars(select(AuditEvent.action)))
    assert actions["document.created"] == actions["document.version_uploaded"] == 8


def test_importing_again_adds_nothing(session, run):
    run()
    session.scalars(select(Document)).first().readers = DocumentReaders.STAFF  # stays as changed
    session.commit()
    before = session.execute(select(Document.id, Document.version, Document.readers)).all()
    for _ in range(2):
        assert set(run().values()) == {SAME}
    assert sorted(session.execute(select(Document.id, Document.version, Document.readers))) == (
        sorted(before)
    )
    assert count(session, DocumentVersion) == 8


def test_an_import_that_stopped_halfway(session, run, monkeypatch):
    real, calls = documents.upload_version, []

    def fail_at_the_third(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("synthetic")
        return real(*args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(documents, "upload_version", fail_at_the_third)
        run()
    assert (count(session), count(session, DocumentVersion)) == (3, 2)
    assert Counter(run().values()) == {SAME: 2, NEW: 6}
    assert (count(session), count(session, DocumentVersion)) == (8, 8)


def test_a_changed_policy_becomes_a_new_version(session, admin, run, tmp_path):
    run()
    policies = json.loads((policy_import.DATA_DIR / "policies.json").read_text())
    policies[0]["text"] += " Changed."
    (tmp_path / "policies.json").write_text(json.dumps(policies))
    title = policies[0]["title"]
    # The first version is not finished, so there is no room for another.
    assert run(data_dir=tmp_path)[title] is policy_import.Outcome.NOT_FINISHED
    document = session.scalars(select(Document).where(Document.title == title)).one()
    version = session.scalars(
        select(DocumentVersion).where(DocumentVersion.document_id == document.id)
    ).one()
    version.status = VersionStatus.DISCARDED
    session.commit()
    assert run()[title] is SAME  # what was discarded does not come back by itself
    assert run(data_dir=tmp_path)[title] is policy_import.Outcome.NEW_VERSION
    assert count(session) == 8


def test_another_document_with_the_same_title_is_left_alone(session, admin, run):
    make_document(session, admin, "return WINDOW", is_sample=False)
    assert run()["Return window"] is policy_import.Outcome.NOT_A_SAMPLE
    assert (count(session), count(session, DocumentVersion)) == (8, 7)


def test_the_command(session, admin, make_user, run_cli):
    make_user(RoleName.MANAGER, email="manager@example.com")
    out = run_cli("import-policies", "--admin-email", "admin@example.com")
    assert "Sample data, not real company policy" in out and out.count(": imported") == 8
    assert run_cli("import-policies", "--admin-email", "admin@example.com").count("unchanged") == 8
    with pytest.raises(SystemExit, match="Only an administrator"):
        run_cli("import-policies", "--admin-email", "manager@example.com")
    with pytest.raises(SystemExit, match="Incorrect"):
        run_cli("import-policies", "--admin-email", "admin@example.com", password="wrong-one-1")


def test_not_in_production(run_cli, monkeypatch, settings):
    production = make_settings(environment="production", web_origin="https://desk.example.com")
    monkeypatch.setattr("app.cli.get_settings", lambda: production)
    with pytest.raises(SystemExit, match="in production"):
        run_cli("import-policies", "--admin-email", "admin@example.com")


# --- The questions --------------------------------------------------------------


def test_the_questions():
    questions = quality.load_questions()
    assert len({q.id for q in questions}) == len({q.question.lower() for q in questions}) == 96
    assert Counter((q.kind, q.use) for q in questions) == {
        ("answered", "tune"): 24 + 12,
        ("answered", "measure"): 12,
        ("none", "tune"): 8 + 12,
        ("none", "measure"): 12,
        ("hidden", "tune"): 8 + 4,
        ("hidden", "measure"): 4,
    }
    # No question that already measured once does so again.
    assert all(q.id > 100 for q in questions if q.use == "measure")
    assert set(Counter(q.policy for q in questions if q.kind == "answered").values()) == {6}
    readers = {policy.title: policy.readers for policy in policy_import.load()}
    for q in questions:
        if q.policy:
            may_read = readers[q.policy] is DocumentReaders.EVERYONE or q.asker != "customer"
            assert q.may_read is may_read


def test_the_targets_are_those_of_the_design():
    assert quality.TARGETS == {"right_first": 0.75, "right_in_three": 0.90, "nothing_found": 0.80}


def question(kind="answered", policy="A"):
    policy = None if kind == "none" else policy
    return Question(1, "tune", RoleName.CUSTOMER, policy, kind != "hidden", "?")


def test_how_quality_is_measured():
    answers = [
        Answer(question(), [("A", 0.9), ("B", 0.8)]),
        Answer(question(), [("B", 0.9), ("A", 0.7)]),
        Answer(question(), [("A", 0.4)]),
        Answer(question("none"), [("A", 0.5)]),
        Answer(question("none"), [("A", 0.8)]),
        Answer(question("hidden"), [("B", 0.9)]),
    ]
    result = quality.measure(answers, 0.6)
    assert result.right_first == pytest.approx(1 / 3)
    assert result.right_in_three == pytest.approx(2 / 3)
    assert (result.nothing_found, result.hidden_shown) == (0.5, 0)
    assert len(result.failed) == 3 and not result.meets_targets
    shown = quality.measure([*answers, Answer(question("hidden"), [("A", 0.7)])], 0.6)
    assert shown.hidden_shown == 1


def test_one_hidden_document_fails_everything():
    perfect = [Answer(question(), [("A", 0.9)]), Answer(question("none"), [])]
    assert quality.measure(perfect, 0.6).meets_targets
    leak = [*perfect, Answer(question("hidden"), [("A", 0.9)])]
    assert not quality.measure(leak, 0.6).meets_targets


def test_the_chosen_score_separates_the_two_kinds():
    answers = [
        Answer(question(), [("A", 0.8), ("B", 0.5)]),
        Answer(question("none"), [("B", 0.6)]),
    ]
    assert quality.choose_min_score(answers) == pytest.approx(0.7)


def test_the_middle_of_all_equally_good_scores_is_chosen():
    """Scores of other titles in between change nothing, so they do not split the range."""
    answers = [
        Answer(question(), [("A", 0.8), ("B", 0.65), ("C", 0.62)]),
        Answer(question("none"), [("B", 0.6)]),
    ]
    assert quality.choose_min_score(answers) == pytest.approx(0.7)


def test_from_the_import_to_a_search(engine, store, do, people, make_worker, run_cli, monkeypatch):
    """All of it with fake embeddings, whose quality means nothing."""
    do(people.uploader, policy_import.import_policies)
    make_worker().run_once()
    with base.Session(engine) as session:
        ids = session.scalars(select(DocumentVersion.document_id)).all()
    for id_ in ids:
        approve = (knowledge_indexing.approve_version, id_, 1)
        do(people.uploader, *approve, embeddings_on=True)
    make_worker().run_once()
    search_engine = SearchEngine(FakeEmbedder(), store)
    questions = quality.load_questions()
    with base.Session(engine, expire_on_commit=False) as session:
        answers = quality.ask_all(session, search_engine, questions)
        # Whatever the score: what the asker may not read is never even a candidate.
        assert quality.measure(answers, -1).hidden_shown == 0
        assert all(len(answer.found) == 5 for answer in answers)
        assert knowledge_rebuild.rebuild(session, FakeEmbedder(), store) == 8
        again = quality.ask_all(session, search_engine, questions)
        clear = 0
        for before, after in zip(answers, again, strict=True):
            scores = [score for _, score in before.found]
            assert [score for _, score in after.found] == pytest.approx(scores, abs=1e-6)
            # Equal scores, mostly 0 for no word in common, may come in any order.
            if scores[0] - scores[1] > 1e-6:
                clear += 1
                assert after.found[0][0] == before.found[0][0]
        assert clear == len(questions) - 10
        monkeypatch.setattr("app.cli.build_session_factory", lambda _: lambda: session)
        monkeypatch.setattr("app.cli.get_settings", base.search_settings)
        out = run_cli("measure-search", password=None)
        # Searches use the score of the index, so another one would measure nothing real.
        monkeypatch.setattr(FakeEmbedder, "min_score", 0.3)
        with pytest.raises(SystemExit, match="rebuild-index"):
            run_cli("measure-search", password=None)
        monkeypatch.undo()
        monkeypatch.setattr("app.cli.build_session_factory", lambda _: lambda: session)
        monkeypatch.setattr("app.cli.get_settings", base.search_settings)
        # Without one of them, the numbers would mean something else.
        window = session.scalars(select(Document).where(Document.title == "Return window")).one()
        window.readers = DocumentReaders.STAFF
        session.commit()
        with pytest.raises(SystemExit, match="first: Return window$"):
            run_cli("measure-search", password=None)
    assert "hidden_shown: 0 (target 0)" in out and "right_first" in out


def test_measuring_needs_embeddings_and_an_index(run_cli, monkeypatch):
    monkeypatch.setattr(quality, "missing_policies", lambda _: [])
    with pytest.raises(SystemExit, match="Embeddings are off"):
        run_cli("measure-search", password=None)
    monkeypatch.setattr("app.cli.get_settings", base.search_settings)
    with pytest.raises(SystemExit, match="rebuild-index"):
        run_cli("measure-search", password=None)
