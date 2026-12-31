"""Domain errors for case management, each with a fixed HTTP status and code.

Messages are fixed text. Errors take no arguments, so they can never carry
user input, free text, SQL or database messages. The API layer maps them to
responses in app/main.py.

Phase 1 errors (OrderNotFoundError and others) are deliberately left as they are.
"""

from http import HTTPStatus
from typing import ClassVar


class DomainError(Exception):
    status: ClassVar[HTTPStatus] = HTTPStatus.INTERNAL_SERVER_ERROR
    code: ClassVar[str] = "error"
    message: ClassVar[str] = "The request could not be completed."

    def __init__(self) -> None:
        super().__init__(self.message)


# --- 404: missing, or not visible to the caller ---------------------------------


class NotFoundError(DomainError):
    status = HTTPStatus.NOT_FOUND
    code = "not_found"
    message = "Not found."


class CaseNotFoundError(NotFoundError):
    code = "case_not_found"
    message = "Case not found."


class TeamNotFoundError(NotFoundError):
    code = "team_not_found"
    message = "Support team not found."


class ApprovalNotFoundError(NotFoundError):
    code = "approval_not_found"
    message = "Approval request not found."


class DraftNotFoundError(NotFoundError):
    code = "draft_not_found"
    message = "AI draft not found."


class DocumentNotFoundError(NotFoundError):
    code = "document_not_found"
    message = "Document or version not found."


# --- 403: visible, but not permitted --------------------------------------------


class PermissionDeniedError(DomainError):
    status = HTTPStatus.FORBIDDEN
    code = "forbidden"
    message = "Insufficient permissions."


class CasePermissionError(PermissionDeniedError):
    code = "forbidden"
    message = "Insufficient permissions."


class RoleConflictError(PermissionDeniedError):
    """The user holds the customer role and a staff role (R3)."""

    code = "role_conflict"
    message = "This account's roles do not allow case operations."


class OwnProposalError(PermissionDeniedError):
    code = "own_proposal"
    message = "You cannot decide on your own proposal."


class ForeignOriginError(PermissionDeniedError):
    """A browser sent this from another site, or did not say from where."""

    code = "foreign_origin"
    message = "This request did not come from the web app."


class DocumentPermissionError(PermissionDeniedError):
    code = "forbidden"
    message = "Insufficient permissions."


class NotUploaderError(PermissionDeniedError):
    """D42"""

    code = "not_uploader"
    message = "Only the administrator who uploaded this version can approve it."


# --- 409: the case's state or a concurrent change prevents it -------------------


class ConflictError(DomainError):
    status = HTTPStatus.CONFLICT
    code = "conflict"
    message = "The request conflicts with the current state."


class InvalidTransitionError(ConflictError):
    code = "invalid_transition"
    message = "This status change is not allowed."


class CaseClosedError(ConflictError):
    code = "case_closed"
    message = "The case is closed."


class AssigneeRequiredError(ConflictError):
    code = "assignee_required"
    message = "The case must be assigned first."


class AlreadyAssignedError(ConflictError):
    code = "already_assigned"
    message = "The case is already assigned."


class NotClaimableError(ConflictError):
    code = "not_claimable"
    message = "The case cannot be claimed in its current status."


class MembershipConflictError(ConflictError):
    code = "membership_conflict"
    message = "The team membership cannot be changed."


class StaleCaseError(ConflictError):
    code = "stale_version"
    message = "The case was changed by someone else. Reload and try again."


class StaleDocumentError(ConflictError):
    code = "stale_version"
    message = "The document was changed by someone else. Reload and try again."


class ConcurrentUpdateError(ConflictError):
    """Lock timeout or deadlock; raised only after the transaction is rolled back."""

    code = "concurrent_update"
    message = "Another change was in progress, so nothing was saved. Try again."


class RequestIdReusedError(ConflictError):
    """A call repeats an earlier request ID, but asks for something else (D36)."""

    code = "request_id_reused"
    message = "This request ID was already used for something else."


class ApprovalOpenError(ConflictError):
    """The case or its order already has a request that is not finished."""

    code = "approval_open"
    message = "An approval request is still open."


class AlreadyRefundedError(ConflictError):
    code = "already_refunded"
    message = "The order has already been refunded."


class AlreadyDecidedError(ConflictError):
    code = "already_decided"
    message = "The approval request is no longer pending."


class ApprovalExpiredError(ConflictError):
    code = "approval_expired"
    message = "The approval request has expired."


class OrderChangedError(ConflictError):
    code = "order_changed"
    message = "The order has changed since the refund was proposed."


class ProposerNotEligibleError(ConflictError):
    code = "proposer_not_eligible"
    message = "The proposer may no longer propose this refund."


class ApproverNotEligibleError(ConflictError):
    """Never sent to a client: its code explains why an approved refund did not run."""

    code = "approver_not_eligible"
    message = "The approver may no longer approve this refund."


class DocumentRemovedError(ConflictError):
    code = "document_removed"
    message = "The document has been removed."


class TitleTakenError(ConflictError):
    code = "title_taken"
    message = "Another document already has this title."


class VersionInProgressError(ConflictError):
    code = "version_in_progress"
    message = "Another version of this document is not finished yet."


class DuplicateVersionError(ConflictError):
    code = "duplicate_version"
    message = "This file is the same as the current version."


class VersionStateError(ConflictError):
    code = "version_state"
    message = "The version's current status does not allow this."


class KnowledgeSearchOffError(ConflictError):
    code = "knowledge_search_off"
    message = "The knowledge search is switched off."


class CaseChangedError(ConflictError):
    """The AI asked, and whoever decides has not seen the newest changes of the case (D111)."""

    code = "case_changed"
    message = "The case changed after the AI asked for this. Read the case, then decide again."


class RunEndedError(ConflictError):
    """The run that wanted to ask for an approval was ended, or has asked already."""

    code = "run_ended"
    message = "This run cannot ask for an approval any more."


class RunFinishedError(ConflictError):
    code = "run_finished"
    message = "This run has already ended. There is nothing left to stop."


class RefundApprovedError(ConflictError):
    """Stopping came too late (Phase 6 design, section 7)."""

    code = "refund_already_approved"
    message = "Too late to stop: a manager approved the refund. It is being made, or was made."


class DraftsOffError(ConflictError):
    code = "drafts_off"
    message = "AI drafts are switched off."


class AgentActionsOffError(ConflictError):
    code = "agent_actions_off"
    message = "The AI may not ask for refunds: this is switched off."


class RunUnfinishedError(ConflictError):
    """The case has a run of the other kind that is not finished."""

    code = "run_unfinished"
    message = "The AI still works on this case, or waits for the decision of a manager."


class NothingToDecideError(ConflictError):
    code = "nothing_to_decide"
    message = "This part of the draft is not finished, or there is none."


class DraftDecidedError(ConflictError):
    code = "draft_already_decided"
    message = "This part of the draft was already decided."


class DraftExpiredError(ConflictError):
    code = "draft_expired"
    message = "The draft is too old. Request a new one."


class DraftOutdatedError(ConflictError):
    code = "draft_outdated"
    message = "The case or a source changed after the draft was made. Request a new draft."


class TooManyDocumentsError(ConflictError):
    """D54: never a search over a part of them."""

    code = "too_many_documents"
    message = "You can read more documents than one search can cover. Contact an administrator."


# --- 413 and 415: an uploaded file that is refused at once -----------------------


class FileTooLargeError(DomainError):
    status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    code = "file_too_large"
    message = "The file is too large."


class UnsupportedFileError(DomainError):
    status = HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    code = "unsupported_file"
    message = "The file must be a PDF, or text or Markdown in UTF-8, and match its declared type."


# --- 503: temporary, and not the fault of the request ----------------------------


class ServiceBusyError(DomainError):
    """No database connection became free in time (D39).

    It never says that nothing was saved: approving a refund has several steps.
    """

    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "unavailable"
    message = "The service is busy. Try again shortly."


class SearchUnavailableError(DomainError):
    """The embeddings or Qdrant did not answer. Never an empty result instead."""

    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "unavailable"
    message = "The knowledge search is not available. Try again shortly."


class SearchNeedsAttentionError(DomainError):
    """For example an invalid key or no credit. Trying again does not help."""

    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "search_needs_attention"
    message = "The knowledge search does not work at the moment. Contact an administrator."


# --- 429: too many requests -----------------------------------------------------


class LimitReachedError(DomainError):
    """Later it works again, and the answer says when."""

    status = HTTPStatus.TOO_MANY_REQUESTS

    def __init__(self, *, retry_after_seconds: int = 60) -> None:
        super().__init__()
        self.retry_after_seconds = retry_after_seconds


class SearchLimitError(LimitReachedError):
    code = "search_limit_reached"
    message = "You have reached the limit for searches. Try again later."


class SignInLimitError(LimitReachedError):
    """The same for every email, whether it has an account or not."""

    code = "sign_in_limit_reached"
    message = "Too many failed sign-ins. Try again later."


class DraftLimitError(LimitReachedError):
    """One person's number of drafts, or what they may cost."""

    code = "draft_limit_reached"
    message = "You have reached the limit for AI drafts. Please answer the case yourself."


class DraftBudgetError(LimitReachedError):
    """What the drafts of everyone together may cost in a day."""

    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "draft_budget_reached"
    message = "AI drafts are used up for today. Please answer the case yourself."


# --- 422: a business rule about the request's values ----------------------------


class RuleViolationError(DomainError):
    status = HTTPStatus.UNPROCESSABLE_ENTITY
    code = "rule_violation"
    message = "The request breaks a business rule."


class AssigneeNotEligibleError(RuleViolationError):
    code = "assignee_not_eligible"
    message = "The user must be an active support agent in the case's team."


class InactiveTeamError(RuleViolationError):
    code = "inactive_team"
    message = "The support team is inactive."


class MissingContentError(RuleViolationError):
    code = "missing_content"
    message = "A reason or resolution summary is required."


class InvalidContentError(RuleViolationError):
    code = "invalid_content"
    message = "The reason or resolution summary is too long or contains invalid characters."


class UnexpectedContentError(RuleViolationError):
    code = "unexpected_content"
    message = "This status change does not take a resolution summary."


class InvalidCaseTextError(RuleViolationError):
    code = "invalid_case_text"
    message = "The subject or description is blank, too long or contains invalid characters."


class InvalidNoteTextError(RuleViolationError):
    code = "invalid_note_text"
    message = "The text is blank, too long or contains invalid characters."


class EmptyFileError(RuleViolationError):
    code = "file_empty"
    message = "The file is empty."


class InvalidTitleError(RuleViolationError):
    code = "invalid_title"
    message = "The title is blank, too long or contains invalid characters."


class InvalidQuestionError(RuleViolationError):
    code = "invalid_question"
    message = "The question is blank or too long."


class SampleDataOnlyError(RuleViolationError):
    """D55"""

    code = "sample_data_only"
    message = "Only sample documents are accepted until documents can be deleted permanently."


class SampleCaseOnlyError(RuleViolationError):
    """D62"""

    code = "sample_data_only"
    message = "AI drafts are only available for cases of synthetic customers."


class SourceLossNotConfirmedError(RuleViolationError):
    """D74, D76"""

    code = "source_loss_not_confirmed"
    message = (
        "Some sentences have no source, or the text changed after the preview. Preview this "
        "text, and confirm the sentences it lists."
    )


class SourcesNotEditableError(RuleViolationError):
    """D75"""

    code = "sources_not_editable"
    message = "The line with the sources is added by the app. Remove it from the text."


class InvalidReadersError(RuleViolationError):
    code = "invalid_readers"
    message = "Name at least one role when the readers are chosen roles, and none otherwise."


class OrderNotAvailableError(RuleViolationError):
    """The order does not exist, or belongs to another customer; never says which."""

    code = "order_not_available"
    message = "The order was not found."


class CaseWithoutOrderError(RuleViolationError):
    code = "case_without_order"
    message = "The case has no order to refund."


class UnsupportedCurrencyError(RuleViolationError):
    code = "unsupported_currency"
    message = "Only orders in INR can be refunded."


class NotRefundableError(RuleViolationError):
    code = "not_refundable"
    message = "The order cannot be refunded for this reason."


class AmountOverLimitError(RuleViolationError):
    code = "amount_over_limit"
    message = "The refund amount is above the limit for your role."
