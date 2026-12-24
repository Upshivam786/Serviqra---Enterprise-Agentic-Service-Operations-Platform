"""Creating, uploading, reviewing and discarding documents (Phase 4, slice 4)."""

import asyncio
import json
import logging
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.logging import JsonFormatter
from app.models import (
    AuditEvent,
    Document,
    DocumentChunk,
    DocumentReaders,
    DocumentVersion,
    MediaType,
    RoleName,
    User,
    UserRole,
    VersionStatus,
)
from app.repositories.users import get_role
from app.services import audit, documents
from app.services.caller import build_caller_context
from app.services.errors import (
    ConcurrentUpdateError,
    SampleDataOnlyError,
    StaleDocumentError,
    TitleTakenError,
    VersionInProgressError,
)
from tests.conftest import make_settings
from tests.files import encrypt, make_pdf
from tests.integration.test_case_api import documented_codes
from tests.integration.test_case_assignment import outcome, run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_knowledge_schema import V, make_document, make_version

DOCUMENTS = "/api/v1/documents"
TITLE, SECRET = "Return window", "Delivered items may be returned within 30 calendar days"
TEXT = f"# Returns\n\n{SECRET} after delivery.\n\n## Damaged\n\nReport damage within 7 days.\n"
MARKDOWN = "text/markdown"
MANAGERS = {"administrator"}
READERS = {"administrator", "auditor"}


@pytest.fixture
def call(client, world, auth):
    def call(name, method, path="", **kwargs):
        headers = auth(world.users[name]) | kwargs.pop("headers", {})
        return client.request(method, DOCUMENTS + path, headers=headers, **kwargs)

    return call


@pytest.fixture
def upload(call):
    def upload(document_id, content=TEXT, media_type=MARKDOWN, name="administrator", **headers):
        content = content.encode() if isinstance(content, str) else content
        headers = {"Content-Type": media_type} | headers
        return call(name, "POST", f"/{document_id}/versions", content=content, headers=headers)

    return upload


@pytest.fixture
def document(call):
    response = call(
        "administrator",
        "POST",
        json={"title": TITLE, "readers": "roles", "roles": ["manager"], "is_sample": True},
    )
    assert response.status_code == 201
    return response.json()


@pytest.fixture
def read(session, settings):
    """Do the knowledge worker's part for the newest version of a document."""

    def read(document_id, **limits):
        version_id = session.scalar(
            select(DocumentVersion.id)
            .where(DocumentVersion.document_id == document_id)
            .order_by(DocumentVersion.number.desc())
            .limit(1)
        )
        documents.read_version(session, make_settings(**limits), version_id)
        return session.get(DocumentVersion, version_id, populate_existing=True)

    return read


def audited(session, prefix="document."):
    """In no particular order: within one test transaction every record has the same time."""
    rows = session.scalars(select(AuditEvent).where(AuditEvent.action.startswith(prefix)))
    return [(row.action, row.details) for row in rows]


# --- Who may --------------------------------------------------------------------


def requests(document_id):
    version = f"/{document_id}/versions/1"
    create = {"title": "New", "readers": "everyone", "is_sample": True}
    readers = {"row_version": 1, "readers": "staff"}
    file = {"content": TEXT, "headers": {"Content-Type": MARKDOWN}}
    return {
        "create": ("POST", "", {"json": create}),
        "list": ("GET", "", {}),
        "get": ("GET", f"/{document_id}", {}),
        "upload": ("POST", f"/{document_id}/versions", file),
        "review": ("GET", version, {}),
        "readers": ("PUT", f"/{document_id}/readers", {"json": readers}),
        "remove": ("POST", f"/{document_id}/remove", {}),
        "discard": ("POST", f"{version}/discard", {}),
        "approve": ("POST", f"{version}/approve", {}),
        "retry": ("POST", f"{version}/retry", {}),
    }


def test_who_may_do_what(session, call, world, document, upload):
    upload(document["id"])
    for name in world.users:
        if name in MANAGERS:
            continue
        for action, (method, path, options) in requests(document["id"]).items():
            missing = requests(uuid4())[action]
            allowed = name in READERS and action in {"list", "get"}
            response = call(name, method, path, **options)
            if allowed:
                assert response.status_code == 200, (name, action)
                continue
            expected = (403, "role_conflict" if name == "conflicted" else "forbidden")
            assert outcome(response) == expected, (name, action)
            # Nothing is looked up first, so an ID that does not exist looks the same.
            other = call(name, missing[0], missing[1], **missing[2])
            assert (other.status_code, other.content) == (403, response.content)
    assert session.scalar(select(func.count()).select_from(Document)) == 1
    assert session.scalar(select(DocumentVersion.status)) is V.UPLOADED


def test_missing_documents_and_versions(call, document, upload):
    upload(document["id"])
    for action in set(requests(uuid4())) - {"create", "list"}:
        method, path, options = requests(uuid4())[action]
        assert outcome(call("administrator", method, path, **options)) == (
            404,
            "document_not_found",
        )
    for path in (f"/{document['id']}/versions/2", f"/{document['id']}/versions/2/discard"):
        method = "POST" if path.endswith("discard") else "GET"
        assert outcome(call("administrator", method, path)) == (404, "document_not_found")


def test_no_login(client, document):
    for method, path, options in requests(document["id"]).values():
        assert client.request(method, DOCUMENTS + path, **options).status_code == 401


# --- Creating -------------------------------------------------------------------


def test_a_new_document(session, world, call, document):
    admin = str(world.users["administrator"].id)
    expected = {
        "title": TITLE,
        "readers": "roles",
        "roles": ["manager"],
        "is_sample": True,
        "created_by_user_id": admin,
        "removed_by_user_id": None,
        "removed_at": None,
        "row_version": 1,
        "versions": [],
    }
    assert expected.items() <= document.items()
    assert call("auditor", "GET", f"/{document['id']}").json() == document
    created = {"readers": "roles", "roles": ["manager"], "is_sample": True}
    assert ("document.created", created) in audited(session)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"title": "   "}, "invalid_title"),
        ({"title": "Two\nlines"}, "invalid_title"),
        ({"title": "Hidden\u200bspace"}, "invalid_title"),
        ({"title": "Turned\u202earound"}, "invalid_title"),
        ({"title": "Nul\x00"}, "invalid_title"),
        ({"readers": "roles"}, "invalid_readers"),
        ({"readers": "staff", "roles": ["manager"]}, "invalid_readers"),
        ({"title": "x" * 201}, None),
        ({"readers": "nobody"}, None),
        ({"readers": "roles", "roles": ["root"]}, None),
        ({"is_sample": None}, None),
        ({"is_sample": False}, "sample_data_only"),
        ({"file_name": "../../etc/passwd"}, None),
    ],
)
def test_refused_documents(session, call, change, code):
    body = {"title": "Shipping", "readers": "everyone", "is_sample": True} | change
    response = call("administrator", "POST", json=body)
    assert response.status_code == 422
    assert response.json().get("code") == code
    assert not audited(session)
    assert session.scalar(select(func.count()).select_from(Document)) == 0


def test_whether_it_is_sample_data_must_be_said(call):
    response = call("administrator", "POST", json={"title": "Shipping", "readers": "everyone"})
    assert response.status_code == 422


def test_a_real_document_takes_no_file(session, world, call, upload):  # D55
    """One that is in the database already, whatever route or command put it there."""
    admin = world.users["administrator"]
    real = make_document(session, admin, TITLE)
    assert outcome(upload(real.id)) == (422, "sample_data_only")
    make_version(session, real, admin, V.IN_REVIEW)
    session.commit()
    approve = f"/{real.id}/versions/1/approve"
    assert outcome(call("administrator", "POST", approve)) == (422, "sample_data_only")
    with pytest.raises(SampleDataOnlyError):  # not only in the route
        documents.create_document(
            session,
            build_caller_context(session, admin),
            title="Real",
            readers=DocumentReaders.STAFF,
            roles=[],
            is_sample=False,
        )
    assert session.scalar(select(DocumentVersion.status)) is V.IN_REVIEW
    assert session.scalar(select(func.count()).select_from(Document)) == 1


def test_a_title_is_used_once(session, world, call, document):
    body = {"title": " RETURN WINDOW ", "readers": "staff", "is_sample": True}
    assert outcome(call("administrator", "POST", json=body)) == (409, "title_taken")
    session.execute(
        update(Document).values(
            removed_at=func.now(), removed_by_user_id=world.users["administrator"].id
        )
    )
    session.expire_all()
    assert call("administrator", "POST", json=body).json()["title"] == "RETURN WINDOW"


# --- Uploading ------------------------------------------------------------------


def test_an_upload_is_stored_and_not_read_yet(session, world, call, document, upload):
    response = upload(document["id"])
    assert response.status_code == 202
    body = response.json()
    digest = sha256(TEXT.encode()).hexdigest()
    assert body["number"] == 1 and body["status"] == "uploaded"
    assert body["size_bytes"] == len(TEXT) and body["sha256"] == digest
    assert body["uploaded_by_user_id"] == str(world.users["administrator"].id)
    assert body["approved_by_user_id"] is None
    assert session.scalar(select(DocumentVersion.content)) == TEXT.encode()
    review = call("administrator", "GET", f"/{document['id']}/versions/1").json()
    assert review["text"] is None and review["passages"] == []
    assert ("document.version_uploaded", {
        "version": 1, "media_type": MARKDOWN, "size_bytes": len(TEXT), "sha256": digest
    }) in audited(session)  # fmt: skip


@pytest.mark.parametrize(
    ("media_type", "content", "expected"),
    [
        ("application/pdf", TEXT, (415, "unsupported_file")),
        ("text/plain", make_pdf(SECRET), (415, "unsupported_file")),
        ("text/plain", b"PK\x03\x04\x00", (415, "unsupported_file")),
        ("application/zip", b"PK\x03\x04\x00", (415, "unsupported_file")),
        ("application/msword", TEXT, (415, "unsupported_file")),
        ("multipart/form-data; boundary=x", TEXT, (415, "unsupported_file")),
        ("", TEXT, (415, "unsupported_file")),
        ("text/plain", b"", (422, "file_empty")),
    ],
)
def test_refused_files(session, document, upload, media_type, content, expected):
    response = upload(document["id"], content, media_type)
    assert outcome(response) == expected
    assert SECRET not in response.text
    assert session.scalar(select(func.count()).select_from(DocumentVersion)) == 0


def test_the_charset_does_not_matter(document, upload):
    assert upload(document["id"], TEXT, "Text/Markdown; charset=UTF-8").status_code == 202


@pytest.mark.parametrize(
    "name", ["../../etc/passwd", "a\\..\\b.pdf", "policy.pdf.exe", "x" * 5000, "<script>.md"]
)
def test_file_names_are_never_used(session, client, document, upload, caplog, name):
    caplog.set_level(logging.INFO)
    disposition = {"Content-Disposition": f'attachment; filename="{name}"', "X-File-Name": name}
    response = upload(document["id"], **disposition)
    assert response.status_code == 202
    logs = "".join(JsonFormatter().format(record) for record in caplog.records)
    for place in (response.text, logs, json.dumps(audited(session))):
        assert name not in place
    names = set(DocumentVersion.__table__.columns.keys())
    assert not {column for column in names if "name" in column or "path" in column}


def send_in_parts(app, path, headers, parts):
    """The status of a request, and how many parts of its body the application received."""
    received, statuses = [], []

    async def receive():
        if len(received) < len(parts):
            received.append(parts[len(received)])
            more = len(received) < len(parts)
            return {"type": "http.request", "body": received[-1], "more_body": more}
        await asyncio.sleep(3600)

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=20))
    return statuses[0], len(received)


def test_nothing_is_received_before_the_permission_is_checked(
    client, settings, world, auth, document
):
    path, parts = f"{DOCUMENTS}/{document['id']}/versions", [b"a" * 1000] * 10

    def send(name=None, path=path, **headers):
        login = auth(world.users[name]) if name else {}
        everything = login | {"content-type": "text/plain"} | headers
        return send_in_parts(client.app, path, everything, parts)

    assert send() == (401, 0)
    for name in set(world.users) - MANAGERS:
        assert send(name) == (403, 0)
    assert send("administrator", f"{DOCUMENTS}/{uuid4()}/versions") == (404, 0)
    assert send("administrator", f"{DOCUMENTS}/not-an-id/versions") == (422, 0)
    assert send("administrator", **{"content-type": "image/png"}) == (415, 0)
    assert send("administrator", **{"content-length": "5000001"}) == (413, 0)
    assert send("administrator") == (202, 10)


def test_too_large_is_noticed_while_receiving(session, client, settings, world, auth, document):
    path = f"{DOCUMENTS}/{document['id']}/versions"
    headers = auth(world.users["administrator"]) | {"content-type": "text/plain"}
    client.app.state.settings = settings.model_copy(update={"knowledge_max_file_bytes": 3000})
    parts = [b"a" * 1000] * 10
    for announced in ({}, {"content-length": "10"}, {"content-length": "nonsense"}):
        assert send_in_parts(client.app, path, headers | announced, parts) == (413, 4)
    assert session.scalar(select(func.count()).select_from(DocumentVersion)) == 0
    assert send_in_parts(client.app, path, headers, parts[:3]) == (202, 3)


def test_no_connection_is_held_while_a_file_arrives(live, engine, make_live_admin):
    """Otherwise a few slow uploads would leave none for anybody else."""
    admin, document_id = make_live_admin()
    with Session(engine, expire_on_commit=False) as session:
        caller = documents.reload_caller_context(session, admin.caller)
        documents.check_upload(session, caller, document_id)
        assert not session.in_transaction()


@pytest.mark.parametrize("status", V)
def test_when_another_version_may_be_uploaded(session, world, document, upload, status):
    admin = world.users["administrator"]
    make_version(session, session.get_one(Document, document["id"]), admin, status)
    response = upload(document["id"], "Some other text", "text/plain")
    if status in {V.UPLOADED, V.IN_REVIEW, V.INDEXING}:
        assert outcome(response) == (409, "version_in_progress")
    else:
        assert (response.status_code, response.json()["number"]) == (202, 2)


@pytest.mark.parametrize("status", [V.PUBLISHED, V.REPLACED, V.DISCARDED, V.FAILED])
def test_the_same_file_again(session, world, document, upload, status):
    admin = world.users["administrator"]
    row = session.get_one(Document, document["id"])
    make_version(session, row, admin, status, content=TEXT.encode())
    response = upload(document["id"])
    if status is V.PUBLISHED:
        assert outcome(response) == (409, "duplicate_version")
    else:  # for example to go back to an older version
        assert response.status_code == 202


def test_a_removed_document_takes_no_file(session, world, document, upload):
    admin = world.users["administrator"].id
    session.execute(update(Document).values(removed_at=func.now(), removed_by_user_id=admin))
    session.expire_all()
    assert outcome(upload(document["id"])) == (409, "document_removed")


# --- Reading and reviewing ------------------------------------------------------


def test_the_review_shows_everything(call, document, upload, read):
    upload(document["id"])
    assert read(document["id"]).status is V.IN_REVIEW
    review = call("administrator", "GET", f"/{document['id']}/versions/1").json()
    assert review["status"] == "in_review"
    assert (review["title"], review["is_sample"]) == (TITLE, True)
    assert review["text"] == TEXT.strip()
    passages = [
        (p["section"], p["page"], review["text"][p["start"] : p["end"]]) for p in review["passages"]
    ]
    assert passages == [
        ("Returns", None, f"{SECRET} after delivery."),
        ("Returns > Damaged", None, "Report damage within 7 days."),
    ]


def test_a_pdf_in_review(call, document, upload, read):
    upload(document["id"], make_pdf(f"{SECRET}.", "", "Last page."), "application/pdf")
    read(document["id"])
    review = call("administrator", "GET", f"/{document['id']}/versions/1").json()
    assert review["pages_without_text"] == [2]
    assert review["text"] == f"{SECRET}.\f\fLast page."
    assert [(p["section"], p["page"]) for p in review["passages"]] == [("Page 1", 1), ("Page 3", 3)]


@pytest.mark.parametrize(
    ("content", "limits", "code"),
    [
        (make_pdf(SECRET)[:200], {}, "file_unreadable"),
        (make_pdf("", ""), {}, "no_selectable_text"),
        (encrypt(make_pdf(SECRET), ""), {}, "file_encrypted"),
        (make_pdf(SECRET, SECRET), {"knowledge_max_pages": 1}, "file_too_long"),
        (make_pdf(SECRET, SECRET), {"knowledge_max_characters": 60}, "file_too_long"),
        (make_pdf(SECRET, SECRET), {"knowledge_max_passages": 1}, "file_too_long"),
    ],
)
def test_files_that_cannot_be_used(session, call, document, upload, read, content, limits, code):
    assert upload(document["id"], content, "application/pdf").status_code == 202
    version = read(document["id"], **limits)
    assert (version.status, version.failure_code) == (V.FAILED, code)
    shown = call("auditor", "GET", f"/{document['id']}").json()["versions"][0]
    assert (shown["status"], shown["failure_code"]) == ("failed", code)
    action, details = [row for row in audited(session) if row[0].endswith("_failed")][0]
    assert details["failure_code"] == code
    assert session.scalar(select(func.count()).select_from(DocumentChunk)) == 0
    # Another file can follow.
    assert upload(document["id"]).json()["number"] == 2


@pytest.mark.parametrize("status", set(V) - {V.UPLOADED})
def test_a_version_is_read_once(session, world, document, read, status):
    row = session.get_one(Document, document["id"])
    version = make_version(session, row, world.users["administrator"], status)
    session.commit()
    before = version.updated_at
    assert read(document["id"]).status is status
    assert session.scalar(select(DocumentVersion.updated_at)) == before
    assert session.scalar(select(func.count()).select_from(DocumentChunk)) == 0


def test_discarded_while_being_read(session, document, upload, call, read, monkeypatch):
    upload(document["id"])
    real = documents.document_files.extract

    def discard_first(*args):
        path = f"/{document['id']}/versions/1/discard"
        assert call("administrator", "POST", path).status_code == 200
        return real(*args)

    monkeypatch.setattr(documents.document_files, "extract", discard_first)
    assert read(document["id"]).status is V.DISCARDED
    assert session.scalar(select(func.count()).select_from(DocumentChunk)) == 0


# --- Discarding -----------------------------------------------------------------


@pytest.mark.parametrize("status", V)
def test_discarding(session, world, make_user, auth, client, document, status):
    row = session.get_one(Document, document["id"])
    version = make_version(session, row, world.users["administrator"], status)
    another = make_user(RoleName.ADMINISTRATOR, email="another@example.com")
    path = f"{DOCUMENTS}/{document['id']}/versions/1/discard"
    response = client.post(path, headers=auth(another))
    if status in {V.UPLOADED, V.IN_REVIEW, V.INDEXING}:
        assert response.json()["status"] == "discarded"
        (details,) = [d for action, d in audited(session) if action.endswith("_discarded")]
        assert details["version"] == 1
        assert outcome(client.post(path, headers=auth(another))) == (409, "version_state")
    else:
        assert outcome(response) == (409, "version_state")
        assert version.status is status


# --- Changing readers and removing -----------------------------------------------


def readers_request(call, document, **changes):
    body = {"row_version": document["row_version"], "readers": "roles", "roles": ["auditor"]}
    return call("administrator", "PUT", f"/{document['id']}/readers", json=body | changes)


def test_other_readers(session, call, document):
    # Only the roles change, which are in a table of their own.
    changed = readers_request(call, document, roles=["manager", "auditor"]).json()
    assert (changed["readers"], changed["roles"]) == ("roles", ["auditor", "manager"])
    assert changed["row_version"] == 2
    assert outcome(readers_request(call, document)) == (409, "stale_version")
    back = readers_request(call, changed, readers="everyone", roles=[]).json()
    assert (back["readers"], back["roles"], back["row_version"]) == ("everyone", [], 3)
    assert call("auditor", "GET", f"/{document['id']}").json() == back
    records = [details for action, details in audited(session, "document.readers_changed")]
    assert {"readers": "everyone", "roles": [], "before": {
        "readers": "roles", "roles": ["auditor", "manager"]
    }} in records  # fmt: skip
    assert len(records) == 2


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"roles": []}, "invalid_readers"),
        ({"readers": "staff"}, "invalid_readers"),
        ({"readers": "nobody"}, None),
        ({"roles": ["root"]}, None),
        ({"row_version": 0}, None),
        ({"row_version": None}, None),
        ({"title": "Other"}, None),
    ],
)
def test_refused_readers(call, document, change, code):
    response = readers_request(call, document, **change)
    assert (response.status_code, response.json().get("code")) == (422, code)
    assert call("administrator", "GET", f"/{document['id']}").json() == document


@pytest.mark.parametrize("status", V)
def test_removing_ends_every_status(session, world, call, document, status):
    row, admin = session.get_one(Document, document["id"]), world.users["administrator"]
    make_version(session, row, admin, status)
    session.commit()
    response = call("administrator", "POST", f"/{document['id']}/remove")
    assert response.status_code == 200
    body = response.json()
    was_final = status in {V.FAILED, V.REPLACED, V.DISCARDED, V.REMOVED}
    assert body["versions"][0]["status"] == (status if was_final else V.REMOVED)
    assert body["removed_by_user_id"] == str(admin.id) and body["removed_at"]
    (details,) = [details for action, details in audited(session, "document.removed")]
    assert details == {
        "readers": "roles",
        "roles": ["manager"],
        "versions": [] if was_final else [1],
    }


def test_a_removed_document_is_final(session, world, call, document, upload):
    upload(document["id"])
    gone = call("administrator", "POST", f"/{document['id']}/remove").json()
    for action in ("remove", "readers", "upload"):
        method, path, options = requests(document["id"])[action]
        response = call("administrator", method, path, **options)
        assert outcome(response) == (409, "document_removed"), action
    assert outcome(call("administrator", "POST", f"/{document['id']}/versions/1/discard")) == (
        409,
        "version_state",
    )
    # Its text stays for administrators (D44), and its title is free again.
    assert call("administrator", "GET", f"/{document['id']}/versions/1").status_code == 200
    assert call("auditor", "GET", f"/{document['id']}").json() == gone
    body = {"title": TITLE, "readers": "staff", "is_sample": True}
    assert call("administrator", "POST", json=body).status_code == 201


# --- Lists, audit and logs ------------------------------------------------------


def test_lists_show_no_text(session, world, call, document, upload, read):
    upload(document["id"])
    read(document["id"])
    make_document(session, world.users["administrator"], "a first title")  # not a sample
    page = call("auditor", "GET")
    assert page.json()["total"] == 2
    assert [d["title"] for d in page.json()["items"]] == ["a first title", TITLE]
    assert [d["is_sample"] for d in page.json()["items"]] == [False, True]
    assert [v["status"] for v in page.json()["items"][1]["versions"]] == ["in_review"]
    detail = call("auditor", "GET", f"/{document['id']}")
    for response in (page, detail):
        assert SECRET not in response.text and "Damaged" not in response.text
    second = call("auditor", "GET", params={"limit": 1, "offset": 1}).json()
    assert [d["title"] for d in second["items"]] == [TITLE] and second["total"] == 2


def test_every_look_is_audited(session, call, document, upload, read):
    upload(document["id"])
    read(document["id"])
    before = audited(session)
    call("auditor", "GET")
    call("auditor", "GET", f"/{document['id']}")
    call("administrator", "GET", f"/{document['id']}/versions/1")
    call("administrator", "GET", f"/{uuid4()}")
    new = [record for record in audited(session) if record not in before]
    assert sorted(new, key=str) == [
        ("document.listed", {"limit": 50, "offset": 0, "document_ids": [document["id"]]}),
        ("document.viewed", {"found": False}),
        ("document.viewed", {"found": True, "version": 1}),
        ("document.viewed", {"found": True}),
    ]


def test_nothing_is_shown_or_saved_without_its_audit_record(
    client, session, call, document, upload, monkeypatch
):
    upload(document["id"])

    def fail(*_args, **_kwargs):
        raise RuntimeError("audit is down")

    monkeypatch.setattr(audit, "record", fail)
    for action, (method, path, options) in requests(document["id"]).items():
        if action in ("upload", "approve", "retry"):
            continue  # refused in this state: see test_knowledge_worker
        with pytest.raises(RuntimeError):
            call("administrator", method, path, **options)
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(Document)) == 1
    assert session.scalar(select(DocumentVersion.status)) is V.UPLOADED


def test_texts_and_titles_stay_out_of_audit_and_logs(session, call, document, upload, read, caplog):
    caplog.set_level(logging.DEBUG)
    upload(document["id"])
    read(document["id"])
    call("administrator", "GET", f"/{document['id']}/versions/1")
    call("administrator", "POST", f"/{document['id']}/versions/1/discard")
    upload(document["id"], make_pdf(f"({SECRET}")[:350], "application/pdf")
    read(document["id"])
    logs = "".join(JsonFormatter().format(record) for record in caplog.records)
    assert "document version read" in logs
    everything = logs + json.dumps(audited(session, ""))
    for secret in (SECRET, "30 calendar", "Damaged", TITLE):
        assert secret not in everything


def test_openapi_documents_the_error_codes(client):
    denied = {"403": {"forbidden", "role_conflict"}}
    missing = denied | {"404": {"document_not_found"}}
    version = f"{DOCUMENTS}/{{document_id}}/versions/{{number}}"
    assert documented_codes(client, "post", DOCUMENTS) == denied | {
        "409": {"title_taken", "concurrent_update"},
        "422": {"sample_data_only", "invalid_title", "invalid_readers"},
    }
    assert documented_codes(client, "get", DOCUMENTS) == denied
    assert documented_codes(client, "get", f"{DOCUMENTS}/{{document_id}}") == missing
    assert documented_codes(client, "post", f"{DOCUMENTS}/{{document_id}}/versions") == missing | {
        "409": {
            "document_removed",
            "version_in_progress",
            "duplicate_version",
            "concurrent_update",
        },
        "413": {"file_too_large"},
        "415": {"unsupported_file"},
        "422": {"sample_data_only", "file_empty"},
    }
    assert documented_codes(client, "get", version) == missing
    assert documented_codes(client, "post", f"{version}/discard") == missing | {
        "409": {"version_state", "concurrent_update"}
    }
    assert documented_codes(client, "put", f"{DOCUMENTS}/{{document_id}}/readers") == missing | {
        "409": {"document_removed", "stale_version", "concurrent_update"},
        "422": {"invalid_readers"},
    }
    assert documented_codes(client, "post", f"{DOCUMENTS}/{{document_id}}/remove") == missing | {
        "409": {"document_removed", "concurrent_update"}
    }
    assert documented_codes(client, "post", f"{version}/retry") == missing | {
        "409": {"version_state", "knowledge_search_off", "concurrent_update"}
    }
    assert documented_codes(client, "post", f"{version}/approve") == {
        "403": {"forbidden", "role_conflict", "not_uploader"},
        "404": {"document_not_found"},
        "409": {"document_removed", "version_state", "knowledge_search_off", "concurrent_update"},
        "422": {"sample_data_only"},
    }
    paths = client.get("/openapi.json").json()["paths"]
    body = paths[f"{DOCUMENTS}/{{document_id}}/versions"]["post"]["requestBody"]
    assert set(body["content"]) == {m.value for m in MediaType}


# --- At the same moment ---------------------------------------------------------


@pytest.fixture
def make_live_admin(engine, live, password_hash):
    """Committed administrators and, once, a committed document."""
    from types import SimpleNamespace

    def make(name="admin"):
        with Session(engine, expire_on_commit=False) as session:
            user = User(
                email=f"{name}@example.com",
                full_name=name,
                password_hash=password_hash,
                roles=[get_role(session, RoleName.ADMINISTRATOR)],
            )
            session.add(user)
            session.flush()
            document = session.scalar(select(Document))
            document = document or make_document(
                session, user, TITLE, DocumentReaders.STAFF, is_sample=True
            )
            session.commit()
            caller = build_caller_context(session, user)
        return SimpleNamespace(user=user, caller=caller), document.id

    return make


def test_two_uploads_at_once(engine, make_live_admin):
    (first, document_id), (second, _) = make_live_admin("one"), make_live_admin("two")
    results = run_together(
        *(
            in_own_session(
                engine,
                admin.user,
                documents.upload_version,
                document_id,
                media_type=MediaType.TEXT,
                content=content,
            )
            for admin, content in ((first, b"First"), (second, b"Second"))
        )
    )
    assert sorted(type(r) for r in results if not isinstance(r, documents.VersionView)) == [
        VersionInProgressError
    ]
    with Session(engine) as session:
        assert session.scalars(select(DocumentVersion.number)).all() == [1]


def test_the_same_title_at_once(engine, make_live_admin):
    (first, _), (second, _) = make_live_admin("one"), make_live_admin("two")
    options = {"readers": DocumentReaders.STAFF, "roles": [], "is_sample": True}
    results = run_together(
        *(
            in_own_session(engine, admin.user, documents.create_document, title=title, **options)
            for admin, title in ((first, "Shipping"), (second, "SHIPPING"))
        )
    )
    assert [type(r) for r in results if not isinstance(r, documents.DocumentView)] == [
        TitleTakenError
    ]


def test_two_changes_of_the_readers_at_once(engine, make_live_admin):
    (first, document_id), (second, _) = make_live_admin("one"), make_live_admin("two")
    results = run_together(
        *(
            in_own_session(
                engine,
                admin.user,
                documents.change_readers,
                document_id,
                row_version=1,
                readers=DocumentReaders.ROLES,
                roles=[role],
            )
            for admin, role in ((first, RoleName.MANAGER), (second, RoleName.AUDITOR))
        )
    )
    assert [type(r) for r in results if not isinstance(r, documents.DocumentView)] == [
        StaleDocumentError
    ]
    with Session(engine) as session:
        (view,) = session.scalars(select(Document))
        assert (view.version, len(view.reader_roles)) == (2, 1)


def test_removed_and_uploaded_at_once(engine, make_live_admin):
    """Whichever comes first, nothing is left that could still be published."""
    (first, document_id), (second, _) = make_live_admin("one"), make_live_admin("two")
    options = {"media_type": MediaType.TEXT, "content": b"Text"}
    run_together(
        in_own_session(engine, first.user, documents.remove_document, document_id),
        in_own_session(engine, second.user, documents.upload_version, document_id, **options),
    )
    with Session(engine) as session:
        assert session.scalar(select(Document.removed_at)) is not None
        assert set(session.scalars(select(DocumentVersion.status))) <= {V.REMOVED}


def test_a_role_lost_just_before_a_change(engine, make_live_admin):
    admin, document_id = make_live_admin()
    with Session(engine) as other:
        other.execute(delete(UserRole).where(UserRole.user_id == admin.user.id))
        other.commit()
    readers = {"row_version": 1, "readers": DocumentReaders.EVERYONE, "roles": []}
    with Session(engine) as session:
        for change, options in (
            (documents.change_readers, readers),
            (documents.remove_document, {}),
        ):
            with pytest.raises(documents.DocumentPermissionError):
                change(session, admin.caller, document_id, **options)
    with Session(engine) as session:
        row = session.scalars(select(Document)).one()
        assert (row.readers, row.removed_at) == (DocumentReaders.STAFF, None)


def test_read_by_two_workers_at_once(engine, settings, make_live_admin):
    admin, document_id = make_live_admin()
    with Session(engine, expire_on_commit=False) as session:
        version = make_version(session, session.get(Document, document_id), admin.user)
        session.commit()

    def read():
        with Session(engine, expire_on_commit=False) as session:
            documents.read_version(session, settings, version.id)

    run_together(read, read)
    with Session(engine) as session:
        assert session.scalar(select(DocumentVersion.status)) is VersionStatus.IN_REVIEW
        assert session.scalars(select(DocumentChunk.position)).all() == [0]


def test_a_role_lost_while_the_file_arrived(engine, make_live_admin):
    admin, document_id = make_live_admin()
    with Session(engine, expire_on_commit=False) as session:
        documents.check_upload(session, admin.caller, document_id)
        with Session(engine) as other:
            other.execute(delete(UserRole).where(UserRole.user_id == admin.user.id))
            other.commit()
        with pytest.raises(documents.DocumentPermissionError):
            documents.upload_version(
                session, admin.caller, document_id, media_type=MediaType.TEXT, content=b"Text"
            )
        assert session.scalar(select(func.count()).select_from(DocumentVersion)) == 0


def test_a_look_is_saved_before_it_is_answered(engine, make_live_admin):
    """Read back on another connection: an uncommitted record would vanish with a crash."""
    admin, document_id = make_live_admin()
    with Session(engine, expire_on_commit=False) as session:
        make_version(session, session.get(Document, document_id), admin.user)
        session.commit()
        for action, look in (
            ("document.listed", lambda: documents.list_documents(session, admin.caller, 10, 0)),
            ("document.viewed", lambda: documents.get_document(session, admin.caller, document_id)),
            ("document.viewed", lambda: documents.review_version(
                session, admin.caller, document_id, 1
            )),
        ):  # fmt: skip
            with Session(engine) as other:
                before = len(audited(other, action))
            look()
            with Session(engine) as other:
                assert len(audited(other, action)) == before + 1


def test_a_role_lost_just_before_creating(engine, make_live_admin):
    admin, _ = make_live_admin()
    with Session(engine) as other:
        other.execute(delete(UserRole).where(UserRole.user_id == admin.user.id))
        other.commit()
    options = {"readers": DocumentReaders.STAFF, "roles": [], "is_sample": True}
    with Session(engine) as session, pytest.raises(documents.DocumentPermissionError):
        documents.create_document(session, admin.caller, title="Late", **options)


def test_an_upload_waits_for_other_changes_to_the_document(engine, make_live_admin, monkeypatch):
    admin, document_id = make_live_admin()
    monkeypatch.setattr("app.services.case_assignment.LOCK_TIMEOUT_MS", 200)
    options = {"media_type": MediaType.TEXT, "content": b"Text"}
    with Session(engine) as holder, Session(engine) as session:
        documents.document_repository.lock(holder, document_id)
        with pytest.raises(ConcurrentUpdateError):
            documents.upload_version(session, admin.caller, document_id, **options)


def test_a_passage_saved_late_holds_up_the_review(engine, make_live_admin):
    """The trigger locks the version, so no passage slips into one under review."""
    admin, document_id = make_live_admin()
    with Session(engine, expire_on_commit=False) as session:
        version = make_version(session, session.get(Document, document_id), admin.user)
        session.commit()
    with Session(engine) as late, Session(engine) as other:
        late.add(
            DocumentChunk(
                version_id=version.id,
                position=0,
                section="Document",
                start_offset=0,
                end_offset=4,
                text="Late",
            )
        )
        late.flush()
        other.execute(text("SET lock_timeout = 200"))
        with pytest.raises(OperationalError, match="lock timeout"):
            other.execute(
                update(DocumentVersion).values(status=V.IN_REVIEW, extracted_text="Some text")
            )
