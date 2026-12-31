"""Why a draft ended as it did, in words for staff. Customers never get these."""

from collections.abc import Sized

from app.models import HandoverReason

MAX_QUESTIONS = 2
TOO_MANY_QUESTIONS = "too_many_questions"
NEW_SENTENCE = "new, no source"
CHANGED_SENTENCE = "changed, lost its source"

_HANDOVER = {
    HandoverReason.NO_POLICY_QUESTION.value: "The customer asks nothing about company policies.",
    HandoverReason.NOT_ANSWERED.value: "The company documents do not answer this.",
    HandoverReason.NOT_SUPPORTED.value: "The drafted reply did not pass the checks.",
    HandoverReason.NO_ANSWER.value: "The AI did not answer.",
    HandoverReason.NO_REFUND_WANTED.value: "The customer does not clearly ask for a refund.",
    HandoverReason.OTHER_ORDER.value: "The customer names another order than the case.",
    HandoverReason.REFUND_NOT_ALLOWED.value: "The company documents do not allow this refund.",
    HandoverReason.CASE_CHANGED.value: "The case changed before a manager could be asked.",
    HandoverReason.CASE_WITHOUT_ORDER.value: "The case has no order to refund.",
    HandoverReason.ALREADY_REFUNDED.value: "The order was already refunded.",
    HandoverReason.UNSUPPORTED_CURRENCY.value: "Only orders in INR can be refunded.",
    HandoverReason.NOT_REFUNDABLE.value: "The order cannot be refunded for this reason.",
    HandoverReason.AMOUNT_OVER_LIMIT.value: "The amount is above the limit for your role.",
    HandoverReason.APPROVAL_OPEN.value: "A request for a refund is still open.",
    HandoverReason.APPROVAL_EXPIRED.value: "No manager decided in time. Nothing was refunded.",
    HandoverReason.APPROVAL_CANCELLED.value: "The request was withdrawn. Nothing was refunded.",
    HandoverReason.REFUND_FAILED.value: "The refund failed. Nothing was refunded.",
    TOO_MANY_QUESTIONS: "The case has more than two policy questions.",
}
_FAILURE = {
    "checkpoint_unreadable": (
        "A security setting changed while this draft was made. Please request the draft again."
    ),
    "draft_too_slow": "This took too long. You can request the draft again.",
    "access_lost": "The person who asked for this draft no longer has access to the case.",
    "case_closed": "The case was closed while the draft was made.",
    "sample_data_only": "AI drafts are only allowed for cases of synthetic customers.",
    "drafts_off": "AI drafts are switched off.",
    "agent_actions_off": "Asking for refunds by the AI is switched off.",
    "model_changed": "The AI model was changed meanwhile. Please request the draft again.",
    "draft_limit_reached": "Your AI drafts are used up for now. Please answer the case yourself.",
    "draft_budget_reached": "AI drafts are used up for today. Please answer the case yourself.",
}
_ASKED = (
    "The AI asked a manager for a refund, but could not draft the result. "
    "The case history shows what was decided. Please answer the customer yourself."
)
STOPPED = "This run was stopped."
_AFTER_STOP = {
    "not_asked": "No manager was asked, and nothing was refunded.",
    "withdrawn": "Its request to a manager was withdrawn. Nothing was refunded.",
    "with_managers": "Its request was not withdrawn. The managers take care of it.",
    "ended": "Its request had ended already, without a refund.",
}
_UNFINISHED = "The AI could not finish this draft. You can request it again."


def handover_code(reason: HandoverReason | None, questions: Sized) -> str | None:
    """The stored reason, or the clearer one that the stored questions show.

    A run ends with more questions than it may ask only if the model insisted on them.
    """
    if reason is HandoverReason.NO_ANSWER and len(questions) > MAX_QUESTIONS:
        return TOO_MANY_QUESTIONS
    return reason and reason.value


def handover_message(code: str) -> str:
    return f"{_HANDOVER[code]} Please answer it yourself."


def failure_message(code: str, *, has_asked: bool = False) -> str:
    """`has_asked`: the AI asked a manager for a refund, whose decision does not depend on it."""
    if has_asked:
        return _ASKED
    return _FAILURE.get(code, _UNFINISHED)


def stopped_message(request: str) -> str:
    """`request` is what became of the request to the manager (`refund_runs.AfterStop`)."""
    return f"{STOPPED} {_AFTER_STOP[request]}"


def no_source_warning(new: int, changed: int) -> str:
    """D74, D76. The sentences themselves are listed next to it."""
    counts = [(new, NEW_SENTENCE), (changed, CHANGED_SENTENCE)]
    named = "; ".join(f"{count} {label}" for count, label in counts if count)
    return (
        f"Sentences to confirm: {named}. No company document proves what you wrote. "
        "Check each one, and confirm before you send the reply."
    )
