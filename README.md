# Serviqra---Enterprise-Agentic-Service-Operations-Platform
An enterprise-grade multi-agent AI platform using langGraph for intelligent case management, customer support automation, RAG-powered knowledge retrieval, and human-approved business workflows.

Requirements: [docs/requirements/SRS.md](docs/requirements/SRS.md). **Status:** Phase 2, case management, is built; approvals come next.

- **Working:** login and roles, reading orders (support agents only through their assigned cases), looking up teams and assignable agents, and creating, listing, viewing, assigning, claiming, escalating, resolving, closing and reopening cases, changing their category and priority, and adding replies and internal notes through the API, and managing support teams through the CLI.
- **Not built yet:** approvals, agents, RAG and the frontend screens.

[SRS section 11](docs/requirements/SRS.md#11-implementation-status) lists the status of each requirement, and the [roadmap](docs/ROADMAP.md) what comes next.

## Run with Docker

Needs Docker with Compose.

```bash
cp .env.example .env        # then replace every "replace-me" value
docker compose up --build -d --wait api
curl http://localhost:8000/health
```

This starts PostgreSQL, applies migrations, then starts the API. Outside production, API docs are at <http://localhost:8000/docs>.

No accounts exist by default. Load the synthetic data, then create the first administrator with `--bootstrap`, which works only while no administrator exists. Every later account needs an administrator's password:

```bash
docker compose exec api python -m app.cli seed
docker compose exec api python -m app.cli create-user --email admin@example.com --name "Test Administrator" --role administrator --bootstrap
docker compose exec api python -m app.cli create-user --email manager@example.com --name "Test Manager" --role manager --admin-email admin@example.com
# Customer logins are linked to a customer ID from data/customers.json:
docker compose exec api python -m app.cli create-user --email login1@example.com --name "Customer 1" --role customer --customer-id <uuid> --admin-email admin@example.com
```

Cases are assigned to support teams. Changing a team also needs an administrator's password. Members must be support agents (`create-user --role support_agent`):

```bash
docker compose exec api python -m app.cli create-team --name Deliveries --admin-email admin@example.com
docker compose exec api python -m app.cli add-team-member --team Deliveries --email agent@example.com --admin-email admin@example.com
docker compose exec api python -m app.cli remove-team-member --team Deliveries --email agent@example.com --admin-email admin@example.com
docker compose exec api python -m app.cli list-teams
```

## Develop locally

Needs Python 3.12 and Node 22.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock
docker compose up -d --wait postgres
alembic upgrade head
uvicorn app.main:create_app --factory --reload
```

The frontend runs separately: see [frontend/README.md](frontend/README.md).

Downgrading below migration 0003 loses case history: revision 0002 keeps only each case's current resolution summary, so escalation and reopening reasons and earlier summaries are destroyed. The downgrade reports how many would be lost and refuses unless you accept it with `alembic -x allow_history_loss=true downgrade 0002`.

`requirements*.txt` hold the supported ranges and `requirements*.lock` the exact versions. After editing a `.txt` file, regenerate both with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile requirements.txt --python-version 3.12 --generate-hashes -o requirements.lock
uv pip compile requirements-dev.txt --python-version 3.12 --generate-hashes -o requirements-dev.lock
```

## Test

Tests use their own in-memory database on port 5435 and never read `.env`.

```bash
docker compose -f docker-compose.test.yml up -d --wait
pytest
ruff check . && ruff format --check .
docker compose -f docker-compose.test.yml down
```

## Structure

| Path | Responsibility |
|---|---|
| `app/api` | HTTP routes only |
| `app/services` | Business rules and transactions |
| `app/repositories` | Database queries |
| `app/models`, `app/schemas` | Database tables; API request and response shapes |
| `app/security` | Password hashing, tokens, authentication and role checks |
| `app/core`, `app/db.py` | Configuration, logging, database sessions |
| `migrations` | Alembic migrations |
| `frontend` | React application |

Primary keys are random UUIDs; readable references such as `ORD-1001` are separate unique columns. Timestamps are stored in UTC.
