"""Every role against every kind of reader and status (Phase 4 design, section 4)."""

import ast
from datetime import UTC, datetime, timedelta
from itertools import chain, combinations
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.config import EmbeddingProvider
from app.models import DocumentReaders, IndexingState, RoleName, VersionStatus
from app.services import knowledge_policy as policy
from app.services.errors import (
    DocumentPermissionError,
    DocumentRemovedError,
    NotUploaderError,
    SampleDataOnlyError,
    VersionStateError,
)
from app.services.knowledge_policy import DocumentFacts, VersionFacts
from tests.conftest import make_settings
from tests.unit.test_case_policy import context, customer

R, D, V = RoleName, DocumentReaders, VersionStatus
STAFF = [R.SUPPORT_AGENT, R.MANAGER, R.ADMINISTRATOR, R.AUDITOR]
# Nobody, a customer, and every combination of staff roles.
CALLERS = {
    "nobody": context(),
    "customer": customer(),
    "unlinked customer": customer(None),
    **{
        "+".join(roles): context(*roles)
        for roles in chain.from_iterable(combinations(STAFF, n) for n in range(1, 5))
    },
}
ROLES_OF = {
    name: set(caller.staff_roles) | ({R.CUSTOMER} if caller.is_customer else set())
    for name, caller in CALLERS.items()
}
every_caller = pytest.mark.parametrize("name", CALLERS)


def document(readers=D.EVERYONE, *roles, is_removed=False, is_sample=True):
    return DocumentFacts(readers, frozenset(roles), is_removed=is_removed, is_sample=is_sample)


def version(status=V.IN_REVIEW, uploader=None):
    return VersionFacts(status=status, uploaded_by_user_id=uploader or uuid4())


def kind_of(denial):
    return type(denial) if denial else None


@every_caller
def test_who_finds_a_published_document(name):
    caller, roles = CALLERS[name], ROLES_OF[name]
    found = lambda facts: policy.may_find(caller, facts, V.PUBLISHED)  # noqa: E731
    assert found(document(D.EVERYONE)) is bool(roles)
    assert found(document(D.STAFF)) is bool(roles - {R.CUSTOMER})
    for role in R:
        assert found(document(D.ROLES, role)) is (role in roles)
    assert found(document(D.ROLES, R.MANAGER, R.CUSTOMER)) is bool(roles & {R.MANAGER, R.CUSTOMER})
    # Fails closed: roles decide, but none are named.
    assert found(document(D.ROLES)) is False


@every_caller
@pytest.mark.parametrize("status", V)
def test_only_published_versions_are_found(name, status):
    caller = CALLERS[name]
    for readers in (document(D.EVERYONE), document(D.STAFF), document(D.ROLES, *R)):
        if status is not V.PUBLISHED:
            assert not policy.may_find(caller, readers, status)
        removed = document(readers.readers, *readers.roles, is_removed=True)
        assert not policy.may_find(caller, removed, status)


@every_caller
def test_the_scope_for_queries_matches_the_rule(name):
    caller = CALLERS[name]
    scope = policy.reader_scope(caller)
    assert D.ROLES not in scope.readers
    for facts in (document(D.EVERYONE), document(D.STAFF), *(document(D.ROLES, r) for r in R)):
        in_scope = facts.readers in scope.readers or (
            facts.readers is D.ROLES and bool(facts.roles & scope.roles)
        )
        assert in_scope is policy.may_find(caller, facts, V.PUBLISHED)


@every_caller
def test_who_manages_and_who_lists(name):
    caller, roles = CALLERS[name], ROLES_OF[name]
    manages = R.ADMINISTRATOR in roles
    assert (policy.deny_manage(caller) is None) is manages
    assert (policy.deny_list(caller) is None) is bool(roles & {R.ADMINISTRATOR, R.AUDITOR})  # D43
    expected = None if manages else DocumentPermissionError
    assert kind_of(policy.deny_upload(caller, document())) is expected
    own = version(uploader=caller.user_id)
    assert kind_of(policy.deny_approve(caller, document(), own)) is expected
    assert kind_of(policy.deny_discard(caller, own)) is expected
    stuck = version(V.INDEXING)
    assert kind_of(policy.deny_retry(caller, stuck, needs_attention=True)) is expected


@pytest.mark.parametrize("status", V)
def test_what_each_status_allows(status):
    admin = context(R.ADMINISTRATOR)
    own, others = version(status, admin.user_id), version(status)

    def expect(condition):
        return None if condition else VersionStateError

    approve = policy.deny_approve(admin, document(), own)
    assert kind_of(approve) is expect(status is V.IN_REVIEW)
    # D42: whoever else asks is refused, whatever the status.
    assert kind_of(policy.deny_approve(admin, document(), others)) is NotUploaderError
    in_progress = status in {V.UPLOADED, V.IN_REVIEW, V.INDEXING}
    for each in (own, others):
        assert kind_of(policy.deny_discard(admin, each)) is expect(in_progress)
        assert kind_of(policy.deny_retry(admin, each, needs_attention=True)) is expect(
            status is V.INDEXING
        )
        assert kind_of(policy.deny_retry(admin, each, needs_attention=False)) is VersionStateError
    assert policy.may_publish(document(), status) is (status is V.INDEXING)


def test_a_removed_document_takes_nothing_more():
    admin, removed = context(R.ADMINISTRATOR), document(is_removed=True)
    assert kind_of(policy.deny_upload(admin, removed)) is DocumentRemovedError
    own = version(uploader=admin.user_id)
    assert kind_of(policy.deny_approve(admin, removed, own)) is DocumentRemovedError
    assert not policy.may_publish(removed, V.INDEXING)


def test_real_documents_are_refused_for_now():  # D55
    admin, real = context(R.ADMINISTRATOR), document(is_sample=False)
    own = version(uploader=admin.user_id)
    assert kind_of(policy.deny_real_data(is_sample=False)) is SampleDataOnlyError
    assert policy.deny_real_data(is_sample=True) is None
    assert kind_of(policy.deny_upload(admin, real)) is SampleDataOnlyError
    assert kind_of(policy.deny_approve(admin, real, own)) is SampleDataOnlyError
    # Who may not manage documents learns nothing about one.
    assert kind_of(policy.deny_upload(context(R.MANAGER), real)) is DocumentPermissionError


def test_when_indexing_needs_attention():
    now = datetime(2026, 12, 24, tzinfo=UTC)
    later, pending = now + timedelta(seconds=1), IndexingState.PENDING
    assert policy.needs_attention(pending, 5, None, now)
    assert policy.needs_attention(pending, 5, now, now)  # the last attempt died
    assert not policy.needs_attention(pending, 5, later, now)  # it is still running
    assert not policy.needs_attention(pending, 4, None, now)
    assert not policy.needs_attention(IndexingState.READY, 5, None, now)


def test_roles_are_named_exactly_when_they_decide():
    for readers in D:
        assert policy.are_valid_readers(readers, [R.MANAGER]) is (readers is D.ROLES)
        assert policy.are_valid_readers(readers, []) is (readers is not D.ROLES)


def test_policy_module_is_pure():
    tree = ast.parse(Path(policy.__file__).read_text())
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(isinstance(node, ast.Import) for node in ast.walk(tree))
    assert imported <= {
        "collections.abc",
        "dataclasses",
        "datetime",
        "uuid",
        "app.models",
        "app.services.case_policy",
        "app.services.errors",
    }


# --- Settings -------------------------------------------------------------------

QDRANT = {"qdrant_url": "http://qdrant.invalid:6333", "qdrant_api_key": "synthetic-key-31x"}
GOOGLE = QDRANT | {
    "embedding_provider": "google",
    "google_cloud_project": "synthetic-project",
    "google_cloud_location": "asia-south1",
}


def test_real_embeddings_are_off_by_default(monkeypatch):  # D41
    assert make_settings().embedding_provider is EmbeddingProvider.OFF
    monkeypatch.setenv("EMBEDDING_PROVIDER", "")
    # Google's own variables never switch it on.
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "synthetic-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "asia-south1")
    assert make_settings().embedding_provider is EmbeddingProvider.OFF


@pytest.mark.parametrize("missing", ["google_cloud_project", "google_cloud_location", *QDRANT])
def test_an_incomplete_google_setting_stops_startup(missing):
    with pytest.raises(ValidationError, match=missing.upper()) as error:
        make_settings(**GOOGLE | {missing: ""})
    assert "synthetic-key-31x" not in str(error.value)


def test_even_a_complete_google_setting_is_refused_for_now():
    with pytest.raises(ValidationError, match="not available yet"):
        make_settings(**GOOGLE)


def test_fake_embeddings_are_for_development_only():
    fake = QDRANT | {"embedding_provider": "fake"}
    assert make_settings(**fake).embedding_provider is EmbeddingProvider.FAKE
    with pytest.raises(ValidationError, match="not allowed in production"):
        make_settings(**fake, environment="production")
    for missing in QDRANT:
        with pytest.raises(ValidationError, match="needs QDRANT_URL and QDRANT_API_KEY"):
            make_settings(**fake | {missing: ""})


def test_the_qdrant_key_is_a_secret():
    settings = make_settings(**QDRANT)
    assert "synthetic-key-31x" not in repr(settings) + str(settings.model_dump())
    with pytest.raises(ValidationError):
        make_settings(qdrant_api_key="replace-me")


@pytest.mark.parametrize(
    ("name", "default", "wrong"),
    [
        ("knowledge_max_file_bytes", 5_000_000, (0, 50_000_001)),
        ("knowledge_max_pages", 200, (0, 2001)),
        ("knowledge_max_characters", 500_000, (0, 5_000_001)),
        ("knowledge_max_passages", 2000, (0, 20_001)),
        ("knowledge_read_seconds", 30, (0, 301)),
        ("knowledge_read_memory_mb", 512, (127, 4097)),
    ],
)
def test_file_limits(name, default, wrong):  # D47
    assert getattr(make_settings(), name) == default
    for value in wrong:
        with pytest.raises(ValidationError):
            make_settings(**{name: value})
