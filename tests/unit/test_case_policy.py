"""The case policy, checked against the approved rules written out independently here."""

import ast
import itertools
from pathlib import Path
from uuid import uuid4

import pytest

from app.models import CaseContentKind, CaseStatus, CaseVisibility, RoleName
from app.services import case_policy as policy
from app.services.case_policy import (
    Actor,
    CallerContext,
    CaseFacts,
    EligibilityFacts,
    Operation,
)
from app.services.errors import (
    AlreadyAssignedError,
    ApprovalOpenError,
    AssigneeNotEligibleError,
    AssigneeRequiredError,
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    InactiveTeamError,
    InvalidTransitionError,
    MissingContentError,
    NotClaimableError,
)

S = CaseStatus
OP = Operation
CHANGE, ESCALATE, CONFIRM, REOPEN, SYSTEM = (
    OP.CHANGE_STATUS,
    OP.ESCALATE,
    OP.CONFIRM_CLOSURE,
    OP.REOPEN,
    OP.SYSTEM,
)

# The approved lifecycle, typed out from the decision record (not imported).
# (from, to, operation) -> who may do it.
APPROVED = {
    (S.OPEN, S.IN_PROGRESS, CHANGE): {"assignee", "manager"},
    (S.OPEN, S.ESCALATED, ESCALATE): {"assignee", "manager"},
    (S.IN_PROGRESS, S.WAITING_FOR_APPROVAL, SYSTEM): {"system"},
    (S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER, CHANGE): {"assignee", "manager"},
    (S.IN_PROGRESS, S.ESCALATED, ESCALATE): {"assignee", "manager"},
    (S.IN_PROGRESS, S.RESOLVED, CHANGE): {"assignee", "manager"},
    (S.WAITING_FOR_APPROVAL, S.IN_PROGRESS, SYSTEM): {"system"},
    (S.WAITING_FOR_APPROVAL, S.ESCALATED, ESCALATE): {"assignee", "manager"},
    (S.WAITING_FOR_CUSTOMER, S.IN_PROGRESS, CHANGE): {"assignee", "manager"},
    (S.WAITING_FOR_CUSTOMER, S.IN_PROGRESS, SYSTEM): {"system"},
    (S.WAITING_FOR_CUSTOMER, S.ESCALATED, ESCALATE): {"assignee", "manager"},
    (S.WAITING_FOR_CUSTOMER, S.RESOLVED, CHANGE): {"assignee", "manager"},
    (S.ESCALATED, S.IN_PROGRESS, CHANGE): {"manager"},
    (S.ESCALATED, S.WAITING_FOR_APPROVAL, SYSTEM): {"system"},
    (S.ESCALATED, S.RESOLVED, CHANGE): {"manager"},
    (S.RESOLVED, S.CLOSED, CONFIRM): {"owner"},
    (S.RESOLVED, S.CLOSED, CHANGE): {"manager"},
    (S.RESOLVED, S.IN_PROGRESS, CHANGE): {"assignee", "manager"},
    (S.CLOSED, S.IN_PROGRESS, REOPEN): {"manager", "administrator"},
}
APPROVED_PAIRS = {(f, t) for f, t, _ in APPROVED}
USER_OPERATIONS = [CHANGE, ESCALATE, CONFIRM, REOPEN]
CALLERS = ["owner", "assignee", "queue_agent", "manager", "administrator", "auditor"]

CUSTOMER_ID, OTHER_CUSTOMER, TEAM, OTHER_TEAM = uuid4(), uuid4(), uuid4(), uuid4()
SOMEONE_ELSE = uuid4()


def context(*staff, customer_id=None, is_customer=False, teams=(), active=None, user_id=None):
    teams = frozenset(teams)
    return CallerContext(
        user_id=user_id or uuid4(),
        is_customer=is_customer,
        customer_id=customer_id,
        staff_roles=frozenset(staff),
        team_ids=teams,
        active_team_ids=teams if active is None else frozenset(active),
    )


def customer(customer_id=CUSTOMER_ID):
    return context(is_customer=True, customer_id=customer_id)


def facts(status=S.IN_PROGRESS, *, assignee=SOMEONE_ELSE, team=TEAM, customer_id=CUSTOMER_ID):
    return CaseFacts(
        customer_id=customer_id, team_id=team, assigned_to_user_id=assignee, status=status
    )


def caller_and_case(kind, status):
    """A caller holding exactly one relation to a case in the given status."""
    if kind == "owner":
        return customer(), facts(status)
    if kind == "assignee":
        agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM])
        return agent, facts(status, assignee=agent.user_id)
    if kind == "queue_agent":
        return context(RoleName.SUPPORT_AGENT, teams=[TEAM]), facts(status, assignee=None)
    role = {
        "manager": RoleName.MANAGER,
        "administrator": RoleName.ADMINISTRATOR,
        "auditor": RoleName.AUDITOR,
    }[kind]
    return context(role), facts(status)


def expected_transition(kind, from_status, to_status, operation, assigned):
    """The rules in order, written independently of the policy module."""
    may_use = {who for (_, _, op), people in APPROVED.items() if op is operation for who in people}
    if kind not in may_use:
        return CasePermissionError
    if from_status is S.CLOSED and operation is not REOPEN:
        return CaseClosedError
    allowed = APPROVED.get((from_status, to_status, operation))
    if allowed is None:
        return InvalidTransitionError
    if kind not in allowed:
        return CasePermissionError
    if (from_status, to_status) == (S.OPEN, S.IN_PROGRESS) and not assigned:
        return AssigneeRequiredError
    return None


def deny_transition(*args, has_open_approval=False, **kwargs):
    return policy.deny_transition(*args, has_open_approval=has_open_approval, **kwargs)


def kind_of(denial):
    return None if denial is None else type(denial)


# --- The lifecycle --------------------------------------------------------------


def test_the_table_holds_exactly_the_17_approved_pairs():
    assert len(APPROVED_PAIRS) == 17
    assert set(policy.TRANSITIONS) == APPROVED_PAIRS
    encoded = {
        (f, t, op): {actor.value for actor in actors}
        for (f, t), by_op in policy.TRANSITIONS.items()
        for op, actors in by_op.items()
    }
    assert encoded == APPROVED


@pytest.mark.parametrize(
    "pair",
    [(S.OPEN, S.CLOSED), (S.ESCALATED, S.WAITING_FOR_CUSTOMER)],
)
def test_pairs_excluded_by_d14_are_absent(pair):
    assert pair not in policy.TRANSITIONS


@pytest.mark.parametrize(
    ("kind", "from_status", "to_status", "operation"),
    list(itertools.product(CALLERS, S, S, USER_OPERATIONS)),
)
def test_every_pair_for_every_caller_and_operation(kind, from_status, to_status, operation):
    caller, case = caller_and_case(kind, from_status)
    denial = deny_transition(caller, case, to_status, operation, has_content=True)
    expected = expected_transition(
        kind, from_status, to_status, operation, case.assigned_to_user_id is not None
    )
    assert kind_of(denial) is expected


@pytest.mark.parametrize(("from_status", "to_status"), list(itertools.product(S, S)))
def test_system_transitions(from_status, to_status):
    denial = policy.deny_system_transition(facts(from_status), to_status)
    expected = None if (from_status, to_status, SYSTEM) in APPROVED else InvalidTransitionError
    assert kind_of(denial) is expected


@pytest.mark.parametrize("operation", [*USER_OPERATIONS, SYSTEM])
def test_no_user_reaches_a_system_only_change(operation):
    for kind, from_status in itertools.product(CALLERS, S):
        caller, case = caller_and_case(kind, from_status)
        denial = deny_transition(caller, case, S.WAITING_FOR_APPROVAL, operation, has_content=True)
        assert denial is not None


def test_only_managers_move_an_escalated_case_on():  # D6
    agent, agents_case = caller_and_case("assignee", S.ESCALATED)
    manager, managers_case = caller_and_case("manager", S.ESCALATED)
    for target in (S.IN_PROGRESS, S.RESOLVED):
        denial = deny_transition(agent, agents_case, target, CHANGE, has_content=True)
        assert isinstance(denial, CasePermissionError)
        denial = deny_transition(manager, managers_case, target, CHANGE, has_content=True)
        assert denial is None


def test_open_to_in_progress_needs_an_assignee():  # Q3
    manager = context(RoleName.MANAGER)
    denial = deny_transition(manager, facts(S.OPEN, assignee=None), S.IN_PROGRESS, CHANGE)
    assert isinstance(denial, AssigneeRequiredError)
    assert deny_transition(manager, facts(S.OPEN), S.IN_PROGRESS, CHANGE) is None


@pytest.mark.parametrize(
    ("from_status", "to_status", "operation", "kind"),
    [
        (S.IN_PROGRESS, S.ESCALATED, ESCALATE, CaseContentKind.ESCALATION_REASON),
        (S.CLOSED, S.IN_PROGRESS, REOPEN, CaseContentKind.REOPEN_REASON),
        (S.IN_PROGRESS, S.RESOLVED, CHANGE, CaseContentKind.RESOLUTION_SUMMARY),
    ],
)
def test_reasons_and_summaries_are_required(from_status, to_status, operation, kind):
    assert policy.required_content(from_status, to_status, operation) is kind
    manager = context(RoleName.MANAGER)
    denial = deny_transition(manager, facts(from_status), to_status, operation)
    assert isinstance(denial, MissingContentError)
    assert policy.required_content(S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER, CHANGE) is None


def test_closure_confirmation_and_manager_closure_are_separate():  # D8
    owner, case = caller_and_case("owner", S.RESOLVED)
    assert deny_transition(owner, case, S.CLOSED, CONFIRM) is None
    assert isinstance(deny_transition(owner, case, S.CLOSED, CHANGE), CasePermissionError)

    manager, case = caller_and_case("manager", S.RESOLVED)
    assert deny_transition(manager, case, S.CLOSED, CHANGE) is None
    assert isinstance(deny_transition(manager, case, S.CLOSED, CONFIRM), CasePermissionError)
    for kind in ("assignee", "administrator", "auditor", "queue_agent"):
        caller, case = caller_and_case(kind, S.RESOLVED)
        for operation in (CHANGE, CONFIRM):
            denial = deny_transition(caller, case, S.CLOSED, operation)
            assert isinstance(denial, CasePermissionError)


def test_reopening_is_privileged_and_only_from_closed():
    assert policy.is_privileged(REOPEN)
    assert not any(policy.is_privileged(op) for op in OP if op is not REOPEN)
    admin = context(RoleName.ADMINISTRATOR)
    denial = deny_transition(admin, facts(S.RESOLVED), S.IN_PROGRESS, REOPEN)
    assert isinstance(denial, InvalidTransitionError)


# --- Callers and visibility -----------------------------------------------------


@pytest.mark.parametrize("staff", sorted(policy.STAFF_ROLES))
def test_customer_plus_any_staff_role_is_a_conflict(staff):  # R3
    assert policy.has_role_conflict({RoleName.CUSTOMER, staff})
    assert not policy.has_role_conflict({staff})
    assert not policy.has_role_conflict({RoleName.CUSTOMER})
    with pytest.raises(ValueError, match="R3"):
        context(staff, is_customer=True)


def test_staff_roles_combine():
    caller = context(RoleName.MANAGER, RoleName.AUDITOR)
    assert not policy.has_role_conflict(caller.staff_roles)
    assert {Actor.MANAGER, Actor.AUDITOR} <= policy.actors_for(caller, facts())
    assert policy.read_requires_audit(caller)


def test_context_invariants():
    with pytest.raises(ValueError, match="customer record"):
        context(RoleName.MANAGER, customer_id=uuid4())
    with pytest.raises(ValueError, match="subset"):
        context(RoleName.SUPPORT_AGENT, teams=[TEAM], active=[OTHER_TEAM])
    with pytest.raises(ValueError, match="staff roles"):
        context(RoleName.CUSTOMER)


def test_customers_see_only_their_own_cases_and_customer_history():
    assert policy.can_view(customer(), facts())
    assert not policy.can_view(customer(OTHER_CUSTOMER), facts())
    assert policy.visible_visibilities(customer(), facts()) == {CaseVisibility.CUSTOMER}
    assert policy.visible_visibilities(customer(OTHER_CUSTOMER), facts()) == frozenset()


def test_a_customer_without_a_customer_record_sees_nothing_and_cannot_create():  # Q7
    caller = context(is_customer=True, customer_id=None)
    assert not policy.can_view(caller, facts())
    assert isinstance(policy.deny_view(caller, facts()), CaseNotFoundError)
    assert isinstance(policy.deny_create(caller), CasePermissionError)
    assert policy.deny_create(customer()) is None
    for staff in policy.STAFF_ROLES:
        assert isinstance(policy.deny_create(context(staff)), CasePermissionError)


def test_agents_see_their_cases_and_their_teams_unassigned_cases():  # D3
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM])
    assert policy.can_view(agent, facts(assignee=agent.user_id))
    assert policy.can_view(agent, facts(assignee=None))
    assert not policy.can_view(agent, facts(assignee=SOMEONE_ELSE))  # a teammate's case
    assert not policy.can_view(agent, facts(assignee=None, team=OTHER_TEAM))
    assert not policy.can_view(agent, facts(assignee=None, team=None))  # triage (D2)
    assert policy.visible_visibilities(agent, facts(assignee=None)) == set(CaseVisibility)


def test_an_inactive_teams_queue_is_visible_but_not_claimable():  # Q1
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM], active=[])
    case = facts(S.OPEN, assignee=None)
    assert policy.can_view(agent, case)
    assert isinstance(policy.deny_claim(agent, case), InactiveTeamError)


def test_managers_administrators_and_auditors_see_every_case():
    for role in (RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR):
        assert policy.can_view(context(role), facts(team=None, assignee=None))


def test_list_scope_per_caller():
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM, OTHER_TEAM], active=[TEAM])
    assert policy.case_scope(agent) == policy.CaseScope(
        assignee_id=agent.user_id, queue_team_ids=frozenset({TEAM, OTHER_TEAM})
    )
    assert policy.case_scope(customer()) == policy.CaseScope(customer_id=CUSTOMER_ID)
    # Neither a customer without a record nor a user without roles is given anything.
    assert policy.case_scope(context(is_customer=True)) == policy.CaseScope()
    assert policy.case_scope(context()) == policy.CaseScope()
    for role in (RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR):
        assert policy.case_scope(context(role)).every_case
        assert policy.case_scope(context(role, RoleName.SUPPORT_AGENT)).every_case


def test_only_staff_see_internal_fields():  # D5
    assert not policy.sees_internal_fields(customer())
    assert not policy.sees_internal_fields(context())
    for role in policy.STAFF_ROLES:
        assert policy.sees_internal_fields(context(role))


def test_reads_are_audited_for_administrators_and_auditors_only():  # D10
    assert policy.read_requires_audit(context(RoleName.ADMINISTRATOR))
    assert policy.read_requires_audit(context(RoleName.AUDITOR))
    assert not policy.read_requires_audit(context(RoleName.MANAGER))
    assert not policy.read_requires_audit(context(RoleName.SUPPORT_AGENT))
    assert not policy.read_requires_audit(customer())


def test_order_access_through_an_assigned_case_that_is_not_closed():  # D11
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM])
    for status in S:
        case = facts(status, assignee=agent.user_id)
        assert policy.grants_order_access(agent, case) is (status is not S.CLOSED)
    assert not policy.grants_order_access(agent, facts(assignee=None))
    assert not policy.grants_order_access(context(RoleName.MANAGER), facts())


# --- Edits, assignment and claims -----------------------------------------------


@pytest.mark.parametrize("status", list(S))
def test_field_edits(status):  # Q2
    for kind in CALLERS:
        caller, case = caller_and_case(kind, status)
        denial = policy.deny_edit_fields(caller, case)
        if kind not in ("assignee", "manager"):
            assert isinstance(denial, CasePermissionError)
        elif status is S.CLOSED:
            assert isinstance(denial, CaseClosedError)
        else:
            assert denial is None


@pytest.mark.parametrize("status", list(S))
def test_team_and_assignee_changes_are_for_managers(status):  # decisions 3, Q2
    for kind in CALLERS:
        caller, case = caller_and_case(kind, status)
        denial = policy.deny_assignment(caller, case)
        if kind != "manager":
            assert isinstance(denial, CasePermissionError)
        elif status is S.CLOSED:
            assert isinstance(denial, CaseClosedError)
        else:
            assert denial is None


def test_nothing_reveals_a_case_the_caller_cannot_see():
    stranger = customer(OTHER_CUSTOMER)
    case = facts(S.CLOSED)
    for denial in (
        policy.deny_edit_fields(stranger, case),
        policy.deny_assignment(stranger, case),
        policy.deny_claim(stranger, case),
        policy.deny_add_note(stranger, case, CaseVisibility.CUSTOMER),
        deny_transition(stranger, facts(S.RESOLVED), S.CLOSED, CONFIRM),
    ):
        assert isinstance(denial, CaseNotFoundError)


ELIGIBLE = EligibilityFacts(
    team_active=True, is_member=True, user_active=True, is_support_agent=True
)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, None),
        ({"team_active": False}, InactiveTeamError),
        ({"is_member": False}, AssigneeNotEligibleError),
        ({"user_active": False}, AssigneeNotEligibleError),
        ({"is_support_agent": False}, AssigneeNotEligibleError),
    ],
)
def test_eligibility(change, expected):
    facts_ = EligibilityFacts(**(ELIGIBLE.__dict__ | change))
    assert kind_of(policy.deny_eligibility(facts_)) is expected


def test_only_active_teams_take_cases():
    assert policy.deny_team(True) is None
    assert kind_of(policy.deny_team(False)) is InactiveTeamError


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (S.OPEN, None),
        (S.IN_PROGRESS, None),
        (S.WAITING_FOR_CUSTOMER, None),
        (S.WAITING_FOR_APPROVAL, NotClaimableError),
        (S.ESCALATED, NotClaimableError),
        (S.RESOLVED, NotClaimableError),
        (S.CLOSED, CaseClosedError),
    ],
)
def test_claimable_statuses(status, expected):  # R4
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM])
    case = facts(status, assignee=None)
    assert kind_of(policy.deny_claim(agent, case, ELIGIBLE)) is expected


def test_claim_rules():  # R4
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM])
    mine = facts(S.OPEN, assignee=agent.user_id)
    assert isinstance(policy.deny_claim(agent, mine), AlreadyAssignedError)
    assert isinstance(policy.deny_claim(agent, facts(S.OPEN)), CaseNotFoundError)
    assert isinstance(
        policy.deny_claim(context(RoleName.MANAGER), facts(S.OPEN, assignee=None)),
        CasePermissionError,
    )
    lost_membership = EligibilityFacts(**(ELIGIBLE.__dict__ | {"is_member": False}))
    denial = policy.deny_claim(agent, facts(S.OPEN, assignee=None), lost_membership)
    assert isinstance(denial, AssigneeNotEligibleError)


# --- Notes ----------------------------------------------------------------------


@pytest.mark.parametrize("status", list(S))
@pytest.mark.parametrize("visibility", list(CaseVisibility))
def test_note_authors(status, visibility):  # C3
    for kind in CALLERS:
        caller, case = caller_and_case(kind, status)
        denial = policy.deny_add_note(caller, case, visibility)
        if kind in ("queue_agent", "administrator", "auditor"):
            assert isinstance(denial, CasePermissionError)
        elif kind == "owner" and visibility is CaseVisibility.INTERNAL:
            assert isinstance(denial, CasePermissionError)
        elif status is S.CLOSED:
            assert isinstance(denial, CaseClosedError)
        else:
            assert denial is None


def test_a_customer_reply_moves_only_a_case_waiting_for_the_customer():  # D4
    for status in S:
        owner, case = caller_and_case("owner", status)
        assert policy.reply_moves_case(owner, case) is (status is S.WAITING_FOR_CUSTOMER)
    manager, case = caller_and_case("manager", S.WAITING_FOR_CUSTOMER)
    assert not policy.reply_moves_case(manager, case)


@pytest.mark.parametrize(
    ("kind", "from_status", "to_status", "operation"),
    list(itertools.product(CALLERS, S, S, USER_OPERATIONS)),
)
def test_an_open_approval_only_holds_escalated_cases(kind, from_status, to_status, operation):
    """D23: every other answer stays exactly as it is without an open request."""
    caller, case = caller_and_case(kind, from_status)
    args = (caller, case, to_status, operation)
    without = deny_transition(*args, has_content=True)
    held = deny_transition(*args, has_content=True, has_open_approval=True)
    if without is None and from_status is S.ESCALATED:
        assert kind_of(held) is ApprovalOpenError
    else:
        assert kind_of(held) is kind_of(without)


# --- Purity ---------------------------------------------------------------------


def test_policy_module_is_pure():
    source = Path(policy.__file__).read_text()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    allowed = {
        "collections.abc",
        "dataclasses",
        "enum",
        "typing",
        "uuid",
        "app.models",
        "app.services.errors",
    }
    assert imported <= allowed, imported - allowed


def test_errors_module_is_pure():
    source = Path(policy.__file__).with_name("errors.py").read_text()
    modules = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in getattr(node, "names", [])
    }
    assert modules <= {"http", "typing"}


def test_only_the_caller_factory_builds_a_caller_context():
    app_dir = Path(policy.__file__).parents[1]
    builders = sorted(
        str(path.relative_to(app_dir))
        for path in app_dir.rglob("*.py")
        if "CallerContext(" in path.read_text()
    )
    assert builders == ["services/caller.py"]


def test_services_that_use_caller_context_never_take_a_user():
    services_dir = Path(policy.__file__).parent
    for path in services_dir.glob("*.py"):
        tree = ast.parse(path.read_text())
        if "CallerContext" not in path.read_text() or path.name == "caller.py":
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                annotations = [
                    ast.unparse(arg.annotation) for arg in node.args.args if arg.annotation
                ]
                assert "User" not in annotations, f"{path.name}:{node.name} takes a User"


# --- Orders and the team directory ----------------------------------------------


@pytest.mark.parametrize("status", list(S))
def test_who_may_read_a_customers_profile(status):  # D37
    """An agent reads the profile exactly when they read the order; see also test_tools."""
    agent, manager = context(RoleName.SUPPORT_AGENT, teams=[TEAM]), context(RoleName.MANAGER)
    assigned = facts(status, assignee=agent.user_id)
    denial = policy.deny_customer_profile(agent, assigned)
    assert (denial is None) is policy.grants_order_access(agent, assigned)
    queued = facts(status, assignee=None)
    assert policy.deny_customer_profile(agent, queued) is not None
    for reader in (manager, context(RoleName.ADMINISTRATOR), context(RoleName.AUDITOR)):
        assert policy.deny_customer_profile(reader, assigned) is None
    assert kind_of(policy.deny_customer_profile(customer(OTHER_CUSTOMER), assigned)) is (
        CaseNotFoundError
    )


def test_order_scope_per_caller():
    owner, agent = customer(), context(RoleName.SUPPORT_AGENT, teams=[TEAM])
    assert policy.order_scope(owner) == policy.OrderScope(customer_id=CUSTOMER_ID)
    assert policy.order_scope(agent) == policy.OrderScope(assignee_id=agent.user_id)
    for role in (RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR):
        everything = policy.OrderScope(every_order=True)
        assert policy.order_scope(context(role)) == everything
        assert policy.order_scope(context(role, RoleName.SUPPORT_AGENT)) == everything
    assert policy.order_scope(context()) == policy.OrderScope()
    assert policy.order_scope(customer(None)) == policy.OrderScope()


def test_which_order_reads_are_audited():  # C2, D10, D11
    for roles, audited in (
        ((RoleName.SUPPORT_AGENT,), True),
        ((RoleName.ADMINISTRATOR,), True),
        ((RoleName.AUDITOR, RoleName.MANAGER), True),
        ((RoleName.MANAGER,), False),
        ((RoleName.MANAGER, RoleName.SUPPORT_AGENT), False),  # reads as a manager
    ):
        assert policy.order_read_requires_audit(context(*roles)) is audited, roles
    assert not policy.order_read_requires_audit(customer())


def test_who_may_look_up_teams():
    assert isinstance(policy.deny_team_directory(customer()), CasePermissionError)
    assert isinstance(policy.deny_team_directory(context()), CasePermissionError)
    other = uuid4()
    agent = context(RoleName.SUPPORT_AGENT, teams=[TEAM, other], active=[TEAM])
    assert policy.deny_team_directory(agent) is None
    assert policy.directory_team_ids(agent) == {TEAM}
    for role in policy.READ_ALL_ROLES:
        assert policy.deny_team_directory(context(role)) is None
        assert policy.directory_team_ids(context(role)) is None
