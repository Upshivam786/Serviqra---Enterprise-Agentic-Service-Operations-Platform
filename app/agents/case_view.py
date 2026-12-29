"""Reading a case for the model, as the person who asked, and only what a step may see.

Every step reads again, so nothing of a case is kept between steps and a lost
permission counts at once. Personal data is taken out before anything is returned.
"""

from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from app.agents.redaction import Redactor
from app.models import CaseNote, CaseVisibility, Customer
from app.repositories.users import names_in
from app.services import case_notes
from app.services.case_policy import CallerContext
from app.services.chat_request import ChatRequest
from app.services.draft_limits import RunLimitError
from app.services.drafts import ACCESS_LOST, AccessLostError
from app.tools.agents import Agent
from app.tools.registry import REGISTRY, Kind
from app.tools.runner import ToolContext, ToolRunner
from app.tools.schemas import Retry

MAX_MESSAGES = 20
MAX_NOTES = 10
MAX_CHARACTERS = 12_000

_NO_ACCESS = {"case_not_found", "order_not_found", "forbidden"}


class ToolFailedError(Exception):
    """A tool gave no result. Only its fixed code is kept."""

    def __init__(self, code: str, *, is_temporary: bool) -> None:
        super().__init__(code)
        self.code = code
        self.is_temporary = is_temporary


@dataclass(frozen=True)
class StepTools:
    """The tools of one agent, used by code as the person who asked. No model gets any."""

    runner: ToolRunner
    user_id: UUID
    agent: Agent
    run_id: UUID | None = None

    def call(
        self, name: str, *, request_id: UUID | None = None, **arguments: Any
    ) -> dict[str, Any]:
        """`request_id` is needed for a tool that changes something, so that it does so once."""
        context = ToolContext(self.user_id, request_id or uuid4(), self.agent, self.run_id)
        if request_id is None and REGISTRY[name].kind is not Kind.READ:
            raise ValueError("a change needs a request ID that stays the same")
        answer = self.runner.call(context, name, arguments)
        if answer.error is None:
            return answer.result
        if answer.error.code in _NO_ACCESS:
            raise AccessLostError(ACCESS_LOST)
        is_temporary = answer.error.retry is Retry.SAME_REQUEST
        raise ToolFailedError(answer.error.code, is_temporary=is_temporary)


@dataclass(frozen=True)
class CaseView:
    """What may be sent about a case. Never its priority, team, assignee or reasons."""

    subject: str = field(repr=False)
    description: str = field(repr=False)
    messages: tuple[dict[str, str], ...] = field(repr=False)  # oldest first
    order: dict[str, Any] | None = field(repr=False)
    internal_notes: tuple[str, ...] | None = field(repr=False)  # None where they are not allowed
    left_out: bool
    redactor: Redactor = field(repr=False)

    @property
    def data(self) -> dict[str, Any]:
        data = {
            "subject": self.subject,
            "description": self.description,
            "messages": list(self.messages),
            "order": self.order,
        }
        if self.internal_notes is not None:
            data["internal_notes"] = list(self.internal_notes)
        return data


def read_case(
    tools: StepTools,
    sessions: sessionmaker[Session],
    caller: CallerContext,
    case_id: UUID,
    *,
    up_to_seq: int,
    with_notes: bool = False,
    other_texts: Collection[str] = (),
) -> CaseView:
    """The case as it was when the run started: messages saved later are left out."""
    case = tools.call("get_case_details", case_id=str(case_id))["case"]
    customer = tools.call("get_customer_profile", case_id=str(case_id))
    order = case["order_id"] and tools.call("get_order_status", order_id=case["order_id"])
    with sessions() as session:

        def latest(visibility: CaseVisibility, limit: int) -> tuple[list[CaseNote], int]:
            page = case_notes.latest_notes(
                session, caller, case_id, visibility, limit, up_to_seq=up_to_seq
            )
            return list(page.notes), page.total

        messages, total = latest(CaseVisibility.CUSTOMER, MAX_MESSAGES)
        notes = latest(CaseVisibility.INTERNAL, MAX_NOTES)[0] if with_notes else []
        login = session.get_one(Customer, UUID(customer["id"])).user_id
        written = [case["subject"], case["description"], *(n.body for n in (*messages, *notes))]
        written += other_texts  # names in them are taken out too
        redactor = Redactor(
            case_number=case["case_number"],
            order_number=order["order_number"] if order else None,
            customer_name=customer["name"],
            other_names=names_in(session, "\n".join(written)) - {customer["name"]},
        )
    subject, description = redactor.clean(case["subject"]), redactor.clean(case["description"])
    room = MAX_CHARACTERS - len(subject) - len(description)
    kept: list[dict[str, str]] = []
    for message in reversed(messages):
        text = redactor.clean(message.body)
        room -= len(text)
        if room < 0:
            break
        author = "customer" if message.author_user_id == login else "staff"
        kept.insert(0, {"from": author, "text": text})
    return CaseView(
        subject=subject,
        description=description,
        messages=tuple(kept),
        order=_order(order) if order else None,
        internal_notes=tuple(redactor.clean(n.body) for n in notes) if with_notes else None,
        left_out=len(kept) < total,
        redactor=redactor,
    )


def _order(order: dict[str, Any]) -> dict[str, Any]:
    delivered = order["delivered_at"]
    days = delivered and (datetime.now(UTC) - datetime.fromisoformat(delivered)).days
    return {
        "status": order["status"],
        "amount": f"{order['currency']} {order['amount']}",
        "delivered_days_ago": days,
        "refunded": order["refunded"],
    }


def fit(
    view: CaseView, request_for: Callable[[dict[str, Any]], ChatRequest], max_tokens: int
) -> tuple[ChatRequest, bool]:
    """The request without the oldest texts that do not fit, and whether any is missing."""
    while True:
        request = request_for(view.data)
        if request.estimated_tokens <= max_tokens:
            return request, view.left_out
        if view.internal_notes:
            view = replace(view, internal_notes=view.internal_notes[1:], left_out=True)
        elif view.messages:
            view = replace(view, messages=view.messages[1:], left_out=True)
        else:
            raise RunLimitError("draft_too_long")
