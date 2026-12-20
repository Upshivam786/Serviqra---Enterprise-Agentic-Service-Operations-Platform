"""Operator commands: `python -m app.cli seed` and `python -m app.cli create-user`."""

import argparse
import getpass
import sys
from uuid import UUID

from pydantic import EmailStr, TypeAdapter, ValidationError

from app.core.config import Environment, get_settings
from app.db import build_engine, build_session_factory
from app.models import RoleName
from app.services.seed import seed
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
    return parser.parse_args()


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
