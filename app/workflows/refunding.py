"""The steps from a customer's message to a request for a refund (Phase 6 design, section 2).

Code decides what comes next, which order and amount it is about, and whether a rule
says no. The model only says what the customer wants and whether the documents allow
it, and proves both with quotations. The one change is asking a manager, once.
"""

from dataclasses import replace
from typing import Any, TypedDict
from uuid import uuid5

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import START, StateGraph

from app.agents import refunds
from app.agents.case_view import ToolFailedError
from app.agents.refunds import Permission, PolicyCheck, RefundWish
from app.models import DraftStep, HandoverReason, RefundReason
from app.services import approvals, refund_runs
from app.services.approval_policy import ApprovalRules
from app.services.case_policy import CallerContext
from app.services.chat_models import ChatModel, ChatRequest
from app.services.drafts import Claim, ClaimLostError, DraftModel
from app.services.errors import (
    ConflictError,
    DomainError,
    PermissionDeniedError,
    RuleViolationError,
    RunEndedError,
)
from app.tools.agents import Agent
from app.workflows.drafting import (
    Attempt,
    DraftState,
    DraftWorkflow,
    RunFailedError,
    handed_over,
    restored,
    then,
)

MAX_CALLS = 8
MAX_STEPS = 12
TOOL = "create_refund_request"


class RefundState(TypedDict, total=False):
    """As `DraftState`: IDs and checked answers, in dictionaries and lists only."""

    basis: dict[str, Any]
    wish: dict[str, str]  # {"reason", "quotation"}, the second as staff may read it
    passages: dict[str, list[str]]  # {"ids"}
    left_out: dict[str, bool]
    problem: dict[str, str]
    outcome: dict[str, str]


def refund_model(chat: ChatModel | None) -> DraftModel | None:
    return chat and DraftModel(chat.provider, chat.model, refunds.REFUND_PROMPT_VERSION)


class RefundAttempt(Attempt):
    """One attempt of one worker at a run that asks for a refund."""

    def __init__(
        self,
        workflow: DraftWorkflow,
        claim: Claim,
        saver: BaseCheckpointSaver,
        *,
        rules: ApprovalRules | None,
    ) -> None:
        """`rules` is None while agents may not act. Then every run ends before its next step."""
        super().__init__(workflow, claim, saver)
        self._rules = rules
        self._limits = replace(self._limits, calls=min(self._limits.calls, MAX_CALLS))
        self._config |= {"recursion_limit": MAX_STEPS}

    def _model(self) -> DraftModel | None:
        return refund_model(self._workflow.chat)

    def _work(self) -> DraftState | None:
        if self._rules is None:
            raise RunFailedError("agent_actions_off")
        with self._sessions() as session:
            has_asked = self._claim.lock(session).approval_request_id is not None
        if not has_asked:  # else it died after asking, and nothing before that matters now
            state = super()._work()
            if state.get("outcome"):
                return state
        with self._sessions() as session:
            refund_runs.pause(session, self._claim)
        return None

    # --- The graph --------------------------------------------------------------

    def _build(self) -> StateGraph:
        graph = StateGraph(RefundState)
        for step, work in (
            (DraftStep.LOAD, self._load),
            (DraftStep.UNDERSTAND, self._understand),
            (DraftStep.SEARCH, self._search),
            (DraftStep.CHECK_POLICY, self._check_policy),
            (DraftStep.CHECK_RULES, self._check_rules),
            (DraftStep.ASK_APPROVAL, self._ask_approval),
        ):
            graph.add_node(step.value, work)
        graph.add_edge(START, DraftStep.LOAD.value)
        then(graph, DraftStep.LOAD, DraftStep.UNDERSTAND)
        then(graph, DraftStep.UNDERSTAND, DraftStep.SEARCH)
        then(graph, DraftStep.SEARCH, DraftStep.CHECK_POLICY)
        then(graph, DraftStep.CHECK_POLICY, DraftStep.CHECK_RULES)
        then(graph, DraftStep.CHECK_RULES, DraftStep.ASK_APPROVAL)
        then(graph, DraftStep.ASK_APPROVAL, None)
        return graph

    def _load(self, state: RefundState) -> RefundState:
        found = super()._load(state)
        caller = self._begin(DraftStep.LOAD)
        # Before anything is paid: whatever the customer wants, would a rule say no?
        return found | self._refused(caller, found["basis"]["case_version"], None)

    def _understand(self, state: RefundState) -> RefundState:
        # Without the internal notes: only the customer can ask for a refund.
        view = self._view(self._begin(DraftStep.UNDERSTAND), state)
        answer = self._ask(
            state,
            DraftStep.UNDERSTAND,
            refunds.UNDERSTAND,
            RefundWish,
            self._fitting(view, RefundWish),
            check=lambda wish: refunds.checked_wish(wish, view),
            ends_as=HandoverReason.NO_ANSWER,
        )
        if not isinstance(answer, tuple):
            return answer
        wish, more = answer
        if not wish.wants_refund:
            return more | handed_over(HandoverReason.NO_REFUND_WANTED)
        if refunds.names_another_order(view):
            return more | handed_over(HandoverReason.OTHER_ORDER)
        quotation = restored(view, wish.quotation, refunds.MAX_QUOTED)
        return more | {"wish": {"reason": wish.reason.value, "quotation": quotation}}

    def _search(self, state: RefundState) -> RefundState:
        self._begin(DraftStep.SEARCH)
        question = refunds.QUESTIONS[_reason(state)]
        found = self._tools(Agent.KNOWLEDGE).call("search_company_policy", question=question)
        if not found["results"]:
            return handed_over(HandoverReason.NOT_ANSWERED)
        return {"passages": {"ids": [passage["passage_id"] for passage in found["results"]]}}

    def _check_policy(self, state: RefundState) -> RefundState:
        caller = self._begin(DraftStep.CHECK_POLICY)
        ids = state["passages"]["ids"]
        found = self._passages(caller, ids)
        if not found:  # taken away since the search
            return handed_over(HandoverReason.NOT_ANSWERED)
        view = self._view(caller, state, found=found)
        question = refunds.policy_question(_reason(state), found)
        data = refunds.policy_data(question, _reason(state), view)
        answer = self._ask(
            state,
            DraftStep.CHECK_POLICY,
            refunds.CHECK_POLICY,
            PolicyCheck,
            lambda instructions: (ChatRequest(instructions, data, PolicyCheck), False),
            check=lambda policy: refunds.checked_policy(
                question, policy, self._passages(caller, ids)
            ),
            ends_as=HandoverReason.NO_ANSWER,
        )
        if not isinstance(answer, tuple):
            return answer
        verdict, more = answer
        if verdict is Permission.NOT_ALLOWED:
            return more | handed_over(HandoverReason.REFUND_NOT_ALLOWED)
        if verdict is not Permission.ALLOWED:
            return more | handed_over(HandoverReason.NOT_ANSWERED)
        return more

    def _check_rules(self, state: RefundState) -> RefundState:
        caller = self._begin(DraftStep.CHECK_RULES)
        return self._refused(caller, state["basis"]["case_version"], _reason(state))

    def _refused(
        self, caller: CallerContext, version: int, reason: RefundReason | None
    ) -> RefundState:
        """The rules that exist for everyone (D19 to D25), with the facts of the database."""
        try:
            with self._sessions() as session:
                approvals.check_refund(
                    session,
                    caller,
                    self._rules,
                    self._claim.case_id,
                    version=version,
                    reason_code=reason,
                )
        except (ConflictError, RuleViolationError, PermissionDeniedError) as exc:
            # Not permitted although the person still has the case: it was escalated.
            return handed_over(_why(exc.code))
        return {}

    def _ask_approval(self, state: RefundState) -> RefundState:
        """The only change the AI makes. Repeated after a crash, it gives the same request."""
        self._begin(DraftStep.ASK_APPROVAL)
        try:
            self._tools(Agent.ACTION).call(
                TOOL,
                request_id=uuid5(self._claim.run_id, TOOL),
                case_id=str(self._claim.case_id),
                version=state["basis"]["case_version"],
                reason_code=_reason(state).value,
                reason=refunds.reason_for_manager(state["wish"]["quotation"]),
            )
        except ToolFailedError as exc:
            if exc.code == RunEndedError.code:
                raise ClaimLostError from None
            if exc.is_temporary or exc.code not in _RULE_CODES:
                raise
            return handed_over(_why(exc.code))
        return {}


def _reason(state: RefundState) -> RefundReason:
    return RefundReason(state["wish"]["reason"])


def _codes(base: type[DomainError]) -> set[str]:
    return {base.code}.union(*(_codes(error) for error in base.__subclasses__()))


# What the rules of cases and refunds may answer. Anything else is a fault of ours.
_RULE_CODES = _codes(ConflictError) | _codes(RuleViolationError)


def _why(code: str) -> HandoverReason:
    """A rule about the order, or else something about the case that was fine at the start."""
    try:
        return HandoverReason(code)
    except ValueError:
        return HandoverReason.CASE_CHANGED
