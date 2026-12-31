"""Domain errors: fixed statuses, codes and messages, never caller input."""

import inspect
from http import HTTPStatus

import pytest

from app.services import errors
from app.services.errors import (
    ConflictError,
    DomainError,
    LimitReachedError,
    NotFoundError,
    PermissionDeniedError,
    RuleViolationError,
)

EXPECTED = {
    "CaseNotFoundError": (NotFoundError, 404, "case_not_found"),
    "TeamNotFoundError": (NotFoundError, 404, "team_not_found"),
    "ApprovalNotFoundError": (NotFoundError, 404, "approval_not_found"),
    "OwnProposalError": (PermissionDeniedError, 403, "own_proposal"),
    "ForeignOriginError": (PermissionDeniedError, 403, "foreign_origin"),
    "ApprovalOpenError": (ConflictError, 409, "approval_open"),
    "AlreadyRefundedError": (ConflictError, 409, "already_refunded"),
    "OrderChangedError": (ConflictError, 409, "order_changed"),
    "ProposerNotEligibleError": (ConflictError, 409, "proposer_not_eligible"),
    "ApproverNotEligibleError": (ConflictError, 409, "approver_not_eligible"),
    "AlreadyDecidedError": (ConflictError, 409, "already_decided"),
    "AgentActionsOffError": (ConflictError, 409, "agent_actions_off"),
    "CaseChangedError": (ConflictError, 409, "case_changed"),
    "RunEndedError": (ConflictError, 409, "run_ended"),
    "RunUnfinishedError": (ConflictError, 409, "run_unfinished"),
    "RunFinishedError": (ConflictError, 409, "run_finished"),
    "RefundApprovedError": (ConflictError, 409, "refund_already_approved"),
    "ApprovalExpiredError": (ConflictError, 409, "approval_expired"),
    "CaseWithoutOrderError": (RuleViolationError, 422, "case_without_order"),
    "UnsupportedCurrencyError": (RuleViolationError, 422, "unsupported_currency"),
    "NotRefundableError": (RuleViolationError, 422, "not_refundable"),
    "AmountOverLimitError": (RuleViolationError, 422, "amount_over_limit"),
    "CasePermissionError": (PermissionDeniedError, 403, "forbidden"),
    "RoleConflictError": (PermissionDeniedError, 403, "role_conflict"),
    "InvalidTransitionError": (ConflictError, 409, "invalid_transition"),
    "CaseClosedError": (ConflictError, 409, "case_closed"),
    "AssigneeRequiredError": (ConflictError, 409, "assignee_required"),
    "AlreadyAssignedError": (ConflictError, 409, "already_assigned"),
    "NotClaimableError": (ConflictError, 409, "not_claimable"),
    "MembershipConflictError": (ConflictError, 409, "membership_conflict"),
    "StaleCaseError": (ConflictError, 409, "stale_version"),
    "ConcurrentUpdateError": (ConflictError, 409, "concurrent_update"),
    "DocumentNotFoundError": (NotFoundError, 404, "document_not_found"),
    "DocumentPermissionError": (PermissionDeniedError, 403, "forbidden"),
    "NotUploaderError": (PermissionDeniedError, 403, "not_uploader"),
    "DocumentRemovedError": (ConflictError, 409, "document_removed"),
    "TitleTakenError": (ConflictError, 409, "title_taken"),
    "VersionInProgressError": (ConflictError, 409, "version_in_progress"),
    "DuplicateVersionError": (ConflictError, 409, "duplicate_version"),
    "VersionStateError": (ConflictError, 409, "version_state"),
    "InvalidQuestionError": (RuleViolationError, 422, "invalid_question"),
    "TooManyDocumentsError": (ConflictError, 409, "too_many_documents"),
    "SearchUnavailableError": (DomainError, 503, "unavailable"),
    "StaleDocumentError": (ConflictError, 409, "stale_version"),
    "SearchLimitError": (LimitReachedError, 429, "search_limit_reached"),
    "DraftsOffError": (ConflictError, 409, "drafts_off"),
    "SignInLimitError": (LimitReachedError, 429, "sign_in_limit_reached"),
    "DraftLimitError": (LimitReachedError, 429, "draft_limit_reached"),
    "DraftBudgetError": (LimitReachedError, 503, "draft_budget_reached"),
    "DraftNotFoundError": (NotFoundError, 404, "draft_not_found"),
    "NothingToDecideError": (ConflictError, 409, "nothing_to_decide"),
    "DraftDecidedError": (ConflictError, 409, "draft_already_decided"),
    "DraftExpiredError": (ConflictError, 409, "draft_expired"),
    "DraftOutdatedError": (ConflictError, 409, "draft_outdated"),
    "SourceLossNotConfirmedError": (RuleViolationError, 422, "source_loss_not_confirmed"),
    "SourcesNotEditableError": (RuleViolationError, 422, "sources_not_editable"),
    "SampleCaseOnlyError": (RuleViolationError, 422, "sample_data_only"),
    "SearchNeedsAttentionError": (DomainError, 503, "search_needs_attention"),
    "SampleDataOnlyError": (RuleViolationError, 422, "sample_data_only"),
    "KnowledgeSearchOffError": (ConflictError, 409, "knowledge_search_off"),
    "FileTooLargeError": (DomainError, 413, "file_too_large"),
    "UnsupportedFileError": (DomainError, 415, "unsupported_file"),
    "EmptyFileError": (RuleViolationError, 422, "file_empty"),
    "InvalidTitleError": (RuleViolationError, 422, "invalid_title"),
    "InvalidReadersError": (RuleViolationError, 422, "invalid_readers"),
    "ServiceBusyError": (DomainError, 503, "unavailable"),
    "RequestIdReusedError": (ConflictError, 409, "request_id_reused"),
    "AssigneeNotEligibleError": (RuleViolationError, 422, "assignee_not_eligible"),
    "InactiveTeamError": (RuleViolationError, 422, "inactive_team"),
    "MissingContentError": (RuleViolationError, 422, "missing_content"),
    "InvalidContentError": (RuleViolationError, 422, "invalid_content"),
    "UnexpectedContentError": (RuleViolationError, 422, "unexpected_content"),
    "InvalidCaseTextError": (RuleViolationError, 422, "invalid_case_text"),
    "InvalidNoteTextError": (RuleViolationError, 422, "invalid_note_text"),
    "OrderNotAvailableError": (RuleViolationError, 422, "order_not_available"),
}
BASES = {
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    ConflictError,
    LimitReachedError,
    RuleViolationError,
}


def concrete_errors():
    return {
        name: cls
        for name, cls in vars(errors).items()
        if inspect.isclass(cls) and issubclass(cls, DomainError) and cls not in BASES
    }


def test_every_error_is_listed_with_its_status_and_code():
    assert set(concrete_errors()) == set(EXPECTED)


@pytest.mark.parametrize(("name", "expected"), EXPECTED.items())
def test_error_status_and_code(name, expected):
    base, status, code = expected
    cls = concrete_errors()[name]
    assert issubclass(cls, base)
    assert cls.status == HTTPStatus(status)
    assert cls.code == code
    error = cls()
    assert str(error) == cls.message
    assert error.message.endswith(".")


def test_base_statuses():
    assert NotFoundError.status == 404
    assert PermissionDeniedError.status == 403
    assert ConflictError.status == 409
    assert RuleViolationError.status == 422


@pytest.mark.parametrize("cls", list(concrete_errors().values()))
def test_errors_cannot_carry_input(cls):
    with pytest.raises(TypeError):
        cls("SELECT * FROM users; customer said: my card is 4111")


def test_messages_reveal_no_internals():
    for cls in concrete_errors().values():
        text = cls.message.lower()
        for leak in ("sql", "constraint", "sqlstate", "55p03", "40p01", "postgres", "uuid"):
            assert leak not in text, (cls.__name__, leak)
