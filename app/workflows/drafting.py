"""The steps from a case to a draft, as a LangGraph workflow (design, section 2).

Code decides what comes next, what is read and when to stop. The model only fills
in one fixed form in each step. Every finished step is saved before the next one
starts, so another worker can go on after a crash. Each step makes at most one
call to the model and changes nothing outside the run, so repeating one is safe.
"""

import logging
import time
from collections.abc import Callable
from typing import Any, TypedDict
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.agents import prompts
from app.agents.answers import CaseSummary, Classification
from app.agents.case_view import READ_CASE, CaseView, StepTools, ToolFailedError, fit, read_case
from app.models import Case, CaseVisibility, DraftStep, HandoverReason, Order
from app.models.draft import MAX_DRAFT_REASON_LENGTH, MAX_SUMMARY_LENGTH
from app.repositories import cases as case_repository
from app.services import draft_limits, drafts
from app.services.case_policy import CallerContext
from app.services.chat_errors import ChatError, ChatRefusedError, UnusableAnswerError
from app.services.chat_models import ChatModel, ChatRequest, parse
from app.services.draft_limits import DraftLimits, RunLimitError
from app.services.drafts import (
    AccessLostError,
    Claim,
    ClaimLostError,
    DraftModel,
    DraftParts,
)
from app.tools.runner import ToolRunner
from app.workflows.checkpoints import CheckpointError, open_saver

logger = logging.getLogger(__name__)


class DraftState(TypedDict, total=False):
    """What the steps hand to each other: IDs and answers, never the case or a passage.

    Only dictionaries and lists. LangGraph would save a bare text without encryption.
    """

    basis: dict[str, Any]
    classification: dict[str, Any]
    summary: dict[str, str]
    left_out: dict[str, bool]
    problem: dict[str, str]  # {"step", "rule"} of an answer that could not be used
    outcome: dict[str, str]  # {"handover": why} once a person has to take over


class RunFailedError(Exception):
    """The run ends without a complete draft. What was finished before is kept."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DraftWorkflow:
    """Everything that stays the same from run to run."""

    def __init__(
        self,
        engine: Engine,
        sessions: sessionmaker[Session],
        tools: ToolRunner,
        chat: ChatModel | None,
        limits: DraftLimits,
        *,
        checkpoint_key: bytes,
        on_progress: Callable[[], None] = lambda: None,
    ) -> None:
        self.sessions, self.tools, self.chat, self.limits = sessions, tools, chat, limits
        self.on_progress = on_progress
        self._engine, self._checkpoint_key = engine, checkpoint_key

    def run(self, run_id: UUID) -> None:
        """One attempt, or nothing if the run is not due."""
        # Connected before the run is claimed: without a database, no attempt is used.
        with open_saver(self._engine, self._checkpoint_key) as saver:
            with self.sessions() as session:
                claim = drafts.claim(session, run_id, self.limits)
            if claim is not None:
                _Attempt(self, claim, saver).go()


def draft_model(chat: ChatModel | None) -> DraftModel | None:
    return chat and DraftModel(chat.provider, chat.model, prompts.PROMPT_VERSION)


class _Attempt:
    def __init__(self, workflow: DraftWorkflow, claim: Claim, saver: BaseCheckpointSaver) -> None:
        self._workflow, self._claim = workflow, claim
        self._sessions, self._limits = workflow.sessions, workflow.limits
        self._config = {"configurable": {"thread_id": str(claim.run_id)}}
        self._graph = self._build().compile(checkpointer=saver)

    # --- One attempt ------------------------------------------------------------

    def go(self) -> None:
        code = handover = None
        try:
            state = self._work()
            handover = state.get("outcome", {}).get("handover")
        except ClaimLostError:
            logger.info("draft run lost", extra={"run_id": str(self._claim.run_id)})
            return
        except AccessLostError as exc:
            self._finish({}, exc.code)
            return
        except (RunFailedError, RunLimitError) as exc:
            code = exc.code
        except CheckpointError:
            self._finish({}, "checkpoint_unreadable")
            return
        except (ChatError, ToolFailedError) as exc:
            if exc.is_temporary and self._try_later(exc.code):
                return
            code = exc.code
        if code:
            state = self._saved()
        self._finish(state, code, HandoverReason(handover) if handover else None)

    def _work(self) -> DraftState:
        with self._sessions() as session:
            run = self._claim.lock(session)
            model = draft_model(self._workflow.chat)
        if model is None:
            raise RunFailedError("drafts_off")
        if not model.made(run):
            raise RunFailedError("model_changed")
        if self._claim.gives_up:
            raise RunFailedError("attempts_used")
        # LangSmith would send every text to another company if one variable were set.
        with tracing_context(enabled=False):
            saved = self._graph.get_state(self._config)
            if saved.created_at and not saved.next:
                return saved.values  # it died after the last step
            start = None if saved.created_at else {}
            return self._graph.invoke(start, self._config, durability="sync")

    def _saved(self) -> DraftState:
        try:
            with tracing_context(enabled=False):
                return self._graph.get_state(self._config).values
        except CheckpointError:
            return {}

    def _try_later(self, code: str) -> bool:
        with self._sessions() as session:
            waits = drafts.try_later(session, self._claim)
        if waits:
            logger.info(
                "draft run waits", extra={"run_id": str(self._claim.run_id), "reason": code}
            )
        return waits

    def _finish(
        self, state: DraftState, code: str | None, handover: HandoverReason | None = None
    ) -> None:
        with self._sessions() as session:
            try:
                status = drafts.finish(
                    session, self._claim, _parts(state), failure_code=code, handover=handover
                )
            except ClaimLostError:
                return
        logger.info(
            "draft run finished",
            extra={
                "run_id": str(self._claim.run_id),
                "status": status.value,
                "reason": code or handover,
            },
        )

    # --- The graph --------------------------------------------------------------

    def _build(self) -> StateGraph:
        graph = StateGraph(DraftState)
        graph.add_node(DraftStep.LOAD.value, self._load)
        graph.add_node(DraftStep.CLASSIFY.value, self._classify)
        graph.add_node(DraftStep.SUMMARIZE.value, self._summarize)
        graph.add_edge(START, DraftStep.LOAD.value)
        graph.add_edge(DraftStep.LOAD.value, DraftStep.CLASSIFY.value)
        _then(graph, DraftStep.CLASSIFY, DraftStep.SUMMARIZE)
        _then(graph, DraftStep.SUMMARIZE, None)
        return graph

    def _begin(self, step: DraftStep) -> CallerContext:
        self._workflow.on_progress()
        with self._sessions() as session:
            return self._claim.begin(session, step)

    def _load(self, _state: DraftState) -> DraftState:
        caller = self._begin(DraftStep.LOAD)
        case_id = self._claim.case_id
        with self._sessions() as session:
            case = session.get_one(Case, case_id)
            up_to = case_repository.newest_note_seq(session, case_id)
            latest, _ = case_repository.latest_notes(
                session, case_id, CaseVisibility.CUSTOMER, 1, up_to
            )
            order = case.order_id and session.get_one(Order, case.order_id)
            basis = {
                "up_to_seq": up_to,
                "case_version": case.version,
                "last_message_id": str(latest[0].id) if latest else None,
                "order_updated_at": order.updated_at.isoformat() if order else None,
            }
        # Read once now, so that a case that cannot be read costs nothing.
        self._view(caller, {"basis": basis})
        return {"basis": basis}

    def _classify(self, state: DraftState) -> DraftState:
        view = self._view(self._begin(DraftStep.CLASSIFY), state)
        answer = self._ask(state, view, DraftStep.CLASSIFY, prompts.CLASSIFY, Classification)
        if not isinstance(answer, tuple):
            return answer
        found, more = answer
        values = found.model_dump(mode="json")
        for name in ("category_reason", "priority_reason"):
            values[name] = _restored(view, values[name], MAX_DRAFT_REASON_LENGTH)
        return more | {"classification": values}

    def _summarize(self, state: DraftState) -> DraftState:
        caller = self._begin(DraftStep.SUMMARIZE)
        view = self._view(caller, state, with_notes=True)
        answer = self._ask(state, view, DraftStep.SUMMARIZE, prompts.SUMMARIZE, CaseSummary)
        if not isinstance(answer, tuple):
            return answer
        found, more = answer
        return more | {"summary": {"text": _restored(view, found.summary, MAX_SUMMARY_LENGTH)}}

    # --- What the steps share ---------------------------------------------------

    def _view(
        self, caller: CallerContext, state: DraftState, *, with_notes: bool = False
    ) -> CaseView:
        tools = StepTools(self._workflow.tools, self._claim.user_id, READ_CASE)
        return read_case(
            tools,
            self._sessions,
            caller,
            self._claim.case_id,
            up_to_seq=state["basis"]["up_to_seq"],
            with_notes=with_notes,
        )

    def _ask[T: BaseModel](
        self, state: DraftState, view: CaseView, step: DraftStep, instructions: str, schema: type[T]
    ) -> tuple[T, DraftState] | DraftState:
        """The answer and what else to save, or only what to save if there is no answer."""
        broken = _broken_rule(state, step)
        if broken:
            instructions += f"\n\nYour last answer could not be used ({broken}). Follow the schema."
        request, left_out = fit(
            view, lambda data: ChatRequest(instructions, data, schema), self._limits.input_tokens
        )
        try:
            answer = self._call(step, request)
        except ChatRefusedError:
            return {"problem": {}, "outcome": {"handover": HandoverReason.NO_ANSWER.value}}
        except UnusableAnswerError as exc:
            if broken:
                raise RunFailedError(exc.code) from None
            return {"problem": {"step": step.value, "rule": exc.rule}}
        return answer, {"problem": {}} | ({"left_out": {"messages": True}} if left_out else {})

    def _call(self, step: DraftStep, request: ChatRequest) -> Any:
        """One call to the model, within every limit and recorded without any text."""
        chat, limits, claim = self._workflow.chat, self._limits, self._claim
        if request.estimated_tokens > limits.input_tokens:
            raise RunLimitError("draft_too_long")
        with self._sessions() as session:
            call_id = draft_limits.reserve(
                session,
                claim.run_id,
                claim.user_id,
                limits,
                step=step,
                provider=chat.provider,
                model=chat.model,
                input_bytes=request.size_bytes,
                check=lambda: claim.lock(session),
            )
        # No transaction is open from here until the answer is there.
        seconds = limits.seconds_for_call(claim.worked_now())
        started, outcome, usage, answer = time.monotonic(), "internal_error", None, None
        try:
            reply = chat.complete(request, max_tokens=limits.output_tokens, seconds=seconds)
            usage = reply.usage
            answer = parse(request.schema, reply)
            outcome = "answered"
        except ChatError as exc:
            outcome, usage = exc.code, exc.usage
            raise
        except Exception as exc:
            logger.error("chat model failed", extra={"error_type": type(exc).__name__})
            raise RunFailedError("internal_error") from None
        finally:
            self._settle(call_id, step, outcome, usage, started)
        return answer

    def _settle(
        self, call_id: UUID, step: DraftStep, outcome: str, usage: Any, started: float
    ) -> None:
        numbers = {
            "duration_ms": int((time.monotonic() - started) * 1000),
            "input_tokens": usage and usage.input_tokens,
            "output_tokens": usage and usage.output_tokens,
        }
        cost = usage and usage.cost
        with self._sessions() as session:
            draft_limits.settle(session, call_id, outcome=outcome, cost=cost, **numbers)
        logger.info(
            "chat model called",
            extra={
                "run_id": str(self._claim.run_id),
                "step": step.value,
                "model": self._workflow.chat.model,
                "outcome": outcome,
                "cost": None if cost is None else float(cost),
            }
            | numbers,
        )


def _then(graph: StateGraph, step: DraftStep, following: DraftStep | None) -> None:
    """Go on, ask once more after an answer that could not be used, or stop."""
    after = following.value if following else END

    def choose(state: DraftState) -> str:
        if state.get("outcome"):
            return END
        return step.value if _broken_rule(state, step) else after

    graph.add_conditional_edges(step.value, choose, list({step.value, after, END}))


def _broken_rule(state: DraftState, step: DraftStep) -> str | None:
    problem = state.get("problem") or {}
    return problem["rule"] if problem.get("step") == step.value else None


def _restored(view: CaseView, text: str, limit: int) -> str:
    """With the names and numbers staff know, unless it no longer fits then."""
    restored = view.redactor.restore(text)
    return restored if len(restored) <= limit else text


def _parts(state: DraftState) -> DraftParts | None:
    if "basis" not in state:
        return None
    return DraftParts(
        basis=state["basis"],
        messages_left_out=bool(state.get("left_out")),
        classification=state.get("classification"),
        summary=state.get("summary", {}).get("text"),
    )
