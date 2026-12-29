"""Which agent may use which tool, on top of what the person may do (FR-027, D98)."""

import logging
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.models import (
    ApprovalRequest,
    AuditEvent,
    CaseEvent,
    CaseEventType,
    DraftRunStatus,
    RunKind,
)
from app.tools.agents import TOOLS_OF, Agent
from app.tools.registry import REGISTRY, Kind
from app.tools.runner import ToolContext
from tests.integration import test_tools as base
from tests.integration.test_draft_schema import make_run
from tests.integration.test_tools import ALLOWED, arguments_for, counts, name_of, tool_audits

R = DraftRunStatus
case, runner = base.case, base.runner
TOOL = "create_refund_request"
MAY_USE = {
    Agent.INVESTIGATION: {"get_case_details", "get_order_status", "get_customer_profile"},
    Agent.KNOWLEDGE: {"search_company_policy"},
    Agent.ACTION: {TOOL},
}


def test_the_table_is_exactly_the_approved_one():
    assert set(TOOLS_OF) == set(Agent)
    assert {agent: set(tools) for agent, tools in TOOLS_OF.items() if tools} == MAY_USE
    writes = {n for tools in TOOLS_OF.values() for n in tools if REGISTRY[n].kind is Kind.WRITE}
    assert writes == {TOOL}
    with pytest.raises(TypeError):
        TOOLS_OF[Agent.RESPONSE] = frozenset(REGISTRY)


@pytest.fixture
def run(session, world, case):
    run = make_run(session, case, world.users["agent"], R.RUNNING, RunKind.REFUND)
    session.commit()
    return run


@pytest.fixture
def use(runner, world):
    def use(agent, tool, arguments, *, run_id, name="agent", request_id=None):
        context = ToolContext(world.users[name].id, request_id or uuid4(), agent, run_id)
        return runner.call(context, name_of(tool), arguments)

    return use


@pytest.mark.parametrize("agent", Agent)
@pytest.mark.parametrize("tool", [*ALLOWED, "search_company_policy"])
def test_every_agent_with_every_tool(session, case, run, use, caplog, agent, tool):
    before = counts(session)
    is_search = tool == "search_company_policy"
    arguments = {"question": "How long?"} if is_search else arguments_for(tool, case)
    with caplog.at_level(logging.INFO):
        answer = use(agent, tool, arguments, run_id=run.id)
    if name_of(tool) in MAY_USE.get(agent, set()):
        # Searching is switched off here, which only a permitted call gets to know.
        assert (answer.error and answer.error.code) == (
            "knowledge_search_off" if is_search else None
        )
    else:
        assert (answer.error.code, answer.error.retry) == ("tool_not_allowed", "no")
        assert counts(session) == before
    [record] = tool_audits(session)
    assert record.details == {
        "tool": name_of(tool),
        "outcome": answer.error.code if answer.error else "succeeded",
        "agent": agent.value,
        "run_id": str(run.id),
    }
    assert caplog.records[-1].agent == agent.value


@pytest.mark.parametrize("name", base.ROLES)
def test_an_agent_can_do_no_more_than_its_person(session, world, case, run, use, name):
    """Only for whoever started the run, and only with their rights."""
    before = counts(session)
    answer = use(Agent.ACTION, TOOL, arguments_for(TOOL, case), run_id=run.id, name=name)
    if name == "agent":
        assert answer.error is None
        return
    # A manager could ask by themselves, but not in the run of somebody else.
    may_ask = name in ALLOWED[TOOL]
    expected = "run_ended" if may_ask else base.expected_code(TOOL, name)
    assert answer.error.code == expected and counts(session) == before


def test_a_change_needs_a_run(session, case, use):
    before = counts(session)
    answer = use(Agent.ACTION, TOOL, arguments_for(TOOL, case), run_id=None)
    assert answer.error.code == "tool_not_allowed" and counts(session) == before
    answer = use(Agent.ACTION, TOOL, arguments_for(TOOL, case), run_id=uuid4())
    assert answer.error.code == "run_ended" and counts(session) == before


@pytest.mark.parametrize("status", [R.QUEUED, R.FAILED, R.STOPPED, "draft", "other case"])
def test_only_a_refund_run_of_this_case_that_is_being_worked_on(session, world, case, use, status):
    kind = RunKind.DRAFT if status == "draft" else RunKind.REFUND
    of = world.cases["b_agent_in_other_team"] if status == "other case" else case
    state = status if isinstance(status, R) else R.RUNNING
    run = make_run(session, of, world.users["agent"], state, kind)
    session.commit()
    before = counts(session)
    answer = use(Agent.ACTION, TOOL, arguments_for(TOOL, case), run_id=run.id)
    assert answer.error.code == "run_ended" and counts(session) == before


def test_a_run_asks_once(session, case, run, use):
    arguments, request_id = arguments_for(TOOL, case), uuid4()
    first = use(Agent.ACTION, TOOL, arguments, run_id=run.id, request_id=request_id)
    again = use(Agent.ACTION, TOOL, arguments, run_id=run.id, request_id=request_id)
    assert first.error is None and first == again
    session.expire_all()
    assert str(run.approval_request_id) == first.result["approval_id"]
    # Withdrawn by a person, and the same run would like to ask once more.
    session.execute(
        text(
            "UPDATE approval_requests SET status = 'cancelled', finished_at = now(), "
            "cancelled_by_user_id = requested_by_user_id"
        )
    )
    session.execute(text("UPDATE cases SET status = 'in_progress'"))
    session.commit()
    session.refresh(case)
    other = use(Agent.ACTION, TOOL, arguments_for(TOOL, case), run_id=run.id)
    assert other.error.code == "run_ended"
    assert len(session.scalars(select(ApprovalRequest)).all()) == 1


def test_history_audit_and_answers_say_that_the_ai_asked(
    session, world, client, auth, case, run, use
):
    use(Agent.ACTION, TOOL, arguments_for(TOOL, case), run_id=run.id)
    [event] = session.scalars(
        select(CaseEvent).where(CaseEvent.event_type == CaseEventType.APPROVAL_REQUESTED)
    )
    agent = world.users["agent"]
    assert (event.actor_user_id, event.details["run_id"]) == (agent.id, str(run.id))
    [audit] = session.scalars(select(AuditEvent).where(AuditEvent.action == "approval.proposed"))
    assert audit.actor_user_id == agent.id
    assert (audit.details["asked_by"], audit.details["run_id"]) == ("ai", str(run.id))

    manager = auth(world.users["manager"])
    [listed] = client.get("/api/v1/approvals", headers=manager).json()["items"]
    one = client.get(f"/api/v1/approvals/{listed['id']}", headers=manager).json()
    assert one == listed
    assert (one["asked_by_ai"], one["run_id"]) == (True, str(run.id))
    assert one["requested_by_user_id"] == str(agent.id)


def test_a_request_of_a_person_says_so(session, world, client, auth, case):
    body = arguments_for(TOOL, case) | {"action": TOOL}
    del body["case_id"]
    answer = client.post(
        f"/api/v1/cases/{case.id}/approvals", json=body, headers=auth(world.users["agent"])
    )
    assert answer.status_code == 201
    assert (answer.json()["asked_by_ai"], answer.json()["run_id"]) == (False, None)
    [event] = session.scalars(
        select(CaseEvent).where(CaseEvent.event_type == CaseEventType.APPROVAL_REQUESTED)
    )
    assert "run_id" not in event.details
