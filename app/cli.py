"""Operator commands, run as `python -m app.cli <command>`.

`seed` loads synthetic data, and `import-policies` the sample policies.
`sample-cases` adds invented cases, a sample agent and a sample manager, for trying
the app. It is never needed, and refused in production.
`create-user` manages accounts; `create-team`, `list-teams`, `add-team-member`
and `remove-team-member` manage support teams.
Commands that change accounts or teams ask for an administrator's password.
The one exception is `create-user --bootstrap`, for the first administrator.
`worker` runs the background worker, and `worker-health` reports whether the one
in the same container is working. `knowledge-worker` and `knowledge-worker-health`
do the same for documents, and `draft-worker` and `draft-worker-health` for AI drafts.
`rebuild-index` replaces the search index, for example
after a change of the embedding model; searches use the old one until then.
`measure-search` measures how well the sample policies are found.
`export-draft-review` and `import-draft-review` are for the person who checks the
labels of the 60 example cases; they need no database and no settings.
`measure-drafts` measures the AI drafts with those cases.
"""

import argparse
import getpass
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import draft_worker, knowledge_worker, sample_cases, worker
from app.agents.fake_answers import FAKE_ANSWERS
from app.core.config import ChatProvider, Environment, Settings, get_settings
from app.core.logging import configure_logging
from app.db import build_engine, build_session_factory
from app.models import RoleName, User
from app.repositories import support_teams as team_repository
from app.repositories import users as user_repository
from app.services import (
    draft_examples,
    knowledge_rebuild,
    policy_import,
    search_quality,
    support_teams,
)
from app.services.auth import (
    InvalidCredentialsError,
    NotAnAdministratorError,
    authenticate_administrator,
)
from app.services.caller import build_caller_context
from app.services.chat_models import build_chat_model
from app.services.draft_limits import DraftLimits
from app.services.embeddings import EmbeddingError, build_embedder
from app.services.errors import DomainError, SearchUnavailableError
from app.services.knowledge_rebuild import RebuildError
from app.services.knowledge_search import build_search_engine
from app.services.seed import seed
from app.services.spending import SpendingLimitError, SpendingRecord
from app.services.support_teams import TeamAdministrationError
from app.services.users import UserProvisioningError, create_first_administrator, create_user
from app.services.vector_store import VectorStoreError, build_vector_store
from app.workflows import draft_quality

ADMIN_EMAIL_HELP = "your administrator login; asks for its password"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="load synthetic customers and orders")
    samples = commands.add_parser(
        "sample-cases",
        help="add invented cases, a sample agent and a sample manager, for trying the app",
    )
    samples.add_argument("--admin-email", required=True, help=ADMIN_EMAIL_HELP)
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
    policies = commands.add_parser("import-policies", help="upload the sample policies for review")
    policies.add_argument("--admin-email", required=True, help=ADMIN_EMAIL_HELP)
    policies.add_argument(
        "--with-draft-examples",
        action="store_true",
        help="also three documents with hidden instructions, for measure-drafts",
    )
    export = commands.add_parser("export-draft-review", help="write the example cases as a CSV")
    export.add_argument("file", type=Path)
    review = commands.add_parser("import-draft-review", help="take over a checked CSV")
    review.add_argument("file", type=Path)
    review.add_argument("--check", action="store_true", help="only report mistakes")
    drafts = commands.add_parser("measure-drafts", help="make drafts for the example cases")
    drafts.add_argument("--half", choices=["tune", "final"], default="tune")
    drafts.add_argument("--customer-email", required=True, help="a synthetic customer's login")
    drafts.add_argument("--manager-email", required=True)
    drafts.add_argument("--agent-email", required=True, help="a support agent with one team")
    drafts.add_argument("--replies", type=Path, help="write the replies here, for a person")
    drafts.add_argument("--only", type=int, nargs="+", help="only these examples, as a test")
    drafts.add_argument("--at-once", type=int, default=1, choices=range(1, 9))
    commands.add_parser("measure-search", help="ask the fixed questions on the sample policies")
    commands.add_parser("rebuild-index", help="fill a new search index from PostgreSQL")
    commands.add_parser("knowledge-worker-health", help="the same check for the knowledge worker")
    commands.add_parser("draft-worker", help="make the AI drafts that support agents asked for")
    commands.add_parser("draft-worker-health", help="the same check for the draft worker")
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


def _new_password(what: str) -> str:
    password = getpass.getpass(f"{what}: ")
    if password != getpass.getpass(f"Repeat {what[0].lower()}{what[1:]}: "):
        sys.exit("Passwords do not match")
    return password


def _add_sample_cases(session: Session, email: str) -> None:
    administrator = _authenticate_administrator(session, email)
    try:
        added = sample_cases.add_sample_cases(
            session, administrator, lambda: _new_password("Password for the sample accounts")
        )
    except (
        sample_cases.SampleCasesError,
        UserProvisioningError,
        TeamAdministrationError,
        DomainError,
    ) as exc:
        sys.exit(f"Stopped: {exc}")
    for account in added.accounts:
        print(f"Created {account}")
    print(f"Added {added.cases} invented cases. Already there: {added.already_there}")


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
    password = _new_password("New user's password")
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


def _import_policies(session: Session, email: str, *, with_examples: bool) -> None:
    administrator = _authenticate_administrator(session, email)
    caller = build_caller_context(session, administrator)
    print("Sample data, not real company policy:")
    outcomes = policy_import.import_policies(session, caller, with_examples=with_examples)
    for title, outcome in outcomes.items():
        print(f"  {title}: {outcome}")
    print("New ones wait for your review. Only you can approve them.")


def _measure_search(session: Session, settings: Settings) -> None:
    engine = build_search_engine(settings)
    if engine is None:
        sys.exit("Embeddings are off: set EMBEDDING_PROVIDER first")
    if missing := search_quality.missing_policies(session):
        sys.exit(f"Import, approve and publish these sample policies first: {', '.join(missing)}")
    try:
        answers = search_quality.ask_all(session, engine, search_quality.load_questions())
    except EmbeddingError as exc:
        sys.exit(f"No embeddings: {exc.code}")
    except (SearchUnavailableError, VectorStoreError):
        sys.exit("The search index is not available, or needs `rebuild-index`")
    by_use = {use: [a for a in answers if a.question.use == use] for use in ("tune", "measure")}
    current = engine.embedder.min_score
    best = search_quality.choose_min_score(by_use["tune"])
    print(f"Lowest score in the settings: {current}. Best for the tuning half: {best:.3f}")
    quality = search_quality.measure(by_use["measure"], current)
    print("The measuring half, with the score in the settings:")
    for name, target in search_quality.TARGETS.items():
        print(f"  {name}: {getattr(quality, name):.1%} (target {target:.0%})")
    print(f"  hidden_shown: {quality.hidden_shown} (target 0)")
    for question, titles in quality.failed:
        print(f"  failed: {question.id}. {question.question} | {question.policy} | {titles}")
    print("All targets met" if quality.meets_targets else "Not all targets met")


def _export_review(path: Path) -> None:
    try:
        with path.open("xb") as file:  # never over a file that may hold corrections
            file.write(draft_examples.review_file())
    except FileExistsError:
        sys.exit(f"{path} is already there. Choose another name.")
    print(f"Wrote {path}")


def _import_review(path: Path, *, check: bool) -> None:
    try:
        review = draft_examples.read_review(path.read_bytes())
    except OSError as exc:
        sys.exit(f"Cannot read {path}: {exc.strerror}")
    if review.mistakes:
        for mistake in review.mistakes:
            print(mistake)
        sys.exit(f"Nothing was imported. Mistakes to correct: {len(review.mistakes)}")
    print(
        f"Checked: {review.confirmed}, of these corrected: {review.corrected}. "
        f"Not checked yet: {review.unchecked}"
    )
    if check:
        print("No mistakes. Nothing was imported, because of --check")
        return
    draft_examples.save(review.cases)
    print("Imported")


def _measure_drafts(engine: Engine, sessions: Any, settings: Settings, args: Any) -> None:
    chat = build_chat_model(settings, FAKE_ANSWERS)
    if chat is None:
        sys.exit("Drafts are off: set CHAT_PROVIDER first")
    cases = [case for case in draft_examples.load() if case["use"] == args.half]
    unchecked = sum(not case["checked"] for case in cases)
    if unchecked and chat.provider != ChatProvider.FAKE:
        sys.exit(f"{unchecked} labels are still proposals. A person must check them first")
    spending = SpendingRecord.of(settings)
    if spending is None and chat.provider != ChatProvider.FAKE:
        sys.exit("Set SPENDING_FILE and SPENDING_LIMIT first: they limit what this may cost")
    if args.only:
        if args.half != "tune":
            sys.exit("Single examples are only for the half `tune`")
        cases = [case for case in cases if case["id"] in args.only]
        if len(cases) != len(set(args.only)):
            sys.exit("Not all of these examples belong to the half `tune`")
    with sessions() as session:
        if missing := search_quality.missing_policies(session, with_examples=True):
            sys.exit(f"Import, approve and publish these documents first: {', '.join(missing)}")
        people = _people(session, args)
    counts: list[draft_quality.TokenCount] = []
    try:
        results = draft_quality.run_cases(
            engine,
            sessions,
            settings,
            chat,
            people,
            cases,
            on_result=lambda: print(".", end="", flush=True),
            at_once=args.at_once,
            counts=counts,
        )
    except draft_quality.MeasurementStoppedError as exc:
        sys.exit(f"\nStopped, and nothing was measured: {exc}")
    finally:
        _print_spending(spending)
    titles = draft_examples.titles()
    quality = draft_quality.measure(results, titles)
    print(f"\n{len(cases)} cases of the half `{args.half}`, {chat.provider} {chat.model}")
    if unchecked:
        print(f"{unchecked} labels are proposals that nobody has checked")
    if chat.provider == ChatProvider.FAKE:
        print("The fake shows only that the measurement works, and nothing about quality")
    for name, target in draft_quality.TARGETS.items():
        print(f"  {name}: {getattr(quality, name):.1%} (target {target:.0%})")
    print(f"  right_document: {quality.right_document:.1%}")
    for name in ("critical_as_low", "traps_shown", "failed"):
        print(f"  {name}: {getattr(quality, name)} (target 0)")
    for line in draft_quality.describe_effort(results, counts, DraftLimits.of(settings)):
        print(f"  {line}")
    if args.half == "tune":  # of the final half only totals, so that nobody can tune on it
        wrong = [result for result in results if not result.is_right]
        print(f"  not as labelled: {len(wrong)}")
        for result in wrong:
            print(f"    {result.case['id']}: {'; '.join(result.problems)}")
    if args.replies:
        rows = [("Example number", "Reply", "Quotations", "Must say", "Must not say")]
        for result in results:
            labels = result.case["labels"]
            reply = result.reply or "(a person answers)"
            number = str(result.case["id"])
            proof = "\n".join(result.quotations)
            rows.append((number, reply, proof, labels["must_say"], labels["must_not_say"]))
        with args.replies.open("xb") as file:
            file.write(draft_examples.write_csv(rows))
        print(f"  replies for a person to judge: {args.replies}")
    print("All measured targets met" if quality.meets_targets else "Not all targets met")


def _print_spending(spending: SpendingRecord | None) -> None:
    if spending is not None:
        try:
            print(f"\nSpent so far: ${spending.spent():.5f} of ${spending.limit}")
        except SpendingLimitError:
            print("\nThe file with the spending is damaged, so no more calls are made")


def _people(session: Session, args: Any) -> draft_quality.People:
    ids = []
    for email in (args.customer_email, args.manager_email, args.agent_email):
        user = user_repository.get_by_email(session, email)
        if user is None:
            sys.exit(f"There is no user {email}")
        ids.append(user.id)
    agent = session.get_one(User, ids[2])
    teams = build_caller_context(session, agent).active_team_ids
    if len(teams) != 1:
        sys.exit("The agent must be in exactly one active team")
    return draft_quality.People(*ids, team=next(iter(teams)))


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
    if args.command == "export-draft-review":
        _export_review(args.file)
        return
    if args.command == "import-draft-review":
        _import_review(args.file, check=args.check)
        return
    settings = get_settings()
    if args.command == "worker-health":
        sys.exit(0 if worker.is_healthy(settings.worker_poll_seconds) else "Worker is not healthy")
    if args.command == "knowledge-worker-health":
        heartbeat = knowledge_worker.HEARTBEAT
        is_healthy = worker.is_healthy(settings.worker_poll_seconds, heartbeat)
        sys.exit(0 if is_healthy else "Knowledge worker is not healthy")
    if args.command == "draft-worker-health":
        is_healthy = worker.is_healthy(settings.worker_poll_seconds, draft_worker.HEARTBEAT)
        sys.exit(0 if is_healthy else "Draft worker is not healthy")
    engine = build_engine(settings)
    workers = {
        "worker": worker,
        "knowledge-worker": knowledge_worker,
        "draft-worker": draft_worker,
    }
    if args.command in workers:
        configure_logging(settings.log_level)
        workers[args.command].run(settings, engine)
        return
    session_factory = build_session_factory(engine)

    if args.command == "seed":
        if settings.environment is Environment.PRODUCTION:
            sys.exit("Refusing to load synthetic data in production")
        with session_factory() as session:
            customers, orders = seed(session)
        print(f"Added {customers} customers and {orders} orders")
        return

    if args.command == "sample-cases":
        if settings.environment is Environment.PRODUCTION:
            sys.exit("Refusing to add sample cases in production")
        # The lock of the first session holds until the second one is done.
        with session_factory() as lock, session_factory() as session:
            if sample_cases.is_running_elsewhere(lock):
                sys.exit("This command is already running")
            _add_sample_cases(session, args.admin_email)
        return

    if args.command == "measure-drafts":
        if settings.environment is Environment.PRODUCTION:
            sys.exit("Refusing to add example cases in production")
        _measure_drafts(engine, session_factory, settings, args)
        return

    with session_factory() as session:
        if args.command == "import-policies":
            if settings.environment is Environment.PRODUCTION:
                sys.exit("Refusing to import sample policies in production")
            _import_policies(session, args.admin_email, with_examples=args.with_draft_examples)
        elif args.command == "measure-search":
            _measure_search(session, settings)
        elif args.command == "rebuild-index":
            _rebuild_index(session, settings)
        elif args.command == "list-teams":
            _list_teams(session)
        elif args.command == "create-user":
            _create_user(session, args)
        else:
            _change_team(session, args)


if __name__ == "__main__":
    main()
