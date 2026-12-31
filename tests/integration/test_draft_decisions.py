"""Reading and deciding drafts, with real commits (Phase 5, slice 7)."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, insert, select, text, update
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import (
    AuditEvent,
    Case,
    CaseCategory,
    CaseEvent,
    CaseNote,
    CasePriority,
    CaseStatus,
    CaseVisibility,
    Document,
    DocumentRole,
    DocumentVersion,
    Draft,
    DraftDecision,
    DraftPart,
    DraftRun,
    DraftStatus,
    ModelCall,
    Order,
    RejectionReason,
    RoleName,
    User,
)
from app.repositories.users import get_role
from app.security.tokens import create_access_token
from app.services import draft_decisions, retention
from app.services.case_assignment import assign_case
from app.services.case_edits import edit_case
from app.services.case_lifecycle import change_status
from app.services.case_notes import add_reply
from app.services.draft_policy import EXPIRY
from app.services.errors import (
    CaseClosedError,
    CaseNotFoundError,
    DomainError,
    DraftDecidedError,
    DraftOutdatedError,
    StaleCaseError,
)
from tests.conftest import make_settings
from tests.integration import test_draft_replies as replies
from tests.integration import test_draft_sources as found
from tests.integration import test_drafting as base
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_refunds import CrashError

desk, ask, work, later, change = base.desk, base.ask, base.work, base.later, base.change
qdrant, library, asks, make = found.qdrant, found.library, found.asks, found.make
returns = replies.returns
Chat, rows = base.Chat, base.rows

HELLO = "Dear Asha Rao, thank you for your message."
FACT = "You can return it within 30 days."
DRAFTED = f"{HELLO}\n{FACT}"
LINE = "Sources: Returns (Part 0)"
NEW = "You also get a gift."
SENT = f"{DRAFTED}\n\n{LINE}"
EDITED = f"{HELLO}\nYou can return it within 45 days."
CLASSIFICATION, REPLY = DraftPart.CLASSIFICATION, DraftPart.REPLY
BILLING = {"category": "billing_payments", "priority": "high"}


@pytest.fixture(scope="module")
def app_settings():
    return make_settings(chat_provider="fake", **found.SEARCH)


@pytest.fixture
def http(engine, app_settings):
    with TestClient(create_app(app_settings)) as client:
        yield client


@pytest.fixture
def draft(engine, desk, returns, make, http, auth_with):
    """A finished draft of the first agent, with one cited sentence."""
    make(Chat({5: replies.GOOD, 6: replies.GOOD_CHECK}))
    run = base.only_run(engine)
    root = f"/api/v1/cases/{desk.case.id}/drafts"

    def version():
        with Session(engine) as session:
            return session.scalar(select(Case.version).where(Case.id == desk.case.id))

    def call(path="", body=None, user=desk.agent, method=None):
        method = method or ("GET" if body is None else "POST")
        url = f"{root}/{run.id}{path}"
        return http.request(method, url, json=body, headers=auth_with(user))

    def accept(text=DRAFTED, user=desk.agent, **body):
        return call("/reply/accept", {"text": text, "version": version()} | body, user)

    def preview(text):
        response = call("/reply/preview", {"text": text})
        assert response.status_code == 200, response.text
        return response.json()

    def confirm(text):
        """Accept it as an agent who confirmed what the preview of this text lists."""
        return accept(text, confirmation=preview(text)["confirmation"])

    def classify(user=desk.agent, **body):
        values = {"version": version()} | BILLING | body
        return call("/classification/accept", values, user)

    return SimpleNamespace(
        run=run,
        root=root,
        call=call,
        accept=accept,
        preview=preview,
        confirm=confirm,
        classify=classify,
        version=version,
    )


@pytest.fixture
def auth_with(app_settings):
    return lambda user: {"Authorization": f"Bearer {create_access_token(user.id, app_settings)}"}


def problem(response):
    return response.status_code, response.json().get("code")


def snapshot(engine):
    """Everything an acceptance writes."""
    with Session(engine) as session:
        counts = [
            session.scalar(select(func.count()).select_from(m))
            for m in (CaseNote, CaseEvent, AuditEvent, DraftDecision)
        ]
        case = session.scalars(select(Case)).one()
        status = session.scalars(select(Draft.status)).one()
        return counts, case.version, case.category, case.priority, case.status, status


def decided(engine):
    (audit,) = [a for a in rows(engine, AuditEvent) if a.action == "draft.decided"]
    return audit


# --- Asking and reading -----------------------------------------------------------


def test_asking_through_the_api(engine, http, desk, auth_with):
    root = f"/api/v1/cases/{desk.case.id}/drafts"
    first = http.post(root, headers=auth_with(desk.agent))
    assert first.status_code == 202
    body = first.json()
    assert (body["status"], body["state"], body["reply"]) == ("queued", None, None)
    assert http.post(root, headers=auth_with(desk.agent)).json()["id"] == body["id"]
    assert rows(engine, ModelCall) == []  # the API asks no model
    accept = {"text": "x", "version": 1}
    url = f"{root}/{body['id']}/reply/accept"
    response = http.post(url, json=accept, headers=auth_with(desk.agent))
    assert problem(response) == (409, "nothing_to_decide")


def test_drafts_are_off_by_default(engine, desk, settings):
    headers = {"Authorization": f"Bearer {create_access_token(desk.agent.id, settings)}"}
    with TestClient(create_app(settings)) as client:
        response = client.post(f"/api/v1/cases/{desk.case.id}/drafts", headers=headers)
    assert problem(response) == (409, "drafts_off")


SUMMARY_FIELDS = {
    "kind",
    "id",
    "case_id",
    "status",
    "requested_by_user_id",
    "created_at",
    "finished_at",
}
FIELDS = SUMMARY_FIELDS | {
    "approval_request_id",
    "case_changes",
    "message",
    "handover_reason",
    "failure_code",
    "provider",
    "model",
    "prompt_version",
    "case_version",
    "state",
    "expires_at",
    "outdated_reasons",
    "messages_left_out",
    "summary",
    "questions",
    "classification",
    "reply",
    "citations",
}
DECISION = {"outcome", "reason", "changed_share", "decided_by_user_id", "decided_at"}


def test_the_exact_fields_for_staff(draft):
    body = draft.call().json()
    assert set(body) == FIELDS
    assert (body["state"], body["outdated_reasons"], body["message"]) == ("open", [], None)
    assert body["questions"] == [{"text": found.QUESTION, "verdict": "answered"}]
    assert set(body["classification"]) == {
        "category",
        "category_reason",
        "priority",
        "priority_reason",
        "decision",
    }
    assert body["classification"]["decision"] is None
    assert body["reply"] == {"text": DRAFTED, "decision": None}
    assert body["citations"] == [
        {
            "question": 1,
            "sentence": 2,
            "available": True,
            "title": "Returns",
            "version": 1,
            "section": "Part 0",
            "quotation": found.RULE,
        }
    ]
    done = draft.accept().json()
    assert set(done["reply"]["decision"]) == DECISION | {
        "note_id",
        "text",
        "confirmed_sentences_without_source",
        "confirmed_new_sentences",
    }
    done = draft.classify().json()
    assert set(done["classification"]["decision"]) == DECISION | {"category", "priority"}


def test_when_it_expires(engine, draft):
    """Exactly the moment from which it cannot be accepted; nothing once it is decided."""
    with Session(engine) as session:
        created = session.scalar(select(Draft.created_at))
    assert datetime.fromisoformat(draft.call().json()["expires_at"]) == created + EXPIRY
    assert draft.accept().json()["expires_at"] is not None  # the category is still open
    assert draft.classify().json()["expires_at"] is None


def test_the_list_holds_no_text(draft, http, desk, auth_with):
    body = http.get(draft.root, headers=auth_with(desk.agent)).json()
    assert body["total"] == 1 and set(body["items"][0]) == SUMMARY_FIELDS


@pytest.fixture
def people(engine, desk, password_hash):
    """Someone with each role, besides those at the desk."""
    with Session(engine, expire_on_commit=False) as session:
        made = {
            role.value: User(
                email=f"{role.value}-2@example.com",
                full_name="Synthetic User",
                password_hash=password_hash,
                roles=[get_role(session, role)],
            )
            for role in (RoleName.ADMINISTRATOR, RoleName.AUDITOR, RoleName.CUSTOMER)
        }
        session.add_all(made.values())
        session.commit()
    return made | {
        "agent": desk.agent,
        "other_agent": desk.other,
        "manager": desk.manager,
        "owner": desk.customer,
    }


READERS = {"agent", "manager", "administrator", "auditor"}


def every_route(draft):
    version = draft.version()
    return [
        ("", None),
        ("/classification/accept", BILLING | {"version": version}),
        ("/classification/reject", {"reason": "not_needed"}),
        ("/reply/preview", {"text": DRAFTED}),
        ("/reply/accept", {"text": DRAFTED, "version": version}),
        ("/reply/reject", {"reason": "not_needed"}),
    ]


@pytest.mark.parametrize("name", ["manager", "administrator", "auditor"])
def test_other_staff_may_only_read(engine, draft, people, name, http, auth_with):
    user = people[name]
    assert draft.call(user=user).json()["reply"]["text"] == DRAFTED
    assert http.get(draft.root, headers=auth_with(user)).status_code == 200
    audited = [a for a in rows(engine, AuditEvent) if a.action == "case.drafts_viewed"]
    assert len(audited) == (0 if name == "manager" else 2)  # D10
    before = snapshot(engine)
    for path, body in every_route(draft)[1:]:
        assert problem(draft.call(path, body, user)) == (403, "forbidden"), path
    assert problem(http.post(draft.root, headers=auth_with(user))) == (403, "forbidden")
    assert snapshot(engine) == before


@pytest.mark.parametrize("name", ["owner", "customer", "other_agent"])
def test_for_customers_and_strangers_no_draft_exists(engine, draft, people, name, http, auth_with):
    """Every route, and always the very answer of a case that does not exist."""
    headers = auth_with(people[name])
    before = snapshot(engine)
    missing = f"/api/v1/cases/{uuid4()}/drafts"
    for path, body in every_route(draft):
        method = "GET" if body is None else "POST"
        shown = http.request(
            method, f"{draft.root}/{draft.run.id}{path}", json=body, headers=headers
        )
        absent = http.request(method, f"{missing}/{uuid4()}{path}", json=body, headers=headers)
        assert problem(shown) == (404, "case_not_found"), path
        assert shown.content == absent.content
    for method in ("GET", "POST"):
        shown = http.request(method, draft.root, headers=headers)
        absent = http.request(method, missing, headers=headers)
        assert (shown.status_code, shown.content) == (404, absent.content)
    assert snapshot(engine) == before


def test_every_route_needs_a_token(draft, http):
    for path, body in every_route(draft):
        method = "GET" if body is None else "POST"
        url = f"{draft.root}/{draft.run.id}{path}"
        assert http.request(method, url, json=body).status_code == 401


def test_a_draft_of_another_case(draft, http, desk, auth_with):
    url = f"{draft.root}/{uuid4()}"
    assert problem(http.get(url, headers=auth_with(desk.agent))) == (404, "draft_not_found")


# --- What the customer sees ---------------------------------------------------------


def test_the_customer_sees_only_the_final_reply(engine, draft, http, desk, auth_with):
    headers = auth_with(desk.customer)
    case = f"/api/v1/cases/{desk.case.id}"
    before = http.get(case, headers=headers).text + http.get(f"{case}/notes", headers=headers).text
    for word in ("draft", FACT, HELLO, str(draft.run.id)):
        assert word not in before
    text_ = f"{HELLO}\n{FACT}\nGreetings from me"
    assert draft.confirm(text_).status_code == 200
    notes = http.get(f"{case}/notes", headers=headers).json()["items"]
    assert notes[-1]["body"] == f"{text_}\n\n{LINE}"
    assert set(notes[-1]) == {"id", "created_at", "author", "body"}
    assert notes[-1]["author"] == "support"
    shown = http.get(case, headers=headers).text + http.get(f"{case}/notes", headers=headers).text
    for word in ("draft", "accepted", "edited", "fixed-answers", str(desk.agent.id)):
        assert word not in shown


def test_a_rejected_draft_never_reaches_the_customer(engine, draft, http, desk, auth_with):
    before = snapshot(engine)[0][0]
    response = draft.call("/reply/reject", {"reason": "wrong_tone"})
    decision = response.json()["reply"]["decision"]
    assert (decision["outcome"], decision["reason"]) == ("rejected", "wrong_tone")
    assert decision["text"] is None and decision["decided_by_user_id"] == str(desk.agent.id)
    assert snapshot(engine)[0][0] == before
    notes = http.get(f"/api/v1/cases/{desk.case.id}/notes", headers=auth_with(desk.customer))
    assert FACT not in notes.text


# --- Accepting ------------------------------------------------------------------------


def test_accepting_the_reply_as_it_is(engine, draft, desk):
    counts, version, category, *_ = snapshot(engine)
    body = draft.accept().json()
    decision = body["reply"]["decision"]
    assert (decision["outcome"], decision["changed_share"]) == ("accepted", None)
    assert decision["text"] == SENT and body["reply"]["text"] == DRAFTED
    assert body["case_version"] == version + 1
    assert body["state"] == "open"  # the category is still to be decided
    after = snapshot(engine)
    assert after[0] == [counts[0] + 1, counts[1] + 1, counts[2] + 2, counts[3] + 1]
    assert after[2] == category
    note = max(rows(engine, CaseNote), key=lambda n: n.created_at)
    assert (note.author_user_id, note.visibility) == (desk.agent.id, CaseVisibility.CUSTOMER)
    audit = decided(engine)
    assert audit.actor_user_id == desk.agent.id
    assert audit.details == {
        "case_id": str(desk.case.id),
        "draft_run_id": str(draft.run.id),
        "part": "reply",
        "outcome": "accepted",
        "reason": None,
        "changed_share": None,
        "note_id": str(note.id),
        "confirmed_sentences_without_source": [],
        "confirmed_new_sentences": [],
    }


@pytest.mark.parametrize("first", ["classification", "reply"])
def test_both_parts_in_either_order(engine, draft, first):
    acts = [draft.classify, draft.accept]
    for act in acts if first == "classification" else reversed(acts):
        response = act()
        assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "decided"
    shown = body["classification"]
    assert (shown["category"], shown["decision"]["category"]) != ("billing_payments",) * 2
    assert shown["decision"]["category"] == "billing_payments"
    assert shown["decision"]["priority"] == "high"
    assert shown["decision"]["outcome"] == "edited"
    _, _, category, priority, _, status = snapshot(engine)
    assert (category, priority) == (CaseCategory.BILLING_PAYMENTS, CasePriority.HIGH)
    assert status is DraftStatus.DECIDED


def test_accepting_the_suggested_category(engine, draft):
    shown = draft.call().json()["classification"]
    values = {name: shown[name] for name in ("category", "priority")}
    decision = draft.classify(**values).json()["classification"]["decision"]
    assert (decision["outcome"], decision["changed_share"]) == ("accepted", None)
    assert snapshot(engine)[2:4] == (values["category"], values["priority"])


def test_a_decision_is_never_applied_twice(engine, draft):
    assert draft.accept().status_code == 200
    before = snapshot(engine)
    for response in (draft.accept(), draft.call("/reply/reject", {"reason": "wrong_tone"})):
        assert problem(response) == (409, "draft_already_decided")
    assert snapshot(engine) == before


def test_an_outdated_case_version(engine, draft):
    before = snapshot(engine)
    old = draft.version() - 1
    assert problem(draft.accept(version=old)) == (409, "stale_version")
    assert problem(draft.classify(version=old)) == (409, "stale_version")
    assert snapshot(engine) == before


@pytest.mark.parametrize("bad", ["", "  \n ", "a\x00b", "x" * 5000])
def test_a_text_that_cannot_be_sent(engine, draft, bad):
    before = snapshot(engine)
    response = draft.confirm(bad)
    if bad == "x" * 5000:  # without a source there is no line to add, so it fits
        assert response.status_code == 200
        return
    assert problem(response) == (422, "invalid_note_text")
    assert snapshot(engine) == before


def test_unknown_fields_are_refused(draft):
    assert draft.accept(sources=["Mine"]).status_code == 422
    assert draft.classify(team="x").status_code == 422
    assert draft.call("/reply/reject", {"reason": "because"}).status_code == 422


# --- Sentences without a source (D74 to D76) --------------------------------------------


def new(position, text):
    return {
        "label": "new, no source",
        "position": position,
        "text": text,
        "drafted_sentence": None,
        "drafted_text": None,
        "documents": [],
    }


def changed(position, text):
    return {
        "label": "changed, lost its source",
        "position": position,
        "text": text,
        "drafted_sentence": 2,
        "drafted_text": FACT,
        "documents": ["Returns"],
    }


def test_the_preview_names_each_changed_sentence(engine, draft):
    before = snapshot(engine)
    body = draft.preview(EDITED)
    assert len(body.pop("confirmation")) == 64
    assert body == {
        "text": EDITED,
        "sources": None,
        "warning": (
            "Sentences to confirm: 1 changed, lost its source. No company document proves what "
            "you wrote. Check each one, and confirm before you send the reply."
        ),
        "sentences_without_source": [changed(2, EDITED.split("\n")[1])],
    }
    same = draft.preview(f"{HELLO}\n\n  {FACT} \n")
    assert (same["warning"], same["sentences_without_source"]) == (None, [])
    assert same["confirmation"] is None
    assert same["sources"] == LINE and same["text"].endswith(f"\n\n{LINE}")
    assert snapshot(engine) == before


MORE = "You can return it within 45 days."
WITHOUT_SOURCE = {
    "new at the start": (f"{NEW}\n{DRAFTED}", [new(1, NEW)], True),
    "new in the middle": (f"{HELLO}\n{NEW}\n{FACT}", [new(2, NEW)], True),
    "new at the end": (f"{DRAFTED}\n{NEW}", [new(3, NEW)], True),
    "a new number, and the source stays": (f"{DRAFTED}\n{MORE}", [new(3, MORE)], True),
    "another greeting": (f"Hello!\n{FACT}", [new(1, "Hello!")], True),
    "joined after": (f"{DRAFTED} {NEW}", [changed(2, FACT), new(3, NEW)], False),
    "joined before": (f"{HELLO}\n{NEW} {FACT}", [new(2, NEW), changed(3, FACT)], False),
    "a changed number": (f"{HELLO}\n{MORE}", [changed(2, MORE)], False),
    "changed and new": (f"{NEW}\n{HELLO}\n{MORE}", [new(1, NEW), changed(3, MORE)], False),
    "left out": (HELLO, [changed(None, None)], False),
    "joined lines": (f"{HELLO} {FACT}", [changed(2, FACT)], False),
    "turned around": (
        f"{HELLO}\nIt is wrong that {FACT}",
        [changed(2, f"It is wrong that {FACT}")],
        False,
    ),
}


@pytest.mark.parametrize(
    ("text_", "listed", "sourced"), WITHOUT_SOURCE.values(), ids=WITHOUT_SOURCE.keys()
)
def test_sentences_without_a_source_must_be_confirmed(engine, draft, text_, listed, sourced):
    before = snapshot(engine)
    shown = draft.preview(text_)
    assert shown["sentences_without_source"] == listed
    for label in {sentence["label"] for sentence in listed}:
        assert label in shown["warning"]
    assert shown["sources"] == (LINE if sourced else None)
    of_another = draft.preview(f"{text_}\nBye.")["confirmation"]
    for wrong in ({}, {"confirmation": None}, {"confirmation": ""}, {"confirmation": of_another}):
        assert problem(draft.accept(text_, **wrong)) == (422, "source_loss_not_confirmed")
    assert snapshot(engine) == before

    response = draft.accept(text_, confirmation=shown["confirmation"])
    assert response.status_code == 200, response.text
    decision = response.json()["reply"]["decision"]
    assert decision["text"] == shown["text"]
    lost = [s["drafted_sentence"] for s in listed if s["drafted_sentence"]]
    added = [s["position"] for s in listed if not s["drafted_sentence"]]
    details = decided(engine).details
    for saved in (decision, details):
        assert saved["confirmed_sentences_without_source"] == lost
        assert saved["confirmed_new_sentences"] == added
    for word in ("gift", "45 days", "Asha"):
        assert word not in json.dumps(details)


@pytest.mark.parametrize(
    "edit",
    [
        lambda text: text.replace("45", "60"),  # the same sentence, changed once more
        lambda text: text.replace("gift", "refund"),
        lambda text: f"{text}\nBye.",
        lambda text: text.replace(f"\n{NEW}", ""),
        lambda text: "\n".join(reversed(text.split("\n"))),
    ],
)
def test_an_edit_after_the_preview_needs_a_new_confirmation(engine, draft, edit):
    text_ = f"{EDITED}\n{NEW}"
    before, old = snapshot(engine), draft.preview(text_)["confirmation"]
    edited = edit(text_)
    assert edited != text_
    assert problem(draft.accept(edited, confirmation=old)) == (422, "source_loss_not_confirmed")
    assert snapshot(engine) == before
    assert draft.confirm(edited).status_code == 200


def test_an_edit_after_a_preview_without_a_warning(engine, draft):
    assert draft.preview(DRAFTED)["confirmation"] is None
    before = snapshot(engine)
    assert problem(draft.accept(f"{DRAFTED}\n{NEW}")) == (422, "source_loss_not_confirmed")
    assert snapshot(engine) == before


def test_a_confirmed_change_is_sent_without_the_source(draft):
    decision = draft.confirm(EDITED).json()["reply"]["decision"]
    assert decision["text"] == EDITED  # no document is named
    assert decision["outcome"] == "edited" and 0 < float(decision["changed_share"]) < 0.5


def test_confirming_what_was_not_listed(draft):
    old = draft.preview(EDITED)["confirmation"]
    response = draft.accept(confirmation=old)
    assert problem(response) == (422, "source_loss_not_confirmed")


@pytest.mark.parametrize("line", ["Sources: My own", " source : X"])
def test_staff_cannot_write_sources(engine, draft, line):
    before = snapshot(engine)
    for path in ("accept", "preview"):
        body = {"text": f"{DRAFTED}\n{line}"}
        body |= {"version": draft.version()} if path == "accept" else {}
        response = draft.call(f"/reply/{path}", body)
        assert problem(response) == (422, "sources_not_editable")
    assert snapshot(engine) == before


# --- What makes a draft outdated ----------------------------------------------------------


def taken(returns, how):
    document = returns.document
    of_document = update(Document).where(Document.id == document.id)
    return {
        "removed": of_document.values(
            removed_at=func.now(), removed_by_user_id=document.created_by_user_id
        ),
        "restricted": of_document.values(readers=found.D.STAFF),
        "replaced": update(DocumentVersion)
        .where(DocumentVersion.id == returns.version.id)
        .values(status=found.V.REPLACED),
    }[how]


@pytest.mark.parametrize("how", ["removed", "restricted", "replaced"])
def test_a_source_that_is_gone(engine, draft, returns, change, how):
    change(taken(returns, how))
    before = snapshot(engine)
    assert problem(draft.accept()) == (409, "draft_outdated")
    # Not even without the sentence: what else the draft says rests on the same reading.
    assert problem(draft.accept(HELLO, confirmation="0" * 64)) == (409, "draft_outdated")
    assert problem(draft.call("/reply/preview", {"text": DRAFTED})) == (409, "draft_outdated")
    assert snapshot(engine) == before
    body = draft.call().json()
    assert body["outdated_reasons"] == ["source_changed"]
    (citation,) = body["citations"]
    if how == "restricted":  # staff may still read it
        assert citation["quotation"] == found.RULE
    else:
        assert (citation["available"], citation["quotation"], citation["title"]) == (
            False,
            None,
            None,
        )
    assert draft.classify().status_code == 200  # which rests on no document


def test_a_reader_without_access_to_the_document(engine, draft, returns, change, desk):
    for role in (RoleName.CUSTOMER, RoleName.SUPPORT_AGENT):
        change(insert(DocumentRole).values(document_id=returns.document.id, role=role))
    change(update(Document).values(readers=found.D.ROLES))
    assert draft.call().json()["citations"][0]["quotation"] == found.RULE
    shown = draft.call(user=desk.manager)
    assert shown.json()["citations"][0]["quotation"] is None and found.RULE not in shown.text
    assert draft.accept().status_code == 200


@pytest.mark.parametrize("author", ["customer", "manager"])
def test_a_new_message(engine, draft, desk, author):
    in_own_session(engine, getattr(desk, author), add_reply, desk.case.id, body="New")()
    before = snapshot(engine)
    assert draft.call().json()["outdated_reasons"] == ["new_message"]
    assert draft.call().json()["state"] == "outdated"
    assert problem(draft.accept()) == (409, "draft_outdated")
    assert problem(draft.classify()) == (409, "draft_outdated")
    assert snapshot(engine) == before
    assert draft.call("/reply/reject", {"reason": "not_needed"}).status_code == 200


def test_a_changed_order(engine, draft, change):
    change(update(Order).values(amount=1))
    assert draft.call().json()["outdated_reasons"] == ["order_changed"]
    assert problem(draft.accept()) == (409, "draft_outdated")


def test_a_draft_of_the_agent_before(engine, draft, desk, change):
    change(update(Case).values(assigned_to_user_id=desk.other.id))
    assert problem(draft.accept()) == (404, "case_not_found")
    assert problem(draft.accept(user=desk.other)) == (409, "draft_outdated")
    assert draft.call(user=desk.other).json()["outdated_reasons"] == ["reassigned"]


@pytest.mark.parametrize("how", ["role", "account", "sample"])
def test_permission_lost_since_the_draft(engine, desk, draft, change, how):
    change(base.lose(desk, how))
    before = snapshot(engine)
    status = draft.accept().status_code
    assert status == {"role": 404, "account": 401, "sample": 422}[how]
    assert snapshot(engine) == before


def test_a_draft_that_is_too_old(engine, draft, later):
    later(EXPIRY - timedelta(minutes=1))
    assert draft.call().json()["state"] == "open"
    later(timedelta(minutes=1))
    assert draft.call().json()["state"] == "expired"
    assert problem(draft.accept()) == (409, "draft_expired")


KEEP_TEXTS = retention.DEFAULT_PERIODS.draft_texts


def delete_old(engine):
    """As the worker for refunds does once a day."""
    with Session(engine) as session:
        session.execute(text("TRUNCATE audit_events"))  # as if a day had passed
        assert retention.delete_old(session, retention.DEFAULT_PERIODS)


def test_the_workers_expire_drafts_and_delete_old_texts(engine, draft, work, later):
    later(EXPIRY - timedelta(minutes=1))
    work(Chat())
    assert rows(engine, Draft)[0].status is DraftStatus.OPEN
    later(timedelta(minutes=1))
    work(Chat())
    assert rows(engine, Draft)[0].status is DraftStatus.EXPIRED
    later(KEEP_TEXTS - timedelta(minutes=1))
    delete_old(engine)
    assert rows(engine, Draft)[0].reply == DRAFTED
    later(timedelta(minutes=2))
    delete_old(engine)
    (old,) = rows(engine, Draft)
    assert (old.reply, old.summary, old.category_reason, old.questions) == (None, None, None, [])
    assert old.category and draft.call().status_code == 200


def test_who_decided_stays_when_the_texts_are_deleted(engine, draft, desk, later):
    draft.classify()
    draft.accept()
    later(KEEP_TEXTS + timedelta(minutes=1))
    with Session(engine) as session:
        assert retention.delete_old(session, retention.DEFAULT_PERIODS)
    body = draft.call().json()
    assert (body["reply"]["text"], body["summary"], body["questions"]) == (None, None, [])
    decision = body["reply"]["decision"]
    assert (decision["outcome"], decision["text"]) == ("accepted", SENT)  # the case's own reply
    assert decision["decided_by_user_id"] == str(desk.agent.id)


# --- All or nothing --------------------------------------------------------------------------


@pytest.mark.parametrize("part", [CLASSIFICATION, REPLY])
def test_a_failure_at_each_write_rolls_back_everything(engine, desk, draft, part):
    version, before = draft.version(), snapshot(engine)
    if part is REPLY:
        # Both parts, so that the last decision closes the draft as well.
        assert draft.classify().status_code == 200
        version, before = draft.version(), snapshot(engine)
        confirmation = draft.preview(EDITED)["confirmation"]
        values = {"version": version, "text": EDITED, "confirmation": confirmation}
        operation = draft_decisions.accept_reply
    else:
        values = {
            "version": version,
            "category": CaseCategory.BILLING_PAYMENTS,
            "priority": CasePriority.HIGH,
        }
        operation = draft_decisions.accept_classification
    accept = in_own_session(engine, desk.agent, operation, desk.case.id, draft.run.id, **values)
    writes, stop_at = [], [0]

    def fail(_conn, _cursor, statement, *_):
        if statement.lstrip().startswith(("INSERT", "UPDATE")):
            writes.append(statement)
            if len(writes) == stop_at[0]:
                raise CrashError

    event.listen(engine, "before_cursor_execute", fail)
    try:
        for nth in range(1, 30):
            stop_at[0] = nth
            writes.clear()
            try:
                accept()
            except CrashError:
                assert snapshot(engine) == before, writes[-1]
            else:
                break
    finally:
        event.remove(engine, "before_cursor_execute", fail)
    assert nth >= 6 and snapshot(engine) != before  # it was saved once nothing failed


def test_a_failed_commit_saves_nothing(engine, desk, draft):
    before = snapshot(engine)
    values = {"version": draft.version(), "text": DRAFTED}
    accept = in_own_session(
        engine, desk.agent, draft_decisions.accept_reply, desk.case.id, draft.run.id, **values
    )

    def fail(_session):
        raise CrashError

    event.listen(Session, "before_commit", fail)
    try:
        with pytest.raises(CrashError):
            accept()
    finally:
        event.remove(Session, "before_commit", fail)
    assert snapshot(engine) == before


# --- Two things at once ------------------------------------------------------------------------


@pytest.fixture
def race(engine, desk, draft):
    """Acceptance and something else: one after the other, and both at once."""

    def act(user, operation, *args, **kwargs):
        return in_own_session(engine, user, operation, desk.case.id, *args, **kwargs)

    def accept():
        values = {"version": draft.version(), "text": DRAFTED}
        return act(desk.agent, draft_decisions.accept_reply, draft.run.id, **values)

    def race(order, other):
        actions = [accept(), other]
        if order == "together":
            return run_together(*actions)
        results = [None, None]
        for index in (0, 1) if order == "accept first" else (1, 0):
            (results[index],) = run_together(actions[index])
        return results

    race.act, race.accept = act, accept
    return race


ORDERS = pytest.mark.parametrize("order", ["accept first", "accept last", "together"])


def replies_of(engine, desk):
    return [
        n for n in rows(engine, CaseNote) if n.author_user_id == desk.agent.id and FACT in n.body
    ]


def one_failed(results, *errors):
    """Exactly one took effect, and the other says why it did not."""
    failed = [r for r in results if isinstance(r, DomainError)]
    assert len(failed) == 1 and isinstance(failed[0], errors), results
    return not isinstance(results[0], DomainError)


def test_two_acceptances(engine, desk, race):
    results = run_together(race.accept(), race.accept())
    one_failed(results, DraftDecidedError)
    assert len(replies_of(engine, desk)) == len(rows(engine, DraftDecision)) == 1


@ORDERS
def test_accept_against_reject(engine, desk, draft, race, order):
    reason = RejectionReason.WRONG_FACTS
    other = race.act(desk.agent, draft_decisions.reject, draft.run.id, REPLY, reason=reason)
    accepted = one_failed(race(order, other), DraftDecidedError)
    (decision,) = rows(engine, DraftDecision)
    assert (decision.outcome == "accepted") is accepted
    assert len(replies_of(engine, desk)) == accepted


@ORDERS
def test_accept_against_a_staff_reply(engine, desk, race, order):
    """The manager's reply is always valid. Ours is sent before it, or not at all."""
    accepted, other = race(order, race.act(desk.manager, add_reply, body="From a manager"))
    assert isinstance(other, CaseNote)
    ours = replies_of(engine, desk)
    if isinstance(accepted, DomainError):
        assert isinstance(accepted, DraftOutdatedError) and ours == []
        assert rows(engine, DraftDecision) == []
    else:
        assert ours[0].created_at < other.created_at


@ORDERS
def test_accept_against_a_case_change(engine, desk, draft, race, order):
    values = {"version": draft.version(), "priority": CasePriority.CRITICAL}
    accepted = one_failed(race(order, race.act(desk.manager, edit_case, **values)), StaleCaseError)
    assert len(replies_of(engine, desk)) == accepted
    assert (snapshot(engine)[3] is CasePriority.CRITICAL) is not accepted


@ORDERS
def test_accept_against_a_reassignment(engine, desk, draft, race, order):
    values = {
        "version": draft.version(),
        "team_id": desk.case.team_id,
        "assignee_id": desk.other.id,
    }
    results = race(order, race.act(desk.manager, assign_case, **values))
    accepted = one_failed(results, StaleCaseError, CaseNotFoundError)
    assert len(replies_of(engine, desk)) == accepted


@ORDERS
def test_accept_against_the_closure(engine, desk, draft, race, order):
    for status, more in (("in_progress", {}), ("resolved", {"resolution_summary": "Done"})):
        values = {"version": draft.version(), "status": CaseStatus(status)} | more
        race.act(desk.agent, change_status, **values)()
    values = {"version": draft.version(), "status": CaseStatus.CLOSED}
    results = race(order, race.act(desk.manager, change_status, **values))
    accepted = one_failed(results, StaleCaseError, CaseClosedError)
    assert len(replies_of(engine, desk)) == accepted


@ORDERS
def test_accept_against_taking_the_source_away(engine, desk, draft, race, returns, change, order):
    accepted, _ = race(order, lambda: change(taken(returns, "removed")))
    refused = isinstance(accepted, DomainError)
    assert not refused or isinstance(accepted, DraftOutdatedError)
    assert refused or order != "accept last"
    assert len(replies_of(engine, desk)) == (not refused)


def test_no_draft_text_in_logs_or_audit(engine, draft, caplog):
    with caplog.at_level("DEBUG"):
        draft.call("/reply/preview", {"text": EDITED})
        draft.accept(EDITED)
        assert draft.confirm(EDITED).status_code == 200
        draft.classify()
    shown = "".join(base.JsonFormatter().format(record) for record in caplog.records)
    shown += json.dumps([a.details for a in rows(engine, AuditEvent)])
    for word in ("Asha", "45 days", "30 days", "zebra"):
        assert word not in shown
    assert rows(engine, DraftRun)
