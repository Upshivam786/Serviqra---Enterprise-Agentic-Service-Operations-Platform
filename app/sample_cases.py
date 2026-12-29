"""Invented cases for trying the app, with a sample agent and a sample manager.

Never in production: the command refuses. It only adds what is missing, through the
same services as everyone else, so that history and audit records are as usual. What is
there already stays as it is, also after somebody worked on it.
"""

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseCategory,
    CasePriority,
    CaseStatus,
    Customer,
    RoleName,
    SupportTeam,
    User,
)
from app.repositories import customers as customer_repository
from app.repositories import support_teams as team_repository
from app.repositories import users as user_repository
from app.services import (
    case_assignment,
    case_edits,
    case_lifecycle,
    case_notes,
    cases,
    support_teams,
)
from app.services.caller import build_caller_context
from app.services.case_policy import CallerContext
from app.services.seed import DATA_DIR
from app.services.users import create_user

TEAM = "Sample team"
AGENT = ("sample-agent@example.com", "Sample Agent", RoleName.SUPPORT_AGENT)
MANAGER = ("sample-manager@example.com", "Sample Manager", RoleName.MANAGER)


class SampleCasesError(Exception):
    """Something else already uses a name of the sample data. Nothing was changed."""


@dataclass(frozen=True)
class Added:
    accounts: list[str]
    cases: int
    already_there: int


def add_sample_cases(
    session: Session,
    administrator: User,
    ask_password: Callable[[], str],
    data_dir: Path = DATA_DIR,
) -> Added:
    """`ask_password` is called only if the agent or the manager is missing."""
    data = json.loads((data_dir / "sample_cases.json").read_text())
    _refuse_strangers(session, data["customers"])
    missing = [one for one in (MANAGER, AGENT) if not user_repository.get_by_email(session, one[0])]
    password = ask_password() if missing else ""
    for email, name, role in missing:
        create_user(
            session, administrator, email=email, full_name=name, password=password, role=role
        )
    team = team_repository.get_by_name(session, TEAM)
    is_new_team = team is None
    if team is None:
        team = support_teams.create_team(
            session, administrator, name=TEAM, description="Invented cases, for trying the app"
        )
    if is_new_team or AGENT in missing:
        support_teams.add_member(session, administrator, team_name=TEAM, email=AGENT[0])
    owners = [_owner(session, administrator, row) for row in data["customers"]]
    agent, manager = (
        build_caller_context(session, user_repository.get_by_email(session, email))
        for email, _, _ in (AGENT, MANAGER)
    )
    added = 0
    for row in data["cases"]:
        owner = owners[row["customer"] - 1]
        found = select(Case.id).where(
            Case.customer_id == owner.customer_id, Case.subject == row["subject"]
        )
        if session.scalar(found.limit(1)) is None:
            _add(session, row, owner=owner, agent=agent, manager=manager, team=team)
            added += 1
    return Added([email for email, _, _ in missing], added, len(data["cases"]) - added)


def is_running_elsewhere(session: Session) -> bool:
    """Whether another run holds the lock. If not, this session has it until it ends."""
    key = func.hashtextextended("sample_cases", 0)
    return not session.scalar(select(func.pg_try_advisory_xact_lock(key)))


def _refuse_strangers(session: Session, customers: list[dict[str, str]]) -> None:
    """Accounts and customers with our names must be ours. They are never changed."""
    expected = [(email, role) for email, _, role in (AGENT, MANAGER)]
    expected += [(row["email"], RoleName.CUSTOMER) for row in customers]
    for email, role in expected:
        user = user_repository.get_by_email(session, email)
        if user and (user.role_names != {role} or not user.is_active):
            raise SampleCasesError(f"{email} is already used by another or a blocked account")
    for row in customers:
        customer = session.scalar(select(Customer).where(Customer.email == row["email"]))
        by_id = customer_repository.get_by_id(session, UUID(row["id"]))
        login = user_repository.get_by_email(session, row["email"])
        if customer is not by_id or (
            by_id and by_id.user_id and (login is None or by_id.user_id != login.id)
        ):
            raise SampleCasesError(f"{row['email']} already belongs to another customer")


def _owner(session: Session, administrator: User, row: dict[str, str]) -> CallerContext:
    """The customer, with a login that nobody can use: its password is thrown away."""
    customer_id = UUID(row["id"])
    if customer_repository.get_by_id(session, customer_id) is None:
        session.add(Customer(id=customer_id, name=row["name"], email=row["email"], is_sample=True))
        session.flush()
    user = user_repository.get_by_email(session, row["email"]) or create_user(
        session,
        administrator,
        email=row["email"],
        full_name=row["name"],
        password=secrets.token_urlsafe(32),
        role=RoleName.CUSTOMER,
        customer_id=customer_id,
    )
    return build_caller_context(session, user)


def _add(
    session: Session,
    row: dict[str, Any],
    *,
    owner: CallerContext,
    agent: CallerContext,
    manager: CallerContext,
    team: SupportTeam,
) -> None:
    case = cases.create_case(
        session,
        owner,
        subject=row["subject"],
        description=row["description"],
        category=CaseCategory(row["category"]),
    )
    priority = CasePriority(row["priority"])
    if priority is not case.priority:
        case_edits.edit_case(session, manager, case.id, version=case.version, priority=priority)
    if row["queue"] != "none":
        case_assignment.assign_case(
            session,
            manager,
            case.id,
            version=case.version,
            team_id=team.id,
            assignee_id=agent.user_id if row["queue"] == "agent" else None,
        )
    for step, *rest in row["steps"]:
        text = rest[0] if rest else ""
        match step:
            case "customer" | "reply":
                writer = owner if step == "customer" else agent
                case_notes.add_reply(session, writer, case.id, body=text)
            case "note" | "manager_note":
                writer = agent if step == "note" else manager
                case_notes.add_internal_note(session, writer, case.id, body=text)
            case "status" | "resolve":
                case_lifecycle.change_status(
                    session,
                    agent,
                    case.id,
                    version=case.version,
                    status=CaseStatus.RESOLVED if step == "resolve" else CaseStatus(text),
                    resolution_summary=text if step == "resolve" else None,
                )
            case "escalate":
                case_lifecycle.escalate_case(
                    session, agent, case.id, version=case.version, reason=text
                )
            case "close":
                case_lifecycle.confirm_closure(session, owner, case.id, version=case.version)
            case _:
                raise ValueError(f"unknown step {step}")
