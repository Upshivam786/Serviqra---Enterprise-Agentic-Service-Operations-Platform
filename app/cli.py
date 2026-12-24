"""Operator commands, run as `python -m app.cli <command>`.

`seed` loads synthetic data. `create-user` manages accounts; `create-team`,
`list-teams`, `add-team-member` and `remove-team-member` manage support teams.
Commands that change accounts or teams ask for an administrator's password.
The one exception is `create-user --bootstrap`, for the first administrator.
`worker` runs the background worker, and `worker-health` reports whether the one
in the same container is working. `knowledge-worker` and `knowledge-worker-health`
do the same for documents. `rebuild-index` replaces the search index, for example
after a change of the embedding model; searches use the old one until then.
"""

import argparse
import getpass
import sys
from uuid import UUID

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app import knowledge_worker, worker
from app.core.config import Environment, Settings, get_settings
from app.core.logging import configure_logging
from app.db import build_engine, build_session_factory
from app.models import RoleName, User
from app.repositories import support_teams as team_repository
from app.services import knowledge_rebuild, support_teams
from app.services.auth import (
    InvalidCredentialsError,
    NotAnAdministratorError,
    authenticate_administrator,
)
from app.services.embeddings import build_embedder
from app.services.knowledge_rebuild import RebuildError
from app.services.seed import seed
from app.services.support_teams import TeamAdministrationError
from app.services.users import UserProvisioningError, create_first_administrator, create_user
from app.services.vector_store import build_vector_store

ADMIN_EMAIL_HELP = "your administrator login; asks for its password"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="load synthetic customers and orders")
    create = commands.add_parser("create-user", help="create a user; asks for the password")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--role", required=True, choices=[role.value for role in RoleName])
    create.add_argument("--customer-id", type=UUID, help="required for the customer role")
    authority = create.add_mutually_exclusive_group(required=True)
    authority.add_argument("--admin-email", help=ADMIN_EMAIL_HELP)
    authority.add_argument(
        "--bootstrap",
        action="store_true",
        help="create the first administrator; refused once one exists",
    )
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
        command.add_argument("--admin-email", required=True, help=ADMIN_EMAIL_HELP)
    commands.add_parser("worker", help="run the background worker until it is stopped")
    commands.add_parser("worker-health", help="fail unless this container's worker is healthy")
    commands.add_parser("knowledge-worker", help="read documents and make them searchable")
    commands.add_parser("rebuild-index", help="fill a new search index from PostgreSQL")
    commands.add_parser("knowledge-worker-health", help="the same check for the knowledge worker")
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


def _authenticate_administrator(session: Session, email: str) -> User:
    password = getpass.getpass("Administrator password: ")
    try:
        return authenticate_administrator(session, email, password)
    except InvalidCredentialsError:
        sys.exit("Incorrect administrator email or password")
    except NotAnAdministratorError:
        sys.exit("Only an administrator can do this")


def _change_team(session: Session, args: argparse.Namespace) -> None:
    administrator = _authenticate_administrator(session, args.admin_email)
    try:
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
    except TeamAdministrationError as exc:
        sys.exit(str(exc))


def _create_user(session: Session, args: argparse.Namespace) -> None:
    role = RoleName(args.role)
    if args.bootstrap and (role is not RoleName.ADMINISTRATOR or args.customer_id):
        sys.exit("--bootstrap can only create an administrator")
    try:
        email = TypeAdapter(EmailStr).validate_python(args.email)
    except ValidationError:
        sys.exit("Invalid email address")
    administrator = (
        None if args.bootstrap else _authenticate_administrator(session, args.admin_email)
    )
    password = getpass.getpass("New user's password: ")
    if password != getpass.getpass("Repeat new user's password: "):
        sys.exit("Passwords do not match")
    try:
        if administrator is None:
            user = create_first_administrator(
                session, email=email, full_name=args.name, password=password
            )
        else:
            user = create_user(
                session,
                administrator,
                email=email,
                full_name=args.name,
                password=password,
                role=role,
                customer_id=args.customer_id,
            )
    except UserProvisioningError as exc:
        sys.exit(str(exc))
    print(f"Created user {user.id}")


def _rebuild_index(session: Session, settings: Settings) -> None:
    embedder = build_embedder(settings)
    if embedder is None:
        sys.exit("Embeddings are off: set EMBEDDING_PROVIDER first")
    try:
        count = knowledge_rebuild.rebuild(session, embedder, build_vector_store(settings))
    except RebuildError as exc:
        sys.exit(
            f"The rebuild stopped: {exc.code}. The old index is still in use. "
            "Run this again to go on."
        )
    print(f"The new index is in use and holds {count} documents")


def main() -> None:
    args = _parse_args()
    settings = get_settings()
    if args.command == "worker-health":
        sys.exit(0 if worker.is_healthy(settings.worker_poll_seconds) else "Worker is not healthy")
    if args.command == "knowledge-worker-health":
        heartbeat = knowledge_worker.HEARTBEAT
        is_healthy = worker.is_healthy(settings.worker_poll_seconds, heartbeat)
        sys.exit(0 if is_healthy else "Knowledge worker is not healthy")
    engine = build_engine(settings)
    if args.command in ("worker", "knowledge-worker"):
        configure_logging(settings.log_level)
        (worker if args.command == "worker" else knowledge_worker).run(settings, engine)
        return
    session_factory = build_session_factory(engine)

    if args.command == "seed":
        if settings.environment is Environment.PRODUCTION:
            sys.exit("Refusing to load synthetic data in production")
        with session_factory() as session:
            customers, orders = seed(session)
        print(f"Added {customers} customers and {orders} orders")
        return

    with session_factory() as session:
        if args.command == "rebuild-index":
            _rebuild_index(session, settings)
        elif args.command == "list-teams":
            _list_teams(session)
        elif args.command == "create-user":
            _create_user(session, args)
        else:
            _change_team(session, args)


if __name__ == "__main__":
    main()
