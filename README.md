# Serviqra---Enterprise-Agentic-Service-Operations-Platform
An enterprise-grade multi-agent AI platform using langGraph for intelligent case management, customer support automation, RAG-powered knowledge retrieval, and human-approved business workflows.

Requirements: [docs/requirements/SRS.md](docs/requirements/SRS.md). **Status:** Phase 2, case management, is built. Phase 3, approvals and business tools, is built too: refunds are proposed, approved or rejected, and run with a simulated payment provider, a background worker handles deadlines, retries and recovery, and a tool layer is ready for the later AI agents. Phase 4, knowledge retrieval, is built for sample data: administrators upload, review and approve documents, and everyone finds only what they may read.

- **Working:** login and roles, reading orders (support agents only through their assigned cases), looking up teams and assignable agents, and creating, listing, viewing, assigning, claiming, escalating, resolving, closing and reopening cases, changing their category and priority, and adding replies and internal notes through the API, proposing refunds, listing, viewing, cancelling, approving and rejecting those requests, and running approved ones with a simulated provider, managing support teams through the CLI, and managing and searching the documents of the knowledge search.
- **Being built:** Phase 5, AI drafts. A worker suggests a category, a priority, a summary and a reply with sources. The assigned agent decides; nothing is sent without them. So far only with a fake model: real ones have not been measured yet.
- **Web app, first version:** staff sign in, find and read their cases, take one, write replies and internal notes, and work with AI drafts. The owner has tried part of it once; no agent has tested it yet.
- **Built, switched off:** Phase 6, an AI that asks a manager for a refund and drafts the result. It works only with a fake model and for synthetic customers. Its quality with a real model is not measured yet.
- **Not built yet:** the memory of the AI, and the screens for customers, approvals and administration.

[SRS section 11](docs/requirements/SRS.md#11-implementation-status) lists the status of each requirement, and the [roadmap](docs/ROADMAP.md) what comes next.

## Run with Docker

Needs Docker with Compose.

```bash
cp .env.example .env        # then replace every "replace-me" value
docker compose up --build -d --wait
```

Then open <http://localhost:8000>. This starts PostgreSQL and Qdrant, applies migrations, then starts the API with the web app, and the three workers. An `.env` from before Phase 4 needs a `QDRANT_API_KEY`: without one, no Compose command runs. Outside production, API docs are at <http://localhost:8000/docs>.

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

### Web app

For staff, at <http://localhost:8000>. The API serves it from the same container and address, so nothing else has to run. It has the sign-in, the case list, and the case page, where agents take a case, write replies and internal notes, and work with AI drafts. It needs an account of a support agent, manager, administrator or auditor.

To try it with invented cases, add them once. The command asks for your administrator's password, and then for a new password for the two sample accounts:

```bash
docker compose exec api python -m app.cli sample-cases --admin-email admin@example.com
```

It adds 13 cases in a "Sample team". Sign in as `sample-agent@example.com` or `sample-manager@example.com`. Running it again adds only what is missing, and it is refused in production. Its cases count as synthetic, so an AI draft may send them to the model in `CHAT_PROVIDER`.

To try AI drafts **without any paid model**, start everything with the fake one. What stands before the command counts more than `.env`:

```bash
EMBEDDING_PROVIDER=fake CHAT_PROVIDER=fake docker compose up --build -d --wait
docker compose exec draft-worker printenv EMBEDDING_PROVIDER CHAT_PROVIDER   # must print fake twice
docker compose exec api python -m app.cli import-policies --admin-email admin@example.com
```

The fake model needs one published policy to answer from. Open <http://localhost:8000/docs>, get a token from `POST /api/v1/auth/login` as the administrator, and enter it under "Authorize". `GET /api/v1/documents` shows the `id` of "Return window". Read it with `GET /api/v1/documents/{document_id}/versions/1`, and publish it with `POST .../versions/1/approve`. A few seconds later, open the case "Returning an unused jacket" as the sample agent and ask for a draft. It ends with "Made by fake" and the name of the model. For the other cases the fake model finds no answer and hands over.

Open exactly `http://localhost:8000`, not `127.0.0.1`: the API takes changes from a browser only from the address in `WEB_ORIGIN`. Outside production it also takes them from `http://localhost:8000` and `http://localhost:5173`, so an `.env` from before needs no change. With another `API_PORT`, set `WEB_ORIGIN` to that address, if your `.env` has the line. The session is a cookie that scripts cannot read. It ends after `SESSION_IDLE_MINUTES` without a request, and after `SESSION_MAX_HOURS` in any case. Browsers send it only over HTTPS, or to this computer. Safari refuses it even there, so use Chrome, Edge or Firefox on this computer. With HTTPS it works in Safari's engine too.

The [checklist](docs/testing/web-app-by-hand.md) for a keyboard and a screen reader takes 15 minutes. Nobody has done it yet.

After 5 failed sign-ins for one email from one address, the next try has to wait 1 minute, then 2, 4 and at most 5. An address with 50 failures in an hour waits 1 minute between tries. Behind a proxy, set `FORWARDED_ALLOW_IPS` for Uvicorn to the proxy's address. Otherwise everybody seems to come from one address and shares its limit.

### Refund requests

A support agent proposes a refund on a case assigned to them, or a manager on any case, with `POST /api/v1/cases/{id}/approvals`. The case must be in progress, or escalated for a manager. It then waits for approval. A manager other than the proposer decides:

- `POST /api/v1/approvals/{id}/approve` approves the refund and runs it right away. The answer shows the result: usually `executed`, and the order is then marked refunded.
- `POST /api/v1/approvals/{id}/reject` rejects it, with a note.
- `POST /api/v1/approvals/{id}/cancel` withdraws a pending request, also as its proposer.

After any of these results the case returns to in progress. Refunds are always the full order amount and are **only simulated**: no real payment provider is connected, and no money moves.

If the provider's answer is unknown, for example after a timeout or a crash, the request stays `executing` and the order cannot get another refund request. It is never reported as failed, and the background worker finishes it.

The **background worker** is the `worker` service in Compose, or `python -m app.cli worker`. It:

- marks a pending request as overdue after 24 hours, and expires it after 72, which returns its case to in progress;
- starts an approved refund that a crash kept from starting, or ends it if it no longer holds or is too late;
- repeats a refund with an unknown result after 1, 5, 15 and 60 minutes, always with the same key, so it is never paid twice;
- deletes old data once a day, as described under [Refunds asked for by the AI](#refunds-asked-for-by-the-ai).

After 5 attempts without a clear result the refund **needs attention**: `needs_attention` is true in `GET /api/v1/approvals`, such requests are listed first, and the worker logs an error. The worker then asks the provider every hour whether the refund was made, but does not try to pay again. To allow more attempts, raise `REFUND_MAX_ATTEMPTS`, add a delay to `REFUND_RETRY_DELAYS_SECONDS`, and restart the API and the worker.

Several workers may run at once, for example with `docker compose up -d --scale worker=2 worker`. A worker is unhealthy in `docker compose ps` when it cannot reach the database or stops making progress.

Limits and deadlines are settings, listed with their defaults in [.env.example](.env.example). The application refuses to start if one is invalid. An expired request can no longer be approved or rejected, even if the worker is not running.

### Documents

Administrators manage the documents that the knowledge search will use. **Only sample documents are accepted for now:** others are refused with `sample_data_only`, because a way to delete one permanently does not exist yet. To publish anything, choose the embeddings with `EMBEDDING_PROVIDER`: `fake` compares words without understanding them and never uses the network, and `openrouter` uses a [real model](#real-embeddings).

1. `POST /api/v1/documents` creates a document: its title, who may find it (`everyone`, `staff` or chosen `roles`), and `is_sample`, which every answer about it repeats.
2. `POST /api/v1/documents/{id}/versions` takes the file itself as the request body, for example `curl --data-binary @returns.md -H "Content-Type: text/markdown"`. Text, Markdown and PDF work, up to 5 MB and 200 pages. Scans and encrypted files do not.
3. The knowledge worker reads the file. `GET .../versions/{n}` then shows all of its text, for review.
4. `POST .../versions/{n}/approve` publishes it. Only the administrator who uploaded a version can approve it. Any administrator can `discard` one that is not published yet.

5. `PUT .../readers` changes who may find it, and `POST .../remove` hides it for good. Both count from the next search on, even while Qdrant is away.

Publishing a new version replaces the old one. Auditors see the list and the metadata, but no text.

`POST /api/v1/knowledge/search` takes a `question` and returns up to five passages, each with its document, version and section. Everyone finds only what they may read, administrators too. `found` is false when nothing relevant exists. If Qdrant or the embedding provider is away, the answer is 503, never an empty result. One person may search 10 times in a minute and 200 times in a day; after that the answer is 429, and `Retry-After` says how long to wait.

The **knowledge worker** is the `knowledge-worker` service in Compose, or `python -m app.cli knowledge-worker`. If Qdrant or OpenRouter does not answer, it tries again after 30 seconds, then 2, 10 and 30 minutes. After 5 attempts, or at once if trying again cannot help, for example with an invalid key, `needs_attention` is true, and `POST .../versions/{n}/retry` starts again. After each start and then every hour it compares Qdrant with PostgreSQL and repairs any difference, including a lost Qdrant volume.

`python -m app.cli rebuild-index` fills a new index from PostgreSQL and then replaces the old one, which searches use until then. It is needed after changing the embedding model. If it stops, run it again and it goes on.

Qdrant publishes no port and accepts nobody without `QDRANT_API_KEY`.

`python -m app.cli import-policies --admin-email …` uploads the eight policies of [data/policies.json](data/policies.json). They are **sample data, not real company policy**, and wait for review like any other upload. Running it again adds nothing.

#### Real embeddings

With `EMBEDDING_PROVIDER=openrouter`, the text of sample documents and **every search question** go to [OpenRouter](https://openrouter.ai/) and the provider behind it, which costs money. So it is off by default, for sample data only, and refused in production until its data handling is settled. It needs `LLM_API_URL=https://openrouter.ai/api/v1` and `LLM_API_KEY`; without them the application does not start. OpenRouter is asked to use only providers that do not collect data. If there is none, the search fails instead of relaxing that.

The model, its vector size and the lowest accepted score are settings that belong together. After changing any of them, run `docker compose exec api python -m app.cli rebuild-index`. Until then, searches answer 503 after a change of the model or the size, because vectors of two models are never mixed, and use the old score after a change of the score.

`python -m app.cli measure-search` asks 96 fixed questions about the published sample policies, and compares the result with the [targets](docs/design/phase-4-knowledge.md#14-measuring-quality).

### AI drafts

The assigned support agent asks for a draft of a synthetic customer's case. The **draft worker**, the `draft-worker` service in Compose or `python -m app.cli draft-worker`, makes it in the background: a category, a priority, a summary, and a reply that rests only on documents customers may read. If they do not answer everything, a person takes over. Set `CHAT_PROVIDER=fake` to try it without a real model.

All addresses start with `/api/v1/cases/{case_id}/drafts`. For customers they do not exist.

| Request | Does |
|---|---|
| `POST` | Asks for a draft. Answers 202; read it a moment later |
| `GET`, `GET /{id}` | The list, and one draft: what the AI wrote, its sources, and separately what a person decided |
| `POST /{id}/classification/accept` or `/reject` | Sets the category and priority you send, or neither |
| `POST /{id}/reply/preview` | Shows exactly what the customer would get, and lists each sentence without a source: "new, no source" or "changed, lost its source" |
| `POST /{id}/reply/accept` or `/reject` | Sends your final text, or nothing |

- To accept a reply with such sentences, send the `confirmation` from the preview. It is valid for exactly that text: after another edit, preview again. Otherwise the answer is `source_loss_not_confirmed`.
- Send the `case_version` of the draft when you accept. A draft is outdated after a new message, another assignee, a changed order, a closed case or a changed source.
- Drafts nobody decides about end after 7 days. Their texts are deleted 90 days later.

- `CHAT_PROVIDER` is `off` by default. `fake` answers by fixed rules, without the network. `openrouter` sends the case to a real model and costs money. Both need `EMBEDDING_PROVIDER`, and neither is allowed in production.
- **Only cases of synthetic customers are accepted.** After an upgrade from before Phase 5, run `python -m app.cli seed` again: it marks them.
- Names, contact details and numbers are removed from what the model gets. This cannot find everything, so it is no permission to send real data.
- The limits on calls, tokens, time and money are listed in [.env.example](.env.example), and checked before each call.
- Changing `JWT_SECRET_KEY` ends drafts that are being made as failed. Request them again.
- After a crash, another worker goes on with the first unfinished step within five minutes.

The [design](docs/design/phase-5-drafting-agents.md) explains the steps and what comes next.

### Refunds asked for by the AI

For the case of a synthetic customer, the AI can ask a manager for a refund in the name of the assigned support agent. It proves with quotations that the customer wants it and that the documents allow it. Code checks the same rules as for people, and makes the request. The run then waits, also across restarts, and drafts the message with the result. The agent reads and sends it. The [design](docs/design/phase-6-acting-agents.md) has the details.

- **Asking is the only thing it can do.** It can never approve, reject, cancel or run a refund, and the person who started it cannot decide about its request.
- `AGENT_ACTIONS` is `off` by default. `on` needs `CHAT_PROVIDER=fake` and is refused in production.
- Requests in `/api/v1/approvals` say `asked_by_ai`. If the customer wrote or the case changed since, `case_changes` holds a warning for the manager. For a request of the AI, send its `marker` as `seen_changes` when you approve or reject. Without the newest one the answer is `case_changed`, and nothing is decided.
- A run counts together with drafts: 10 an hour and 50 a day for each person, and the same daily money.

All addresses start with `/api/v1/cases/{case_id}/refund-runs`. The web app shows a run next to the drafts, but cannot start or stop one yet.

| Request | Does |
|---|---|
| `POST` | Starts a run, as the assigned agent. The case must be in progress and have an order. Answers 202 |
| `GET /{id}` | How far it is, and the drafted outcome. Accept or reject that with the routes of drafts |
| `POST /{id}/stop` | Stops it for good: whoever started it, the agent who has the case now, and managers |

- **Stopping counts at once.** A request that still waits is withdrawn too, if you could withdraw it yourself; otherwise it stays with the managers. The answer says which. An approved refund cannot be stopped: the answer is `refund_already_approved`.
- **To switch the AI off,** set `AGENT_ACTIONS=off` and restart the API and the draft worker. Runs end before their next step. Requests that wait stay for the managers.
- **Memory:** when the case of a synthetic customer is closed, code saves its category, the result of a refund and the solution. A run may read the 5 newest entries of the same customer, only of cases its agent may open today. Names and numbers are removed first, which cannot find everything. Memory decides nothing.
- **Deleting:** once a day the `worker` service deletes memory after 365 days, texts of closed drafts after 90, and saved tool calls after 90. The periods are settings (`MEMORY_KEEP_DAYS`, `DRAFT_TEXT_KEEP_DAYS`, `TOOL_CALL_KEEP_DAYS`). Cases, messages, approvals, refunds and audit records are never deleted. Once a saved call is gone, the same `Idempotency-Key` or request ID would be applied again.

#### Checking the example cases

The labels of the 60 invented cases in [data/draft_cases.json](data/draft_cases.json) were checked by the owner on 28 December 2026. To check them again, or after a change:

1. Copy [data/draft_cases_review.csv](data/draft_cases_review.csv) and open the copy in a spreadsheet. No cell can run as a formula.
2. For each row write `yes` or `no` into "OK?". Leave both columns empty if you have not checked it yet.
3. After a `no`, write what is right into "My correction", for example `priority: high` or `handover: yes; document: none`. Possible are `category`, `priority`, `handover`, `document`, `must say` and `must not say`. Join two documents with `+`. Do not change other columns.
4. Save it as CSV. Then run `python -m app.cli import-draft-review my-copy.csv --check`. It names every mistake with its row. Without `--check` it takes over your answers, but only if there is no mistake.

`python -m app.cli export-draft-review new.csv` writes a fresh file. Neither command needs a database or settings.

`python -m app.cli measure-drafts --customer-email … --manager-email … --agent-email …` makes drafts for the half `tune` and compares them with the [targets](docs/design/phase-5-drafting-agents.md#9-measuring-quality). It adds cases, so use a database you can throw away, and stop the draft worker meanwhile. It needs the sample policies and `import-policies --with-draft-examples`. A real model is refused until its labels are checked. Of `--half final` it shows only totals, so that nobody tunes on it.

### Business tools

`app/tools` holds nine tools for AI agents: four that read, among them `search_company_policy`, and five that change a case or propose a refund. No route exposes them. Of those that change something, the draft worker may use only the one that asks a manager for a refund. Server code calls them through `ToolRunner`:

```python
runner = ToolRunner.of(settings, session_factory)
result = runner.call(ToolContext(user_id, request_id), "add_case_note", arguments)
```

- A call has the current permissions of `user_id`, which must come from authentication, never from a model.
- Use a new `request_id` for each call, and the same one to repeat it. A repeat is never applied twice.
- No tool can approve, reject or run a refund.

The [design](docs/design/phase-3-approvals.md#tool-calls) describes the errors and the time limit.

## Develop locally

Needs Python 3.12 and Node 22.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock
docker compose up -d --wait postgres
alembic upgrade head
uvicorn app.main:create_app --factory --reload
```

To change the web app, run it with `npm run dev`: see [frontend/README.md](frontend/README.md). `uvicorn` serves only the API, unless `WEB_DIR` names the folder of a built app.

Downgrading below migration 0006 destroys every uploaded document with its files, text and embeddings; Qdrant keeps its copies until its volume is deleted. Downgrading below migration 0005 destroys the saved tool calls and the keys of replies and notes, so one that is repeated afterwards would be applied a second time. Downgrading below migration 0004 destroys all approval requests, their entries in case history and the simulated refunds, including the record of any refund still `executing`, which could then be paid a second time (let the worker finish those first), and returns cases waiting for approval to in progress. Audit records stay. Downgrading below migration 0003 loses case history: revision 0002 keeps only each case's current resolution summary, so escalation and reopening reasons and earlier summaries are destroyed. Each downgrade reports how much would be lost and refuses unless you accept it, for example with `alembic -x allow_history_loss=true downgrade 0003`. Upgrading to 0004 refuses if `approval_requests` holds rows, which no earlier version writes.

`requirements*.txt` hold the supported ranges and `requirements*.lock` the exact versions. After editing a `.txt` file, regenerate both with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile requirements.txt --python-version 3.12 --generate-hashes -o requirements.lock
uv pip compile requirements-dev.txt --python-version 3.12 --generate-hashes -o requirements-dev.lock
```

## Test

Tests use their own in-memory database on port 5435 and Qdrant on port 6335. They never read `.env`, and cannot reach the network.

```bash
docker compose -f docker-compose.test.yml up -d --wait
pytest
ruff check . && ruff format --check .
docker compose -f docker-compose.test.yml down
```

The tests of the web app are described in [frontend/README.md](frontend/README.md#test).

## Structure

| Path | Responsibility |
|---|---|
| `app/api` | HTTP routes only |
| `app/services` | Business rules and transactions |
| `app/tools` | Business tools for AI agents, over the services |
| `app/agents`, `app/workflows` | Instructions, answer forms and checks for AI models; the LangGraph workflow |
| `app/repositories` | Database queries |
| `app/models`, `app/schemas` | Database tables; API request and response shapes |
| `app/security` | Password hashing, tokens, authentication and role checks |
| `app/core`, `app/db.py` | Configuration, logging, database sessions |
| `app/web.py` | Serves the built web app, with its security headers |
| `migrations` | Alembic migrations |
| `frontend` | Web app for staff, in React |

Primary keys are random UUIDs; readable references such as `ORD-1001` are separate unique columns. Timestamps are stored in UTC.
