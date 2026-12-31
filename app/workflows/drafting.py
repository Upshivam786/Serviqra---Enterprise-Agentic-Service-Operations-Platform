"""The steps from a case to a draft, as a LangGraph workflow (design, section 2).

Code decides what comes next, what is read and when to stop. The model only fills
in one fixed form in each step. Every finished step is saved before the next one
starts, so another worker can go on after a crash. Each step makes at most one
call to the model and changes nothing outside the run, so repeating one is safe.
"""

import logging
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any, TypedDict
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import BaseModel
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.agents import prompts, replies, sources
from app.agents.answers import (
    CaseSummary,
    Classification,
    DraftedReply,
    Questions,
    ReplyCheck,
    SourceCheck,
    Verdict,
)
from app.agents.case_view import (
    CaseView,
    StepTools,
    ToolFailedError,
    fit,
    read_case,
)
from app.models import Case, CaseVisibility, DraftStep, HandoverReason, Order, RunKind
from app.models.draft import MAX_DRAFT_REASON_LENGTH, MAX_SUMMARY_LENGTH
from app.repositories import cases as case_repository
from app.services import draft_limits, drafts, knowledge_search
from app.services.case_policy import CallerContext
from app.services.chat_errors import ChatError, ChatRefusedError, UnusableAnswerError
from app.services.chat_models import ChatModel, ChatRequest, parse
from app.services.draft_limits import DraftLimits, RunLimitError
from app.services.draft_messages import MAX_QUESTIONS, TOO_MANY_QUESTIONS
from app.services.drafts import (
    ACCESS_LOST,
    AccessLostError,
    Claim,
    ClaimLostError,
    DraftModel,
    DraftParts,
)
from app.services.errors import NotFoundError, PermissionDeniedError
from app.services.knowledge_search import FoundPassage
from app.tools.agents import Agent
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
    questions: list[dict[str, Any]]  # {"text", "verdict", "passage_ids"}, as they are saved
    citations: list[dict[str, Any]]
    reply: dict[str, Any]  # {"sentences"}, and "text" once it passed every check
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
        refunds: "Callable[[DraftWorkflow, Claim, BaseCheckpointSaver], Attempt] | None" = None,
    ) -> None:
        self.sessions, self.tools, self.chat, self.limits = sessions, tools, chat, limits
        self.on_progress = on_progress
        # How a run of the other kind is worked on. It lives in `refunding`.
        self._refunds = refunds
        self._engine, self._checkpoint_key = engine, checkpoint_key

    def run(self, run_id: UUID) -> None:
        """One attempt, or nothing if the run is not due."""
        # Connected before the run is claimed: without a database, no attempt is used.
        with open_saver(self._engine, self._checkpoint_key) as saver:
            with self.sessions() as session:
                claim = drafts.claim(session, run_id, self.limits)
            if claim is not None:
                attempt = Attempt if claim.kind is RunKind.DRAFT else self._refunds
                attempt(self, claim, saver).go()


def draft_model(chat: ChatModel | None) -> DraftModel | None:
    return chat and DraftModel(chat.provider, chat.model, prompts.PROMPT_VERSION)


class Attempt:
    """One attempt of one worker at a run that makes a draft."""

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
            if state is None:
                return  # it waits for a person, and nobody works on it
            handover = state.get("outcome", {}).get("handover")
        except ClaimLostError:
            logger.info("draft run lost", extra={"run_id": str(self._claim.run_id)})
            return
        except AccessLostError as exc:
            self._finish({}, exc.code)
            return
        except (NotFoundError, PermissionDeniedError):  # lost while a step was reading
            self._finish({}, ACCESS_LOST)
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

    def _model(self) -> DraftModel | None:
        return draft_model(self._workflow.chat)

    def _work(self) -> DraftState | None:
        with self._sessions() as session:
            run = self._claim.lock(session)
            model = self._model()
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
        then(graph, DraftStep.CLASSIFY, DraftStep.SUMMARIZE)
        graph.add_node(DraftStep.QUESTIONS.value, self._find_questions)
        graph.add_node(DraftStep.SEARCH.value, self._search)
        graph.add_node(DraftStep.CHECK_SOURCES.value, self._check_sources)
        then(graph, DraftStep.SUMMARIZE, DraftStep.QUESTIONS)
        then(graph, DraftStep.QUESTIONS, DraftStep.SEARCH)
        then(graph, DraftStep.SEARCH, DraftStep.CHECK_SOURCES)
        graph.add_node(DraftStep.DRAFT_REPLY.value, self._draft_reply)
        graph.add_node(DraftStep.CHECK_REPLY.value, self._check_reply)
        then(graph, DraftStep.CHECK_SOURCES, DraftStep.DRAFT_REPLY)
        then(graph, DraftStep.DRAFT_REPLY, DraftStep.CHECK_REPLY)
        then(graph, DraftStep.CHECK_REPLY, None)
        return graph

    def _begin(self, step: DraftStep) -> CallerContext:
        self._workflow.on_progress()
        with self._sessions() as session:
            return self._claim.begin(session, step)

    def _load(self, _state: DraftState) -> DraftState:
        caller = self._begin(DraftStep.LOAD)
        basis = self._basis()
        # Read once now, so that a case that cannot be read costs nothing.
        self._view(caller, {"basis": basis})
        return {"basis": basis}

    def _basis(self) -> dict[str, Any]:
        """The case as it is now, to tell later whether it moved on."""
        case_id = self._claim.case_id
        with self._sessions() as session:
            case = session.get_one(Case, case_id)
            up_to = case_repository.newest_note_seq(session, case_id)
            latest, _ = case_repository.latest_notes(
                session, case_id, CaseVisibility.CUSTOMER, 1, up_to
            )
            order = case.order_id and session.get_one(Order, case.order_id)
            return {
                "up_to_seq": up_to,
                "case_version": case.version,
                "last_message_id": str(latest[0].id) if latest else None,
                "order_updated_at": order.updated_at.isoformat() if order else None,
            }

    def _classify(self, state: DraftState) -> DraftState:
        view = self._view(self._begin(DraftStep.CLASSIFY), state)
        answer = self._ask(
            state,
            DraftStep.CLASSIFY,
            prompts.CLASSIFY,
            Classification,
            self._fitting(view, Classification),
        )
        if not isinstance(answer, tuple):
            return answer
        found, more = answer
        values = found.model_dump(mode="json")
        for name in ("category_reason", "priority_reason"):
            values[name] = restored(view, values[name], MAX_DRAFT_REASON_LENGTH)
        return more | {"classification": values}

    def _summarize(self, state: DraftState) -> DraftState:
        caller = self._begin(DraftStep.SUMMARIZE)
        view = self._view(caller, state, with_notes=True)
        answer = self._ask(
            state,
            DraftStep.SUMMARIZE,
            prompts.SUMMARIZE,
            CaseSummary,
            self._fitting(view, CaseSummary),
        )
        if not isinstance(answer, tuple):
            return answer
        found, more = answer
        return more | {"summary": {"text": restored(view, found.summary, MAX_SUMMARY_LENGTH)}}

    def _find_questions(self, state: DraftState) -> DraftState:
        # Without the internal notes, the summary and the suggestions: from here on,
        # everything could end up in front of the customer.
        step = DraftStep.QUESTIONS
        view = self._view(self._begin(step), state)
        answer = self._ask(
            state,
            DraftStep.QUESTIONS,
            prompts.QUESTIONS,
            Questions,
            self._fitting(view, Questions),
            check=lambda answer: _few_enough(answer, again=_broken_rule(state, step) is not None),
        )
        if not isinstance(answer, tuple):
            return answer
        found, more = answer
        if not found.questions:
            return more | handed_over(HandoverReason.NO_POLICY_QUESTION)
        questions = [{"text": t, "verdict": None, "passage_ids": []} for t in found.questions]
        if len(questions) > MAX_QUESTIONS:
            # None is dropped: a person sees them all, and why the run ended (D71).
            return more | {"questions": questions} | handed_over(HandoverReason.NO_ANSWER)
        return more | {"questions": questions}

    def _search(self, state: DraftState) -> DraftState:
        self._begin(DraftStep.SEARCH)
        tools = self._tools(Agent.KNOWLEDGE)
        questions = []
        for question in state["questions"]:
            found = tools.call("search_company_policy", question=question["text"])["results"]
            ids = [passage["passage_id"] for passage in found]
            questions.append(question | {"passage_ids": ids})
        return {"questions": questions}

    def _check_sources(self, state: DraftState) -> DraftState:
        caller = self._begin(DraftStep.CHECK_SOURCES)
        # Nothing found, or nothing left that both may read: not answered.
        questions = [q | {"verdict": Verdict.NOT_ANSWERED.value} for q in state["questions"]]
        checked = [
            sources.OpenQuestion(index, question["text"], passages)
            for index, question in enumerate(questions)
            if (passages := self._passages(caller, question["passage_ids"]))
        ]
        if not checked:
            return {"questions": questions} | handed_over(HandoverReason.NOT_ANSWERED)
        found = [passage for question in checked for passage in question.passages]
        redactor = self._view(caller, state, found=found).redactor
        data = sources.request_data(checked, redactor)

        def verify(answer: SourceCheck) -> tuple[dict[int, Verdict], list[dict[str, Any]]]:
            ids = [str(found.passage.id) for question in checked for found in question.passages]
            return sources.verified(checked, answer, self._passages(caller, ids))

        answer = self._ask(
            state,
            DraftStep.CHECK_SOURCES,
            prompts.CHECK_SOURCES,
            SourceCheck,
            lambda instructions: (ChatRequest(instructions, data, SourceCheck), False),
            check=verify,
            ends_as=HandoverReason.NO_ANSWER,
        )
        if not isinstance(answer, tuple):
            return answer
        (verdicts, citations), more = answer
        for index, verdict in verdicts.items():
            questions[index]["verdict"] = verdict.value
        result = more | {"questions": questions, "citations": citations}
        # Half an answer goes to a person too (D66).
        if any(question["verdict"] != Verdict.ANSWERED for question in questions):
            result |= handed_over(HandoverReason.NOT_ANSWERED)
        return result

    def _draft_reply(self, state: DraftState) -> DraftState:
        # As when looking for questions: nothing that only staff may read.
        caller = self._begin(DraftStep.DRAFT_REPLY)
        proven = self._proven(caller, state)
        if proven is None:
            return handed_over(HandoverReason.NOT_SUPPORTED)
        view = self._view(caller, state, found=proven)
        quoted = _sources(state, proven, view)
        answers = [
            {
                "question": question["text"],
                "quotations": [
                    {"quotation_id": source.label, "title": source.title, "text": source.text}
                    for source in quoted
                    if source.question == index
                ],
            }
            for index, question in enumerate(state["questions"])
        ]
        answer = self._ask(
            state,
            DraftStep.DRAFT_REPLY,
            prompts.DRAFT_REPLY,
            DraftedReply,
            lambda instructions: fit(
                view,
                lambda data: ChatRequest(instructions, data | {"answers": answers}, DraftedReply),
                self._limits.input_tokens,
            ),
            check=lambda reply: replies.checked_sentences(reply, quoted, view.order),
            ends_as=HandoverReason.NOT_SUPPORTED,
        )
        if not isinstance(answer, tuple):
            return answer
        sentences, more = answer
        return more | {"reply": {"sentences": sentences}}

    def _check_reply(self, state: DraftState) -> DraftState:
        """Asked anew, without the case and the reasons for the draft."""
        caller = self._begin(DraftStep.CHECK_REPLY)
        proven = self._proven(caller, state)
        if proven is None:
            return handed_over(HandoverReason.NOT_SUPPORTED)
        view = self._view(caller, state, found=proven)
        quoted = _sources(state, proven, view)
        sentences = state["reply"]["sentences"]
        data = {
            "sentences": [
                {
                    "sentence_id": replies.sentence_label(n),
                    "text": sentence["text"],
                    "quotations": [quoted[source].text for source in sentence["sources"]],
                }
                for n, sentence in enumerate(sentences)
            ]
        }
        answer = self._ask(
            state,
            DraftStep.CHECK_REPLY,
            prompts.CHECK_REPLY,
            ReplyCheck,
            lambda instructions: (ChatRequest(instructions, data, ReplyCheck), False),
            check=lambda result: replies.is_supported(sentences, result),
            ends_as=HandoverReason.NO_ANSWER,
        )
        if not isinstance(answer, tuple):
            return answer
        is_supported, more = answer
        text = replies.final_text(sentences, view.redactor)
        # A document could have been taken away while the model was thinking.
        if not is_supported or text is None or self._proven(caller, state) is None:
            return more | handed_over(HandoverReason.NOT_SUPPORTED)
        return more | {"reply": {"sentences": sentences, "text": text}}

    # --- What the steps share ---------------------------------------------------

    def _proven(self, caller: CallerContext, state: DraftState) -> Sequence[FoundPassage] | None:
        """The passage of each citation, or None unless every quotation still holds."""
        citations = state["citations"]
        found = {
            str(passage.passage.id): passage
            for passage in self._passages(caller, [c["chunk_id"] for c in citations])
        }
        if not all(sources.still_holds(c, found.get(c["chunk_id"])) for c in citations):
            return None
        return [found[citation["chunk_id"]] for citation in citations]

    def _passages(self, caller: CallerContext, ids: list[str]) -> Sequence[FoundPassage]:
        """As they are now, and only what the agent and customers may both read."""
        with self._sessions() as session:
            found = knowledge_search.read_again(
                session, caller, [UUID(id_) for id_ in ids], for_customers=True
            )
            session.expunge_all()
            return found

    def _tools(self, agent: Agent) -> StepTools:
        return StepTools(self._workflow.tools, self._claim.user_id, agent, self._claim.run_id)

    def _fitting(
        self, view: CaseView, schema: type[BaseModel]
    ) -> Callable[[str], tuple[ChatRequest, bool]]:
        limit = self._limits.input_tokens
        return lambda instructions: fit(
            view, lambda data: ChatRequest(instructions, data, schema), limit
        )

    def _view(
        self,
        caller: CallerContext,
        state: DraftState,
        *,
        with_notes: bool = False,
        found: Sequence[FoundPassage] = (),
        memory_period: timedelta | None = None,
    ) -> CaseView:
        tools = self._tools(Agent.INVESTIGATION)
        return read_case(
            tools,
            self._sessions,
            caller,
            self._claim.case_id,
            up_to_seq=state["basis"]["up_to_seq"],
            with_notes=with_notes,
            memory_period=memory_period,
            other_texts=[
                text
                for one in found
                for text in (one.document.title, one.passage.section, one.passage.text)
            ],
        )

    def _ask[T: BaseModel](
        self,
        state: DraftState,
        step: DraftStep,
        instructions: str,
        schema: type[T],
        request_for: Callable[[str], tuple[ChatRequest, bool]],
        *,
        check: Callable[[T], Any] = lambda answer: answer,
        ends_as: HandoverReason | None = None,
    ) -> tuple[Any, DraftState] | DraftState:
        """The answer and what else to save, or only what to save if there is no answer.

        `check` may refuse an answer too. After a second one that cannot be used,
        the run ends as this handover, or fails if there is none.
        """
        broken = _broken_rule(state, step)
        if broken == TOO_MANY_QUESTIONS:
            instructions += f"\n\n{prompts.FEWER_QUESTIONS}"
        elif broken:
            instructions += f"\n\nYour last answer could not be used ({broken}). Follow the schema."
        request, left_out = request_for(instructions)
        try:
            answer = check(self._call(step, request))
        except ChatRefusedError:
            return {"problem": {}} | handed_over(HandoverReason.NO_ANSWER)
        except UnusableAnswerError as exc:
            if broken and ends_as:
                return {"problem": {}} | handed_over(ends_as)
            if broken:
                raise RunFailedError(exc.code) from None
            return {"problem": {"step": step.value, "rule": exc.rule}}
        return answer, {"problem": {}} | ({"left_out": {"messages": True}} if left_out else {})

    def _call(self, step: DraftStep, request: ChatRequest) -> Any:
        """One call to the model, within every limit and recorded without any text."""
        chat, limits, claim = self._workflow.chat, self._limits, self._claim
        if request.estimated_tokens > limits.input_tokens:
            raise RunLimitError("draft_too_long")
        limits.seconds_for_call(claim.worked_now())  # no money is set aside without time left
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


def then(graph: StateGraph, step: DraftStep, following: DraftStep | None) -> None:
    """Go on, ask once more after an answer that could not be used, or stop."""
    after = following.value if following else END

    def choose(state: DraftState) -> str:
        if state.get("outcome"):
            return END
        return step.value if _broken_rule(state, step) else after

    graph.add_conditional_edges(step.value, choose, list({step.value, after, END}))


def _few_enough(answer: Questions, *, again: bool) -> Questions:
    if len(answer.questions) > MAX_QUESTIONS and not again:
        raise UnusableAnswerError(TOO_MANY_QUESTIONS)
    return answer


def _sources(
    state: DraftState, found: Sequence[FoundPassage], view: CaseView
) -> list[replies.Source]:
    return [
        replies.Source(
            label=f"c{n + 1}",
            question=citation["question"],
            title=view.redactor.clean(passage.document.title),
            text=view.redactor.clean(citation["quotation"]),
        )
        for n, (citation, passage) in enumerate(zip(state["citations"], found, strict=True))
    ]


def _citations(state: DraftState) -> list[dict[str, Any]]:
    """As they are saved: once for each sentence of the reply that a quotation proves."""
    citations = state.get("citations", [])
    if "text" not in state.get("reply", {}):
        return citations
    by_source: dict[int, list[int | None]] = {n: [] for n in range(len(citations))}
    for n, sentence in enumerate(state["reply"]["sentences"]):
        for source in sentence["sources"]:
            by_source[source].append(n)
    return [
        citation | {"sentence": sentence}
        for n, citation in enumerate(citations)
        for sentence in by_source[n] or [None]
    ]


def handed_over(reason: HandoverReason) -> DraftState:
    return {"outcome": {"handover": reason.value}}


def _broken_rule(state: DraftState, step: DraftStep) -> str | None:
    problem = state.get("problem") or {}
    return problem["rule"] if problem.get("step") == step.value else None


def restored(view: CaseView, text: str, limit: int) -> str:
    """With the names and numbers staff know, unless it no longer fits then."""
    full = view.redactor.restore(text)
    return full if len(full) <= limit else text


def _parts(state: DraftState) -> DraftParts | None:
    if "basis" not in state:
        return None
    return DraftParts(
        basis=state["basis"],
        messages_left_out=bool(state.get("left_out")),
        classification=state.get("classification"),
        summary=state.get("summary", {}).get("text"),
        questions=state.get("questions", []),
        citations=_citations(state),
        reply=state.get("reply", {}).get("text"),
    )
