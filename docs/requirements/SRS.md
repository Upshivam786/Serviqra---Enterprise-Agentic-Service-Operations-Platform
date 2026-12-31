# Serviqra
## Software Requirements Specification (SRS)

**Product:** Serviqra — Enterprise Agentic Service Operations Platform  
**Document Version:** 0.1  
**Status:** Initial Design Draft  
**Date:** 20 December 2026  
**Implementation Status:** Phase 2 (case management) built; see section 11

---

## 1. Product Overview

### 1.1 Purpose

Serviqra is an enterprise agentic service operations platform designed to automate complex customer and internal service workflows using specialized AI agents.

The platform accepts service requests, classifies and prioritizes cases, investigates relevant business information, retrieves company knowledge, executes authorized business operations, and coordinates human approvals when required.

### 1.2 Product Vision

Build a reliable, secure, observable and extensible multi-agent platform that moves beyond conversational AI to execute real business workflows under appropriate human supervision.

### 1.3 Primary Objectives

- Automate enterprise case classification and routing.
- Coordinate specialized AI agents using LangGraph.
- Provide reliable, source-grounded knowledge retrieval.
- Execute controlled business operations through backend tools.
- Support human-in-the-loop approval workflows.
- Maintain persistent case and workflow history.
- Enforce role-based access control.
- Provide agent-level observability and evaluation.
- Support containerized deployment on Google Cloud Platform.

### 1.4 Initial Scope

The MVP will use a simulated enterprise environment with synthetic customer records, orders, policies and service cases.

No real payment gateway, production CRM or external customer database will be connected in the MVP.

---

## 2. Target Users and Roles

| Role | Responsibilities |
|---|---|
| Customer | Submit requests and view own cases |
| Support Agent | Investigate and manage assigned cases |
| Manager | Review escalations and approve sensitive actions |
| Administrator | Manage users, roles and system configuration |
| Auditor | Review audit records and business actions |

The initial release will support a single organization with multiple users and roles. The architecture should allow future multi-tenant expansion.

---

## 3. Functional Requirements

### 3.1 Case Management

- FR-001: Users must be able to create service cases.
- FR-002: Every case must have a unique identifier.
- FR-003: The system must classify cases by category and intent.
- FR-004: The system must assign case priority.
- FR-005: Cases must support status transitions.
- FR-006: Authorized users must be able to assign cases to support teams.
- FR-007: Users must be able to view case history according to their permissions.
- FR-008: Managers must be able to escalate cases.
- FR-009: The system must record case creation and update timestamps.

Initial categories:
- Account and access
- Billing and payments
- Orders and delivery
- Refunds and returns
- Technical support
- General inquiries

Initial priorities:
- Low
- Medium
- High
- Critical

Initial statuses:
- Open
- In Progress
- Waiting for Approval
- Waiting for Customer
- Escalated
- Resolved
- Closed

### 3.2 Multi-Agent Orchestration

- FR-010: The platform must use LangGraph for agent workflow orchestration.
- FR-011: A Supervisor Agent must coordinate specialized agents.
- FR-012: Agents must have clearly defined responsibilities.
- FR-013: Agents must exchange structured state.
- FR-014: Agent workflows must support conditional routing.
- FR-015: Failed agent executions must be handled safely.
- FR-016: The system must maintain workflow execution history.

Initial agents:
1. Supervisor Agent
2. Classification Agent
3. Case Investigation Agent
4. Knowledge Agent
5. Action Agent
6. Approval Agent
7. Response Agent

### 3.3 Knowledge Retrieval

- FR-017: Administrators must be able to add approved knowledge documents.
- FR-018: The system must extract text from supported documents.
- FR-019: Documents must be chunked and converted into embeddings.
- FR-020: Embeddings must be stored in Qdrant.
- FR-021: Agents must retrieve relevant knowledge for applicable requests.
- FR-022: Responses must provide supporting source references where available.
- FR-023: The system must communicate when sufficient supporting information cannot be found.
- FR-024: Retrieval must enforce document access permissions.

### 3.4 Business Tool Execution

- FR-025: Agents must access business operations through controlled backend tools.
- FR-026: The system must distinguish read operations from write operations.
- FR-027: Tool execution must validate user and agent authorization.
- FR-028: Sensitive operations must require appropriate approval.
- FR-029: Tool calls must produce structured results.
- FR-030: Business actions must be recorded in audit history.

Initial tools:
- get_customer_profile
- get_case_details
- get_order_status
- search_company_policy
- create_refund_request
- update_case_status
- assign_case
- escalate_case
- add_case_note

Refund execution in the MVP must be simulated.

### 3.5 Human-in-the-Loop Approval

- FR-031: Agents must be able to create approval requests.
- FR-032: Managers must be able to view pending approvals.
- FR-033: Authorized managers must be able to approve or reject requests.
- FR-034: Approval decisions must include the decision-maker and timestamp.
- FR-035: Workflows must pause while approval is pending.
- FR-036: Workflows must resume after an authorized decision.
- FR-037: Rejected requests must not execute the requested business action.
- FR-038: Duplicate action execution must be prevented.
- FR-039: Approval timeouts and escalation must be supported.

### 3.6 Memory and Conversation History

- FR-040: The system must maintain conversation history for each case.
- FR-041: Relevant historical case context may be retrieved for subsequent requests.
- FR-042: Memory retrieval must respect user and customer permissions.
- FR-043: Memory must not expose information belonging to another customer.
- FR-044: Memory retention must be configurable.

### 3.7 Security and Governance

- FR-045: The platform must authenticate users.
- FR-046: The platform must enforce role-based access control.
- FR-047: Every protected API must validate authorization server-side.
- FR-048: Sensitive business actions must be subject to policy checks.
- FR-049: The platform must validate incoming user input.
- FR-050: Secrets must be supplied through secure configuration.
- FR-051: Sensitive actions must generate audit records.
- FR-052: Customer and organizational data must be isolated appropriately.

### 3.8 Observability and Evaluation

- FR-053: Each agent workflow must have a traceable execution identifier.
- FR-054: Langfuse must capture relevant agent execution traces.
- FR-055: The platform must measure latency and workflow outcomes.
- FR-056: LLM token usage and cost should be captured when supported by the provider.
- FR-057: Agent errors must be observable.
- FR-058: The platform must support evaluation of classification and retrieval quality.
- FR-059: Sensitive information must not be unnecessarily exposed in traces.

---

## 4. Non-Functional Requirements

### 4.1 Security
- Authentication and authorization must be enforced server-side.
- Sensitive operations must use explicit permission checks.
- Credentials must never be committed to source control.
- Cross-customer data access must be prevented.

### 4.2 Reliability
- Workflow state must be persistent.
- Interrupted workflows must be recoverable.
- Business operations must support idempotency.
- Database transactions must protect important state transitions.

### 4.3 Maintainability
- Backend modules must have clear responsibilities.
- Agent logic must be separated from business tools.
- Database access must be separated from API routes.
- Configuration must be centralized.

### 4.4 Observability
- Every workflow must be traceable.
- Errors, latency and token usage must be measurable.
- Application audit records must be separate from LLM traces.

### 4.5 Performance
- API latency, agent latency and retrieval latency must be benchmarked.
- Performance targets will be established after the first working baseline.
- The application must support horizontal scaling where appropriate.

### 4.6 Testability
- Core business logic must have unit tests.
- API endpoints must have integration tests.
- Agent workflows must have scenario-based tests.
- Security and authorization boundaries must be tested.

---

## 5. Technology Stack

| Component | Selected Technology |
|---|---|
| Programming language | Python |
| Backend | FastAPI |
| Frontend | React + TypeScript |
| Agent orchestration | LangGraph |
| LLM platform | OpenRouter |
| Initial model family | Embeddings: Gemini (`google/gemini-embedding-001`). Chat: OpenAI GPT (`openai/gpt-6-luna`) |
| Primary database | PostgreSQL |
| Vector database | Qdrant |
| Cache | Redis |
| Workflow persistence | LangGraph PostgreSQL checkpointing |
| Observability | Langfuse |
| Containerization | Docker |
| CI/CD | GitHub Actions |
| Cloud | Google Cloud Platform |
| Infrastructure as Code | Terraform |

The initial architecture will be a modular monolith rather than a collection of independent microservices.

---

## 6. Main Business Workflows

### 6.1 General Support Request

1. User submits a request.
2. Backend authenticates the user.
3. System creates or retrieves the case.
4. Supervisor coordinates classification and investigation.
5. Knowledge Agent retrieves relevant information if needed.
6. Response Agent prepares a grounded response.
7. Case and interaction history are updated.
8. User receives the response.

### 6.2 Refund Request

1. User submits a refund request.
2. Classification Agent identifies the request.
3. Investigation Agent retrieves order details.
4. Knowledge Agent retrieves applicable policy.
5. Action Agent checks eligibility and prepares the action.
6. Approval Agent requests manager authorization.
7. LangGraph workflow pauses.
8. Manager approves or rejects.
9. The workflow resumes.
10. Authorized simulated execution takes place.
11. Case and audit records are updated.
12. User receives the outcome.

### 6.3 Technical Support Escalation

1. User reports a technical issue.
2. Classification Agent identifies the category and priority.
3. Investigation Agent gathers case history.
4. Knowledge Agent retrieves troubleshooting guidance.
5. If unresolved, the case is escalated.
6. The system assigns the appropriate support team.
7. The user receives the escalation status.

---

## 7. Initial MVP Boundaries

### Included
- User authentication and roles.
- Case creation and management.
- Multi-agent orchestration.
- Basic knowledge ingestion and RAG.
- Simulated business tools.
- Human approval workflows.
- Persistent workflow state.
- Langfuse tracing.
- Basic enterprise dashboard.
- Docker-based local deployment.
- Automated tests.

### Excluded from MVP
- Real payment processing.
- Production CRM and ERP integrations.
- Advanced multi-tenant administration.
- Autonomous financial transactions.
- Advanced agent self-optimization.
- Complex enterprise SSO integrations.
- Large-scale distributed microservices.

---

## 8. Acceptance Criteria

The MVP will be considered functionally complete when:

1. A user can create and track a service case.
2. The system correctly routes representative case scenarios.
3. Agents can retrieve relevant business information.
4. RAG answers include supporting sources where available.
5. Agents can use authorized backend tools.
6. Sensitive actions pause for human approval.
7. Approved workflows resume successfully.
8. Rejected workflows do not execute sensitive actions.
9. Duplicate actions are prevented on retries.
10. Case data and workflow state survive application restarts.
11. Unauthorized users cannot access protected records.
12. Agent traces are available in Langfuse.
13. Core unit, integration and workflow tests pass.
14. The application can be run using documented Docker instructions.

---

## 9. Future Enhancements

- Multi-tenant enterprise deployment.
- CRM and ERP integrations.
- Advanced SLA monitoring.
- Automated escalation policies.
- Additional LLM providers.
- Advanced analytics dashboards.
- Agent evaluation pipelines.
- Cost optimization and model routing.
- GCP production deployment with Terraform.

---

## 10. Design Principles

1. Business logic must not depend on LLM-generated decisions alone.
2. Agents must not bypass backend authorization.
3. Sensitive operations must require explicit policy checks.
4. Every important action must be auditable.
5. Workflows must be recoverable.
6. Agents must use structured inputs and outputs.
7. Uncertain answers must be escalated or qualified.
8. Security must be designed into every module.
9. No implementation phase is complete without verification.
10. No unreviewed code is merged into the main branch.

---

## 11. Implementation Status

As of 29 December 2026. *Complete* means that code and automated tests prove the whole requirement. *Partial* means that some of it exists, and the table says what is missing. Every requirement not listed is not started.

| Requirement | Status | Basis |
|---|---|---|
| FR-001 | Complete | `POST /api/v1/cases`. Only customers create cases, by approved decision. |
| FR-002 | Complete | UUID primary key and a unique `CASE-` number. |
| FR-003 | Partial | Drafts suggest one of the six categories, and the assigned agent accepts, changes or rejects it. Intent is never set (D63). How good the suggestions of a real model are is not measured. |
| FR-004 | Complete | Every case has a priority. Drafts suggest one, and the assigned agent accepts, changes or rejects it (D63). How good the suggestions of a real model are is measured under FR-058. |
| FR-005 | Complete | Staff move cases through the approved transitions, customers confirm closure of resolved cases, and managers and administrators reopen closed ones. A customer's reply resumes a case that is waiting for them. Every other change is refused. Proposing a refund moves a case to waiting for approval, and every way that request can end returns it to in progress. |
| FR-006 | Complete | Managers assign, reassign and unassign cases; support agents claim cases from their team's queue. Staff look up active teams and the agents who can be assigned; administrators manage teams through the CLI. |
| FR-007 | Complete | History and notes are returned according to permissions. Customers read replies and resolution summaries; only staff read internal notes, the reasons for escalating and reopening, and changes of team, assignee, category and priority. Staff also get the names of the people on the case (D92). |
| FR-008 | Complete | Managers, and support agents on their own cases, escalate with a required reason. Only managers move an escalated case on. |
| FR-009 | Complete | Both timestamps are recorded on creation, and the update timestamp moves on every change. |
| FR-010 | Complete | AI drafts are made by a LangGraph workflow in a worker of its own. |
| FR-011 | Partial | Code coordinates the steps for classification, investigation, knowledge and the reply (design section 2). Agents that act do not exist yet. |
| FR-012 | Complete | Each step has fixed instructions, one form for its answer and its own list of reading tools. No step can write. |
| FR-013 | Complete | The steps exchange one typed state of IDs and checked answers, saved after each step and encrypted. |
| FR-014 | Complete | Code branches on checked values: go on, ask once more, hand over to a person, or stop. |
| FR-015 | Complete | A failed run leaves the case unchanged and keeps what was finished. Tested with a crash at every step, simultaneous workers, lost access, and models that refuse, fail or answer wrongly. |
| FR-016 | Complete | Every run is stored with its last step, attempts, result, model calls and decisions, and is audited. Staff who may read the internal notes of a case can read its drafts through the API. |
| FR-017 | Complete | Administrators create documents and upload versions. Only the uploader can approve one (D42), and only approved versions are published. |
| FR-018 | Complete | Text, Markdown and PDF files, read in a separate process with limits. Scans, encrypted, damaged and too long files are refused with a reason. |
| FR-019 | Complete | Documents are split into passages and embedded with a real model through OpenRouter (D50). That is off by default and limited to sample data (D55). |
| FR-020 | Complete | The embeddings of approved versions are stored in Qdrant, with a copy in PostgreSQL from which Qdrant is repaired or rebuilt. |
| FR-021 | Partial | The workflow asks up to two questions about policies, searches documents that the agent and customers may both read, and drafts only from proven quotations. How well it does this with a real model is not measured. |
| FR-022 | Complete | Every policy sentence of a draft names a quotation that code checked. An accepted reply ends with the titles and sections of its sources (D75). An edited sentence loses its source, and the agent must confirm that (D74). New sentences without a source must be confirmed too (D76). |
| FR-023 | Complete | A case that the documents do not fully answer gets no reply and ends as a handover to a person, with the reason in words. How often a real model recognizes this is measured under FR-058. |
| FR-024 | Complete | A search looks only at published documents the person may read, and PostgreSQL checks again before any text is returned. This covers the route and the tool. |
| FR-025 | Complete | The workflows read cases, orders, customers and documents through the tools. Messages, notes, memory and quoted passages come from the same services, with the same permissions. The only change an agent can make is asking a manager for a refund (D98), switched off by default. |
| FR-026 | Complete | Every tool is registered as a read or a write. A test fixes the list, and that no read tool changes anything. |
| FR-027 | Complete | Every tool call of an agent passes two checks: a fixed table says which agent may use which tool, and the services check the current permissions of the person. Tested for every agent with every tool, and every role. |
| FR-028 | Complete | Refunds, the only sensitive operation so far, run only after a manager other than the proposer approves. No route, command or tool runs one directly. |
| FR-029 | Complete | Every tool returns either a result with fixed fields or an error with a code and whether to retry. |
| FR-030 | Complete | Case creation, assignment, claims, status changes, category and priority changes, notes, and every step of a refund, including those of the background worker, are audited. So is every tool call, including refused ones, with its tool, user, result and request ID. |
| FR-031 | Complete | The AI asks a manager for a refund, at most once in a run, in the name of the assigned support agent, who starts the run through the API. Tested with a crash at every step, and with stopping at the same moment. It is switched off by default, and works only with the fake model until its quality is measured. |
| FR-032 | Complete | `GET /api/v1/approvals` lists every request for managers, overdue ones first, and can show only pending ones. |
| FR-033 | Complete | Managers approve or reject others' requests within their limit. Permission, limit, expiry, case and order are checked again under locks. |
| FR-034 | Complete | Every decision records who and when. The database requires both and refuses to change them later. |
| FR-035 | Complete | A run that asked waits without holding a worker, a connection or a lock, also while everything restarts. |
| FR-036 | Complete | Once the request has ended, one worker goes on, even if several try, and code drafts the outcome for the support agent. A changed case is shown to the manager before and to the agent after the decision (D111). |
| FR-037 | Complete | A rejected request is final, and only an approved one can start. |
| FR-038 | Complete | An order has one open or successful request, one attempt at a time runs it, and repeated attempts use one key that the simulated provider pays once. Tested with simultaneous workers and a crash at every step. |
| FR-039 | Complete | Requests get an overdue time and an expiry time when proposed, and overdue ones are listed first. Expired requests cannot be decided, and an approved refund cannot start after its deadline. The background worker records overdue requests once, and expires old ones and releases their cases. |
| FR-040 | Complete | The messages between the customer and staff, the notes and the history are kept with each case. They are the conversation: agents read them there and keep no copy. |
| FR-041 | Complete | A run that asks for a refund reads up to 5 entries about closed cases of the same customer. Code writes them when a case is closed. |
| FR-042 | Complete | An entry is read only for a person who may open that old case at that moment. The query and code both check it. Tested for every role against what the API lets the same person open. |
| FR-043 | Complete | The customer comes from the case, never from a text or a model. Tested with two customers who have similar cases, and with a query that returns everything by mistake. |
| FR-044 | Complete | `MEMORY_KEEP_DAYS`, 365 by default. Older entries are not read, and the worker deletes them once a day. |
| FR-045 | Complete | Password login with expiring access tokens for programs, and a session cookie for browsers (D83). Failed sign-ins are limited (D90). |
| FR-046 | Partial | True of every current endpoint, including orders: support agents read only those on cases assigned to them that are not closed. Later phases add more. |
| FR-047 | Partial | True of every current protected endpoint; later phases add more. |
| FR-048 | Complete | Refunds are checked against the policy when proposed, when approved and again before they start. |
| FR-049 | Partial | True of every current endpoint; later phases add more. |
| FR-050 | Complete | Secrets come from the environment. Missing or placeholder values are refused. |
| FR-051 | Partial | Logins, user creation, team changes, every change to a case, all reads by administrators and auditors of cases, orders and teams, and support agents' order reads are audited, and so are every step of a refund, reads of refund requests by administrators and auditors, every tool call, and every change to and look at a document. Later phases add more sensitive actions. |
| FR-052 | Partial | Customers are limited to their own orders and cases. Documents hold no customer data. The workflows read only the case they were asked about, as the person who asked, and only cases of synthetic customers. Memory adds only closed cases of the same customer that this person may open. |
| FR-053 | Complete | Each run has an ID, which is in its log lines, its model calls and its audit records. |
| FR-056 | Complete | Tokens and cost of every model call are stored. An unknown cost counts as the highest possible one. Tested against stand-ins, not yet with a real provider. |
| FR-057 | Complete | Failed calls and runs are stored and logged with a fixed code, and the API shows staff the code and what to do. |
| FR-058 | Partial | `measure-search` measured the retrieval with a real model. `measure-drafts` compares category, priority, handovers and citations with 60 labelled cases, so far only with the fake model. The owner checked all labels on 28 December 2026 and corrected nine. |
| FR-059 | Partial | Logs, audit records and stored errors hold no text of cases, prompts, answers or documents, and sending traces to LangSmith is switched off in code. Traces do not exist yet (D61). |

### Decisions on case changes

Approved on 23 December 2026. The numbers continue the project's decision list, D1 to D15.

- **D16, reopening:** a reopened case is in progress. It keeps its assignee only if they are active, are still a support agent and still belong to the case's team. Otherwise the case returns unassigned to its team's queue, or to triage if the team is inactive. The history (staff only) and the audit record show this. All other status changes keep the team and assignee.
- **D17, case version for customers:** customers receive the case version and must send it to confirm closure, so they cannot close a case that has changed since they last saw it.
- **D18, simultaneous notes:** replies and internal notes need no case version, as before (R2), but a simultaneous change no longer refuses them. They wait up to 5 seconds for the case, then are checked against what it has become: its visibility, the writer's permission and its status. A reply increases the case version, so changes based on an older view are refused. An internal note changes nothing a customer can see, including the version. A note to a case closed meanwhile is refused with `case_closed`. If the wait is too long, nothing is saved and the answer is `concurrent_update`, which can be retried. R2 still applies to every other change.

### Decisions on approvals

Approved on 24 December 2026. The [Phase 3 design](../design/phase-3-approvals.md) describes how they fit together.

- **D19, what is refunded:** always the full order amount. The amount and currency come from the order, never from the request, and only orders in INR can be refunded.
- **D20, limits:** a support agent proposes refunds up to INR 10,000; a manager proposes and approves up to INR 50,000. Anything higher is refused. Both are settings, and a limit itself is still allowed.
- **D21, deadlines:** a pending request is overdue after 24 hours and expires after 72. An approved refund must start within 24 hours. All three are settings. A changed setting applies to new requests and decisions, not to deadlines already given.
- **D22, late requests:** returns after 30 days and damage reports after 7 days may still be proposed. They are flagged, and approving one needs a note.
- **D23, escalated cases:** an escalated case cannot change status while its approval request is open (`approval_open`).
- **D24, one refund per order:** an order has at most one open or successful refund request, and a case at most one open request. The database enforces both.
- **D25, no blocked cases:** cancelling, rejecting or expiring a request returns the case from waiting for approval to in progress, in the same transaction. A case escalated meanwhile stays escalated, and a manager can move it on again. A manager can cancel any pending request, even one past its deadline.
- **D26, settings:** the application refuses to start with invalid limits or deadlines.
- **D27, storage and timing:** migration 0004 stores the workflow, and a background worker will handle deadlines, retries and recovery.
- **D28, what is rechecked:** approving uses the current facts, never those from the proposal. The order must be the same customer's, with the same amount and currency, not refunded, and still match the reason: an order that has been delivered since is no longer "not delivered". The amount must be within today's limits, and the proposer must still be allowed to propose it. If any of this fails, the request stays pending, and a manager can reject or cancel it. An expired request can only be cancelled.
- **D29, starting a refund:** approving starts it at once, in the same request, after the approval itself is saved. The background worker starts one only if a crash prevented that. Just before starting, D28 is checked again, and the approver must still be an active manager. If a check fails, the request is `failed`; if the 24 hours have passed, it is `expired`. Neither had any effect, and both release the case.
- **D30, unknown results:** only a clear refusal by the provider is a failure. After a timeout, a crash or a result that could not be saved, the request stays `executing`, its case keeps waiting, and it can be neither cancelled nor replaced. It is finished later by sending the same key, the request's ID, which never pays twice.
- **D31, attempts and retries:** one attempt belongs to one process for 5 minutes. After an unknown result the background worker sends the same key again after 1, 5, 15 and 60 minutes, so 5 attempts in total. These are settings, and invalid ones stop startup. Only the latest attempt may record a refusal or an unknown result. A reported success is recorded whichever attempt reports it, because the key belongs to that refund only.
- **D32, no attempts left:** the refund stays `executing` and still blocks a new one. It is flagged as `needs_attention`, listed first for staff, audited once and logged as an error. The provider is then asked every hour whether the refund was made, without paying. Raising the maximum number of attempts lets the worker try again.
- **D33, short deadlines for tests:** the approval deadlines may be fractions of an hour, at least 0.001. The defaults do not change.
- **D34, what the worker records:** it acts as the system, without a person. Marking a request overdue, starting an attempt and flagging a refund are audit records only. Case history shows how a request ended, as the design says.

### Decisions on business tools

Approved on 24 December 2026.

- **D35, tools and permissions:** there are eight tools, listed in the [Phase 3 design](../design/phase-3-approvals.md#1-actions), and no others. A tool call uses the current permissions of the signed-in user, which the server supplies, and never adds any. Tools call the same services as the API. None approves, rejects, cancels or runs a refund.
- **D36, repeated calls:** a call that changes something is identified by its user and a request ID chosen by the server. Migration 0005 adds `tool_calls`, with one row per user and request ID, saved in the same transaction as the change, its history and its audit record.
  - A repeat returns the first result, even if the case has changed since. The caller's permission is checked again first: without it, the answer is the same as for a hidden case.
  - The same ID with another tool or other inputs is refused with `request_id_reused`. To compare them, the row holds a keyed hash, never the inputs. The key is derived from `JWT_SECRET_KEY`. If that secret changes, repeats of earlier calls are refused, never applied twice.
  - The saved result holds no free text. A failed call saves no row, so its ID can be used again. Tools that only read save nothing.
  - Rows are not deleted yet. How long to keep them is decided in Phase 6.
- **D37, customer profile:** it is read through a case, by the customer who owns it, by the assigned agent while the case is not closed, and by managers, administrators and auditors. It holds the customer's ID and name, never the email address. Reads by agents, administrators and auditors are audited.
- **D38, time limit:** one tool call may take 15 seconds. This is a setting, `TOOL_TIMEOUT_SECONDS`.
- **D39, busy database:** when every database connection is in use, any request or tool call waits at most 5 seconds for one. The API then answers 503 with the code `unavailable` and a `Retry-After` header, and a tool answers `unavailable`. Both may be retried. A retried approval is never paid twice: if the first one was saved, the answer is `already_decided`.
- **D40, key for repeated calls:** the key for the hashes in `tool_calls` is derived from `JWT_SECRET_KEY`, as D36 describes. Changing that secret means that repeats of older calls are refused.

### Decisions on knowledge search

Approved on 24 December 2026. The [Phase 4 design](../design/phase-4-knowledge.md) describes how they fit together.

- **D41, what may go to Google:** only sample data, until the owner approves otherwise. Processing it outside India is acceptable. Real embedding calls are off by default, need `EMBEDDING_PROVIDER=google`, and the application refuses to start if that setting is incomplete.
- **D42, approval:** only the administrator who uploaded a version can approve it, even if they are away or have left. Another administrator can discard it and upload it again.
- **D43, auditors:** they see the list of documents and their metadata, but no text beyond what they may search.
- **D44, removed documents:** the file and text are kept for administrators only, until Phase 6 sets a retention period. An audited way to delete them permanently must exist before real documents are uploaded.
- **D45, audit of searches:** every search is audited, for customers too, with the versions returned and never the question.
- **D46, new parts:** migration 0006, Qdrant, a separate `knowledge-worker`, a ninth tool, `search_company_policy`, and `google-genai` as a direct requirement. This extends the eight tools of D35. Qdrant has a pinned version and is not reachable from outside the Docker network by default.
- **D47, limits and targets:** the file limits in section 7 of the design are settings with those defaults, and section 14 holds the quality targets.
- **D48, language:** English first. Other languages need their own test questions.
- **D49, policies:** `data/policies.json` is sample data, and is labelled so wherever it is loaded or shown to staff. The owner supplies the real policies before real use.
- **D50, provider:** OpenRouter provides the embeddings now and the chat models in Phase 5, instead of Google Vertex AI. This replaces the Google parts of D41 and D46: only sample data may go to OpenRouter and the providers behind it, and real calls stay off by default. Its data handling is accepted for sample data only.
- **D51, length:** a file with more than 2,000 passages is refused. This is a setting.
- **D52, embeddings off:** approving and retrying are refused while embeddings are off, because the version would wait for ever.
- **D53, failed indexing:** it is tried again after 30 seconds, then 2, 10 and 30 minutes. Then an administrator has to look.
- **D54, very many documents:** if the list of documents a person may read is too long for one search, the answer is an error, never a search over part of them.
- **D55, sample data only:** documents that are not marked as sample data are refused with `sample_data_only`, until a document can be deleted permanently.
- **D56, lowest score:** it stays 0.58 until new questions support another one. A second set of questions supported none: no single score meets every target, and 0.58 never hid the right policy.
- **D57, production:** OpenRouter is refused in production until its data handling is settled.
- **D58, limit on searches:** one person may start 10 searches in any 60 seconds and 200 in any 24 hours, through the API and the tools together. Both are settings. Beyond that the answer is `search_limit_reached` (429) with the time to wait.

### Decisions on AI drafts

D59 to D75 were approved on 24 December 2026, D76 to D82 on 28 December 2026. The [Phase 5 design](../design/phase-5-drafting-agents.md) describes how they fit together.

- **D59, chat model:** `openai/gpt-6-luna` replaces `openai/gpt-4.1-mini`, which OpenAI shuts down on 14 January 2027. `anthropic/claude-haiku-5.5` is measured on the same cases for comparison. This changes section 5.
- **D60, sources of a reply:** a reply may use and cite only documents that customers may read.
- **D61, Langfuse:** it waits for Phase 8. Until then our own records hold the steps, tokens, cost, time and errors of each run. FR-054 and acceptance criterion 12 stay open.
- **D62, new parts:** migration 0007, a separate `draft-worker`, and the mark `customers.is_sample`, which only the commands `seed` and `sample-cases` (D94) set. Cases of customers without it never go to a model.
- **D63, who classifies:** a category and priority that the AI suggests and a person accepts fulfil the category part of FR-003, and FR-004. Intent stays open until the intents are chosen.
- **D64, limits:** those of section 8 of the design, all of them settings. Slices 9 and 10 may cost at most $3 together.
- **D65, targets:** those of section 9 of the design. The owner, or a person they name, checks the labels of the example cases before anything is run.
- **D66, half an answer:** if the documents do not answer every question, no reply is drafted and a person takes over.
- **D67, texts of drafts:** they are deleted 90 days after the decision, until Phase 6 sets the periods. The numbers and decisions stay.
- **D68, reads without a tool:** the draft workflow reads messages, notes and quoted passages through the existing services, not through a tool, with the same permissions of the agent who asked.
- **D69, saved steps:** the steps of unfinished drafts are encrypted with AES-256-GCM. The key is derived from `JWT_SECRET_KEY`. Changing that secret ends unfinished drafts as failed, and staff are asked to request the draft again.
- **D70, counting tokens:** the limit of 8,000 tokens uses a careful estimate, because the model's own way of counting is not public. The money limits count every byte as a token and do not depend on it. Slice 9 compares the estimate with the real numbers.
- **D71, more than two policy questions:** the model gets one more try. If it still lists more than two, a person takes over with the reason "more than two policy questions". The category, the summary and every question are kept. No question is ever dropped silently.
- **D72, cost of searches:** it does not count towards the limits on cost. It is below $0.00001 per draft, and the limit on searches covers it.
- **D73, searches per attempt:** the limit of two searches applies to each attempt of a draft. With three attempts there can be six, and each counts towards the person's limit on searches.
- **D74, editing a sentence with a source:** staff may change any sentence. One that was changed or removed loses its source, so no document is named as proof for words it was not checked against. Before accepting, staff see a warning that names each of these sentences and must confirm exactly those. Without that, the API refuses with `source_loss_not_confirmed`. The audit records the confirmation by the numbers of the sentences, never with the text.
- **D75, sources for the customer:** the app adds one line under an accepted reply, such as "Sources: Returns policy (Part 2)". It names only documents of sentences that kept their source. Staff see it before they accept, and cannot write it themselves.
- **D76, sentences without a source:** a sentence of the final reply that no source proves and that was not in the AI's draft must be confirmed like a changed one. The preview lists each as "new, no source" or "changed, lost its source". A confirmation counts for exactly the text that was previewed. If the text changes after that, a new one is needed. This replaces the confirmation by sentence numbers in D74; the audit still holds only numbers.
- **D77, final category and priority:** they are read from the audit record of the decision. `draft_decisions` gets no columns for them, and there is no migration.
- **D78, joining lines:** a sentence with a source that is joined with another line counts as changed, and loses its source.
- **D79, a source that was replaced:** it stops the reply of a draft, but not its category and priority.
- **D80, rejecting an outdated draft:** this stays possible, because the reason still tells how good the draft was.
- **D81, file for checking the labels:** it is a CSV file, not an Excel file.
- **D82, real measurements:** they are refused until every label of that half of the example cases is checked. Of the final half, only totals are shown.

### Decisions on the web app

D83 to D89 were approved on 28 December 2026. The [web app design](../design/web-app.md) describes how they fit together.

- **D83, session in the browser:** the browser gets a cookie that scripts cannot read, never a token in the answer. Requests that change something must come from the app's own address. Other programs keep using the token in the `Authorization` header.
- **D84, order of the phases:** the first version of the web app is Phase 7a and comes after the measurements of Phase 5 and before Phase 6. The rest is Phase 7b, after Phase 6.
- **D85, additions to the API:** filters of the case list, names of people on a case, a browser session with signing out, a limit on failed sign-ins, protection against sending a reply twice, and the date when a draft expires (M1 to M6 of the design).
- **D86, unassigned cases:** support agents may take one with a button on the case page. The rules for taking a case stay as they are.
- **D87, libraries of the web app:** React Router, TanStack Query, `openapi-typescript`, Vitest with Testing Library, and Playwright with axe. `@vitest/browser-playwright`, the part of Vitest that runs its tests in a browser, was approved on 29 December 2026. No other library without a new decision.
- **D88, length of a session:** it ends after 30 minutes without a request, and after 10 hours in any case. Both are settings.
- **D89, look:** the name is Serviqra, with neutral colours, until the owner chooses a logo and colours.

Added while building the first slices, and approved on 29 December 2026:

- **D90, limit on failed sign-ins:** 5 failures of one email from one address, then waits of 1, 2, 4 and at most 5 minutes, and 50 failures an hour of one address, then 1 minute between tries. Known and unknown emails get the same answers. Failures of one email from everywhere are not counted together, because strangers could then lock its owner out. So guessing at one account from very many addresses is slowed down only for each address, and a second sign-in step must be [decided before real use](../ROADMAP.md#before-real-customers-or-real-data).
- **D91, known browsers:** after signing in, a browser gets a second cookie for 90 days. Its failures are counted apart, so nobody else at the same address can lock it out. The cookie opens nothing, and scripts cannot read it.

Added while building slices 4 and 5, and approved on 29 December 2026:

- **D92, names on a case:** the answers for a case and for its notes name the people whose IDs they hold, and nobody else. Customers get no names (D5), and neither do the tools of the AI. Staff who may not know the customer (D37) learn only that this person is the customer. Each answer with the customer's name is recorded as D37 says, so opening a case can add two records: one for the case and one for its notes.
- **D93, replies and notes sent twice:** a request may carry an `Idempotency-Key`, a UUID that the client chooses. The rules and the table are those of D36, so there is no migration, and a key counts only for its own user. A repeat is not recorded as a tool call. Requests without a key work as before. After a 503 the API cannot promise that nothing was saved, so the app says that it does not know, and that sending the same text again is safe.
- **D94, sample cases:** the command `sample-cases` adds 12 invented cases, a sample agent and a sample manager. It needs an administrator's password, is refused in production, and changes nothing that exists. It also adds three invented customers with logins that nobody can use, and marks them as synthetic, so their cases may go to a model (D62).

Added while building slices 6 and 7. The owner approved it on 29 December 2026:

- **D95, reading drafts in the app:** the case page loads the newest draft by itself, for everyone who may read it. For administrators and auditors this adds two more records whenever they open a case, one for the list and one for the draft. Earlier drafts are not shown. Only the page of the assigned agent asks again while a draft is made.

Added while building slice 8. The owner approved both on 29 December 2026:

- **D96, serving the web app:** the API serves it from its own container, at its own address. The image builds the app in a first step, so Node.js is not in the image that runs. The few files are read once at the start, and no request can choose a file on the disk. Pages get `no-store`, and only files with a hash of their content in the name may be kept by a browser. The other way, a web server such as nginx in front, would add a container, a second place for the security headers and one more thing to update. It can still come with HTTPS in Phase 8.
- **D97, addresses of the app:** in production, changes from a browser are taken only from `WEB_ORIGIN`, as before. Elsewhere `http://localhost:8000` (Docker) and `http://localhost:5173` (`npm run dev`) count too, so both work without a setting. The default of `WEB_ORIGIN` is now `http://localhost:8000`. This opens nothing on a server: the cookie is `SameSite=Strict`, so a page on `localhost` can use only a session at `localhost`.

### Decisions on agents that act

From the [design of Phase 6](../design/phase-6-acting-agents.md). The owner approved all of them on 29 December 2026:

- **D98, asking for a refund:** asking a manager for a refund is the only thing the AI may do by itself. No agent may ever approve, reject, cancel or run a refund (D35).
- **D99, whose rights:** the AI works with the rights of the support agent who started the run, loaded again before every step. It has no account of its own.
- **D100, no check before asking:** the AI sends the request to the manager without the support agent checking it first. The manager is the check.
- **D101, a person sends:** the support agent reads and sends the message with the outcome. Code writes its text, and the note of the manager is never in it.
- **D102, stopping:** a run can be stopped by the person who started it, by the agent who has the case now, and by every manager.
- **D103, memory follows the rights:** the AI remembers only cases that its support agent may open. Cases that colleagues solved stay unknown to it.
- **D104, keeping memory:** 12 months after the case was closed.
- **D105, keeping tool calls:** saved tool calls and keys of replies are deleted after 90 days, never earlier than 7.
- **D106, keeping texts:** the 90 days for texts of drafts (D67) stay, and count for these runs too.
- **D107, one set of limits:** runs share the limits and the daily money with drafts.
- **D108, migration 0008:** extends the table of drafts and adds one for memory. It changes no existing data.
- **D109, order of work:** slices 1 to 8 are built with the fake model before Phase 5 is measured. No real model before both measurements are done.
- **D110, cases, messages and audit records:** how long they are kept is decided with legal advice before real customers. Until then none are deleted.
- **D111, changes while a request waits:** the manager sees a clear warning before deciding if the customer wrote again or the case changed. Deciding about a request of the AI needs the marker from this warning, otherwise the answer is `case_changed`. The AI never withdraws a request. The support agent sees the same warning next to the drafted outcome.
- **D112, personal data in memory:** the summary of the solution in a memory entry can hold names or contact details typed by staff. They are removed before a model gets the text, in the same way as in Phase 5. This cannot find everything.

Added while building slices 5 to 8, where the design left room. The owner has not confirmed them yet:

- **D114, whose cases are remembered:** only closed cases of synthetic customers, because the AI works for no others (D62). Reopening a case removes its entry, and closing it again writes a new one. Cases closed before this was built have none.
- **D115, where memory is used:** only in the step that reads what the customer wants, in a run that asks for a refund. The drafts of Phase 5 do not use it, so what was prepared for their measurement stays the same.
- **D116, stopping without the right to withdraw:** the run ends, and its request stays with the managers. The answer says so. This happens after a case got another agent. The first agent, who can no longer open the case, is not told what the managers decided.
- **D117, one place that deletes:** the worker for refunds deletes texts of drafts too, together with memory and tool calls. Its audit record holds the numbers, and tells every worker that today's deletion is done.
