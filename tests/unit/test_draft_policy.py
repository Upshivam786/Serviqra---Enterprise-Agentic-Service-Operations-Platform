"""Who may have a draft made, and who may read one."""

from uuid import uuid4

import pytest

from app.models import CaseStatus, RoleName
from app.services.case_policy import CallerContext, CaseFacts
from app.services.draft_policy import deny_draft, deny_read

TEAM, AGENT, CUSTOMER = uuid4(), uuid4(), uuid4()


def caller(*roles, user_id=None, customer_id=None, teams=()):
    return CallerContext(
        user_id=user_id or uuid4(),
        is_customer=RoleName.CUSTOMER in roles,
        customer_id=customer_id,
        staff_roles=frozenset(roles) - {RoleName.CUSTOMER},
        team_ids=frozenset(teams),
        active_team_ids=frozenset(teams),
    )


def case(status=CaseStatus.IN_PROGRESS, assignee=AGENT):
    return CaseFacts(
        customer_id=CUSTOMER, team_id=TEAM, assigned_to_user_id=assignee, status=status
    )


R = RoleName
CALLERS = {
    "assignee": caller(R.SUPPORT_AGENT, user_id=AGENT, teams=[TEAM]),
    "assignee who is also a manager": caller(R.SUPPORT_AGENT, R.MANAGER, user_id=AGENT),
    # Still assigned, but the role was taken away.
    "former agent": caller(user_id=AGENT, teams=[TEAM]),
    "former agent, now an auditor": caller(R.AUDITOR, user_id=AGENT),
    "teammate": caller(R.SUPPORT_AGENT, teams=[TEAM]),
    "other agent": caller(R.SUPPORT_AGENT),
    "manager": caller(R.MANAGER),
    "administrator": caller(R.ADMINISTRATOR),
    "auditor": caller(R.AUDITOR),
    "owner": caller(R.CUSTOMER, customer_id=CUSTOMER),
    "other customer": caller(R.CUSTOMER, customer_id=uuid4()),
    "unlinked customer": caller(R.CUSTOMER),
    "nobody": caller(),
}
HIDDEN, FORBIDDEN = "case_not_found", "forbidden"
MAY_READ = {
    "assignee",
    "assignee who is also a manager",
    "former agent, now an auditor",
    "manager",
    "administrator",
    "auditor",
}
MAY_ASK = {"assignee", "assignee who is also a manager"}


def code(denial):
    return denial and denial.code


@pytest.mark.parametrize("name", CALLERS)
def test_who_may_ask_and_who_may_read(name):
    ask, read = deny_draft(CALLERS[name], case(), is_sample=True), deny_read(CALLERS[name], case())
    assert code(read) == (None if name in MAY_READ else HIDDEN)
    assert code(ask) == (None if name in MAY_ASK else FORBIDDEN if name in MAY_READ else HIDDEN)


def test_an_agent_of_the_queue_first_claims_the_case():
    waiting = case(assignee=None)
    assert deny_read(CALLERS["teammate"], waiting) is None
    assert code(deny_draft(CALLERS["teammate"], waiting, is_sample=True)) == FORBIDDEN
    assert code(deny_draft(CALLERS["other agent"], waiting, is_sample=True)) == HIDDEN


@pytest.mark.parametrize("status", CaseStatus)
def test_every_status_but_closed(status):
    denial = deny_draft(CALLERS["assignee"], case(status), is_sample=True)
    assert code(denial) == ("case_closed" if status is CaseStatus.CLOSED else None)


@pytest.mark.parametrize("name", CALLERS)
def test_real_customers_are_refused_last(name):  # D62
    """So nobody learns from the answer that a hidden case exists."""
    real = code(deny_draft(CALLERS[name], case(), is_sample=False))
    sample = code(deny_draft(CALLERS[name], case(), is_sample=True))
    assert real == (sample or "sample_data_only")
