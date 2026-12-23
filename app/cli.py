"""Operator commands, run as `python -m app.cli <command>`.

`seed` and `create-user` set up data and accounts. `create-team`, `list-teams`,
`add-team-member` and `remove-team-member` manage support teams; those that
change something ask for an administrator's password.
"""

import argparse
import getpass
import sys
from uuid import UUID

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.core.config import Environment, get_settings
from app.db import build_engine, build_session_factory
from app.models import RoleName
from app.repositories import support_teams as team_repository
from app.services import support_teams
from app.services.auth import InvalidCredentialsError
from app.services.seed import seed
from app.services.support_teams import TeamAdministrationError
from app.services.users import UserProvisioningError, create_user


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="load synthetic customers and orders")
    create = commands.add_parser("create-user", help="create a user; prompts for the password")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--role", required=True, choices=[role.value for role in RoleName])
    create.add_argument("--customer-id", type=UUID, help="required for the customer role")
    commands.add_parser("list-teams", help="list support teams and their members")
    create_team = commands.add_parser("create-team", help="create a support team")
    create_team.add_argument("--name", required=True)
    create_team.add_argument("--description")
    add_member = commands.add_parser("add-team-member", help="add a support agent to a team")
    remove_member = commands.add_parser("remove-team-member", help="remove a member from a team")
    for command in (add_member, remove_member):
        command.add_argument("--team", required=True, help="team name")
        command.add_argument("--email", required=True, help="the member's email")
    for command in (create_team, add_member, remove_member):
        command.add_argument(
            "--admin-email",
            required=True,
            help="your administrator login; asks for its password",
        )
    return parser.parse_args()


def _list_teams(session: Session) -> None:
    previous = None
    for team, member in team_repository.list_with_members(session):
        if team is not previous:
            print(f"{team.name} ({'active' if team.is_active else 'inactive'}) {team.id}")
            previous = team
        if member is not None:
            suffix = "" if member.is_active else " (inactive)"
            print(f"  {member.email}{suffix} {member.id}")
    if previous is None:
        print("No support teams")


def _change_team(session: Session, args: argparse.Namespace) -> None:
    password = getpass.getpass("Administrator password: ")
    try:
        administrator = support_teams.authenticate_administrator(
            session, args.admin_email, password
        )
        if args.command == "create-team":
            team = support_teams.create_team(
                session, administrator, name=args.name, description=args.description
            )
            print(f"Created team {team.id}")
        elif args.command == "add-team-member":
            user = support_teams.add_member(
                session, administrator, team_name=args.team, email=args.email
            )
            print(f"Added user {user.id}")
        else:
            user = support_teams.remove_member(
                session, administrator, team_name=args.team, email=args.email
            )
            print(f"Removed user {user.id}")
    except InvalidCredentialsError:
        sys.exit("Incorrect administrator email or password")
    except TeamAdministrationError as exc:
        sys.exit(str(exc))


def main() -> None:
    args = _parse_args()
    settings = get_settings()
    session_factory = build_session_factory(build_engine(settings))

    if args.command == "seed":
        if settings.environment is Environment.PRODUCTION:
            sys.exit("Refusing to load synthetic data in production")
        with session_factory() as session:
            customers, orders = seed(session)
        print(f"Added {customers} customers and {orders} orders")
        return

    if args.command == "list-teams":
        with session_factory() as session:
            _list_teams(session)
        return

    if args.command in ("create-team", "add-team-member", "remove-team-member"):
        with session_factory() as session:
            _change_team(session, args)
        return

    try:
        email = TypeAdapter(EmailStr).validate_python(args.email)
    except ValidationError:
        sys.exit("Invalid email address")
    password = getpass.getpass("Password: ")
    if password != getpass.getpass("Repeat password: "):
        sys.exit("Passwords do not match")
    with session_factory() as session:
        try:
            user = create_user(
                session,
                email=email,
                full_name=args.name,
                password=password,
                role=RoleName(args.role),
                customer_id=args.customer_id,
            )
        except UserProvisioningError as exc:
            sys.exit(str(exc))
    print(f"Created user {user.id}")


if __name__ == "__main__":
    main()
