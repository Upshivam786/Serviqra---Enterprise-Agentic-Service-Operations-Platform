"""Why a draft ended as it did, in words for staff. Customers never get these."""

from collections.abc import Sequence, Sized

from app.models import HandoverReason

MAX_QUESTIONS = 2
TOO_MANY_QUESTIONS = "too_many_questions"

_HANDOVER = {
    HandoverReason.NO_POLICY_QUESTION.value: "The customer asks nothing about company policies.",
    HandoverReason.NOT_ANSWERED.value: "The company documents do not answer this.",
    HandoverReason.NOT_SUPPORTED.value: "The drafted reply did not pass the checks.",
    HandoverReason.NO_ANSWER.value: "The AI did not answer.",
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
    "model_changed": "The AI model was changed meanwhile. Please request the draft again.",
    "draft_limit_reached": "Your AI drafts are used up for now. Please answer the case yourself.",
    "draft_budget_reached": "AI drafts are used up for today. Please answer the case yourself.",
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


def failure_message(code: str) -> str:
    return _FAILURE.get(code, _UNFINISHED)


def lost_sources_warning(sentences: Sequence[int]) -> str:
    """D74. The sentences themselves are shown next to it."""
    numbers = ", ".join(map(str, sentences))
    which = f"Sentence {numbers} was" if len(sentences) == 1 else f"Sentences {numbers} were"
    return (
        f"{which} changed or removed and lost the source. No company document proves what "
        "you wrote instead. Check it, and confirm before you send the reply."
    )
