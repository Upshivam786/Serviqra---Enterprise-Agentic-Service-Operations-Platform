"""What staff read about a draft that ended without a reply."""

import pytest

from app.models import HandoverReason
from app.services import draft_messages as messages
from app.services.refund_runs import AfterStop


@pytest.mark.parametrize("reason", HandoverReason)
def test_every_reason_has_words(reason):
    code = messages.handover_code(reason, [1, 2])
    assert code == reason.value and messages.handover_message(code)


def test_too_many_questions_are_told_apart():
    code = messages.handover_code(HandoverReason.NO_ANSWER, [1, 2, 3])
    assert code == "too_many_questions"
    assert "more than two policy questions" in messages.handover_message(code)
    assert messages.handover_code(HandoverReason.NOT_ANSWERED, [1, 2, 3]) == "not_answered"
    assert messages.handover_code(None, [1, 2, 3]) is None


def test_a_changed_secret_asks_for_a_new_request():  # D69
    assert "request the draft again" in messages.failure_message("checkpoint_unreadable")
    assert messages.failure_message("anything new")  # never without words


@pytest.mark.parametrize("request_", AfterStop)
def test_stopping_says_what_became_of_the_request(request_):
    assert messages.stopped_message(request_).startswith("This run was stopped. ")
