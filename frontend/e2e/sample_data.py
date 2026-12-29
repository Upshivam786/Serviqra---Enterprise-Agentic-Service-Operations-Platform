"""Accounts and cases for the browser tests. Only for an empty database that is thrown away.

docker compose exec -T -e E2E_PASSWORD api python - < frontend/e2e/sample_data.py
"""

import os
import sys

from sqlalchemy import select

from app.core.config import Environment, get_settings
from app.db import build_engine, build_session_factory
from app.models import CaseCategory, CaseStatus, Customer, RoleName, SupportTeam, User
from app.services import case_assignment, case_lifecycle, cases, support_teams
from app.services.caller import build_caller_context
from app.services.seed import seed
from app.services.users import create_first_administrator, create_user

PEOPLE = {
    "agent": ("Asha Agent", RoleName.SUPPORT_AGENT),
    "colleague": ("Carl Colleague", RoleName.SUPPORT_AGENT),
    "newcomer": ("Nina Newcomer", RoleName.SUPPORT_AGENT),
    "manager": ("Mara Manager", RoleName.MANAGER),
    "auditor": ("Aron Auditor", RoleName.AUDITOR),
}
MARKUP = '<img src=x onerror="document.title=1"> <b>Kettle</b> https://example.com/kettle'


def main() -> None:
    settings = get_settings()
    if settings.environment is Environment.PRODUCTION:
        sys.exit("Never in production.")
    password = os.environ["E2E_PASSWORD"]
    with build_session_factory(build_engine(settings))() as session:
        if session.scalar(select(User.id).limit(1)):
            sys.exit("This database is in use. Take an empty one.")
        seed(session)
        admin = create_first_administrator(
            session, email="admin@example.com", full_name="Ada Admin", password=password
        )
        owner = session.scalars(select(Customer).order_by(Customer.email)).first()
        users = {
            name: create_user(
                session,
                admin,
                email=f"{name}@example.com",
                full_name=full_name,
                password=password,
                role=role,
            )
            for name, (full_name, role) in PEOPLE.items()
        }
        users["customer"] = create_user(
            session,
            admin,
            email="customer@example.com",
            full_name="Cleo Customer",
            password=password,
            role=RoleName.CUSTOMER,
            customer_id=owner.id,
        )
        for team, email in (("Returns", "agent@example.com"), ("Billing", "colleague@example.com")):
            support_teams.create_team(session, admin, name=team)
            support_teams.add_member(session, admin, team_name=team, email=email)
        teams = {team.name: team.id for team in session.scalars(select(SupportTeam))}
        callers = {name: build_caller_context(session, user) for name, user in users.items()}

        def case(subject, team=None, agent=None, status=None):
            new = cases.create_case(
                session,
                callers["customer"],
                subject=subject,
                description="Sample text",
                category=CaseCategory.REFUNDS_RETURNS,
                order_id=None,
            )
            if team:
                new = case_assignment.assign_case(
                    session,
                    callers["manager"],
                    new.id,
                    version=new.version,
                    team_id=teams[team],
                    assignee_id=users[agent].id if agent else None,
                )
            if status:
                case_lifecycle.change_status(
                    session, callers["manager"], new.id, version=new.version, status=status
                )

        # More than one page of 50 for the agent.
        for n in range(1, 53):
            case(f"Sample return {n}", "Returns", "agent")
        case("Nobody has triaged this")
        case("Billing, taken by a colleague", "Billing", "colleague")
        case("Billing, waiting for anyone", "Billing")
        case("Returns, waiting for anyone", "Returns")
        case("Late parcel", "Returns", "agent", CaseStatus.IN_PROGRESS)
        case(MARKUP, "Returns", "agent", CaseStatus.IN_PROGRESS)
    print("Sample accounts and 58 cases are ready.")


main()
