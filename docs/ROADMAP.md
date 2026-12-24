# Roadmap

What remains of the [SRS](requirements/SRS.md) after Phase 3 and half of Phase 4, in the order it should be built. Status as of 24 December 2026; [SRS section 11](requirements/SRS.md#11-implementation-status) has the details.

Each incomplete requirement is listed once, in the phase that **completes** it. Some of its groundwork may come earlier. Requirements already complete are not listed.

| Phase | Goal | Needs | You provide |
|---|---|---|---|
| 3 (built) | Approvals and business tools | Phase 2 | Nothing more |
| 4 | Knowledge retrieval | Phase 2 | Google Cloud project, policy documents |
| 5 | AI agents that investigate and draft | Phases 3 and 4 | Model access and budget, Langfuse keys, labelled examples |
| 6 | AI agents that act, with memory | Phase 5 | Agent permissions, retention period |
| 7 | Web app | Phase 3; Phase 6 for the agent screens | Branding, feedback on the screens |
| 8 | Monitoring and deployment | Phases 6 and 7 | Hosting account, domain, performance targets |

## Why this order

It follows the suggested order: approvals, knowledge, agents, web app, monitoring with deployment. The dependencies justify three changes:

- **Business tools come with approvals.** An approval needs an action to approve. Building both first, without AI, means agents later get tools whose limits are already tested.
- **Agents come in two phases.** They first only read, classify and draft. They act only once their quality has been measured.
- **Tracing and quality evaluation come with the first agents, not at the end.** Without them, agent mistakes cannot be explained or measured. Only overall measurement and deployment stay in the last phase.

Phases 3 and 4 do not depend on each other. The web app's case and approval screens could also be built right after Phase 3, if people should use the system before the agents exist.

## Phase 3: Approvals and business tools

**Goal:** managers approve or reject sensitive actions, and an approved action runs exactly once. No AI yet: staff and tests create the requests.

**Status:** built, in the eight slices of the [design](design/phase-3-approvals.md#9-build-slices). The rules are decisions D19 to D40. All its requirements are complete.

**Done when:** a simulated refund request moves its case to waiting for approval; approving it runs the refund once, even if it is approved twice at the same moment or retried after a crash; rejecting or timing out never runs it; and every step is in the audit log.

## Phase 4: Knowledge retrieval

**Goal:** administrators add approved documents, and searches return only passages the reader may see.

| ID | Requirement in short |
|---|---|
| FR-019 | Split documents and create embeddings |
| FR-020 | Store embeddings in Qdrant |
| FR-024 | Retrieval respects document permissions |

**Depends on:** Phase 2 for roles. Qdrant runs in Docker, so it needs no account.

**You provide:** a Google Cloud project with billing and Vertex AI enabled, and access to it, for the last slice only; and the real policy documents before real use. The rules are decisions D41 to D49.

**Progress:** slices 1 to 6 of the [design](design/phase-4-knowledge.md#16-build-slices) are built: administrators upload, review and approve documents, a worker puts them into Qdrant with fake embeddings, and searches return only what each person may read. What is left:

| Slice | Adds |
|---|---|
| 7 | Changing readers, removing documents, and refilling or rebuilding Qdrant |
| 8 | The `search_company_policy` tool |
| 9 | Importing the sample policies, 40 test questions, and Google embeddings, still switched off |
| 10 | Real embeddings, for sample data only, and measuring their quality. Needs Google Cloud |

**Done when:** an administrator uploads a document, a search for its subject returns the right passage with its source, and a person without permission gets no passage and no hint that one exists.

## Phase 5: AI agents that investigate and draft

**Goal:** agents classify new cases, gather the facts and draft an answer with sources. They set the classification and take no other action.

| ID | Requirement in short |
|---|---|
| FR-003 | Classify cases by category and intent |
| FR-004 | Assign case priority |
| FR-010 | Use LangGraph |
| FR-011 | A supervisor agent coordinates |
| FR-012 | Agents have defined responsibilities |
| FR-013 | Agents exchange structured state |
| FR-014 | Conditional routing |
| FR-015 | Failed runs are handled safely |
| FR-016 | Workflow execution history |
| FR-021 | Agents retrieve relevant knowledge |
| FR-022 | Answers name their sources |
| FR-023 | Say so when information is missing |
| FR-053 | A traceable ID for each workflow |
| FR-054 | Traces in Langfuse |
| FR-056 | Token usage and cost |
| FR-057 | Agent errors are observable |
| FR-058 | Evaluate classification and retrieval |
| FR-059 | No unnecessary sensitive data in traces |

Also from SRS section 4: workflow state is persistent and interrupted workflows recover (4.2); agent logic is separate from business tools (4.3); every workflow is traceable, and audit records stay separate from traces (4.4); agent workflows have scenario tests (4.6).

**Depends on:** Phase 3 for the tools agents read through, and Phase 4 for knowledge.

**You provide:** access to a Gemini model on Vertex AI and a monthly budget; Langfuse keys, or approval to run it ourselves; about 50 to 100 example cases with the correct category and priority; the quality you will accept; and whether staff must review drafts before customers see them.

**Done when:** on your labelled examples, classification and retrieval reach the agreed quality; a question the documents cannot answer is reported as such; a run interrupted by a restart finishes; and each run can be followed in Langfuse without customer details.

## Phase 6: AI agents that act, with memory

**Goal:** agents use the business tools within their permissions, wait for approval when needed, and remember earlier conversations.

| ID | Requirement in short |
|---|---|
| FR-025 | Agents act only through controlled tools |
| FR-027 | Tools check both user and agent permission |
| FR-031 | Agents create approval requests |
| FR-035 | Workflows pause for approval |
| FR-036 | Workflows resume after the decision |
| FR-040 | Conversation history for each case |
| FR-041 | Earlier context can be retrieved |
| FR-042 | Memory respects permissions |
| FR-043 | Memory never crosses customers |
| FR-044 | Configurable retention |
| FR-046 | Role-based access control |
| FR-047 | Server-side authorization on every API |
| FR-049 | Input validation |
| FR-051 | Sensitive actions are audited |
| FR-052 | Customer data is isolated |

The last five are already true of everything built so far. They are listed here because this phase adds the last new kinds of data and actions they must cover. Every phase before and after must keep them true. The same goes for the security rules in SRS section 4.1.

**Depends on:** Phase 3 for approvals, and Phase 5 for working, measured agents.

**You provide:** which tools each agent may use, whose permissions an agent has when it works for a customer, how long conversations and memory are kept, and how long saved tool calls (`tool_calls`) are kept. Until that is decided, no saved call is deleted (D36). Once its row is deleted, a repeated call would be applied again.

**Done when:** the refund workflow in SRS section 6.2 runs from request to outcome with a manager's approval in the middle, including across a restart; a rejected request changes nothing; no test can make an agent exceed its user's permissions or reveal another customer's data; and old memory is removed after the set period.

## Phase 7: Web app

**Goal:** customers, agents, managers, administrators and auditors do their work in the browser.

No requirement in SRS section 3 covers this. It comes from the "basic enterprise dashboard" in section 7, and React with TypeScript in section 5.

**Depends on:** the APIs of the phases whose screens it shows: Phase 2 for cases, Phase 3 for approvals, Phase 6 for agent activity.

**You provide:** name, logo and colours, the languages to support, and someone from each role to try the screens.

**Done when:** in browser tests, a customer opens a case and follows it to closure, an agent and a manager handle it, and a manager decides an approval, each seeing only what their role allows.

## Phase 8: Monitoring and deployment

**Goal:** the platform runs in the cloud, and its speed and results are measured.

| ID | Requirement in short |
|---|---|
| FR-055 | Measure latency and workflow outcomes |

Also from SRS section 4: errors, latency and token usage are measurable (4.4); API, agent and retrieval latency are benchmarked, targets are set, and the application can scale horizontally (4.5).

**Depends on:** all earlier phases. The Google Cloud project comes from Phase 4.

**You provide:** permission to create resources in the Google Cloud project and a hosting budget, a domain name, performance targets after the first measurements, and who receives alerts.

**Done when:** a tagged version deploys through GitHub Actions and Terraform, passes a smoke test, can be rolled back, raises an alert when made to fail, and meets the agreed targets under load. All 14 acceptance criteria in SRS section 8 pass.

**To decide:** the SRS names Google Cloud deployment as an objective (section 1.3), but also lists production deployment as a future enhancement (section 9), and gives it no requirement ID. If the MVP should only run in Docker, this phase shrinks to monitoring and benchmarks.

## Before any real payment provider

Refunds are only simulated, and real payments are outside the MVP. Before a real provider is connected, this must exist:

- **Settling a refund that needs attention.** After every attempt is used, a refund with an unknown outcome stays `executing` and blocks its case and order (D32). Authorized staff need a way to settle it as refunded or not refunded, after checking with the provider. Each settlement is audited with who decided, when, and what the provider answered. Who may do this is still to be decided.

## More than 2,000 documents for one person

A search covers at most 2,000 documents. Someone who may read more gets the error `too_many_documents`, never a search over part of them (D54). Before that happens, store each document's reader groups in Qdrant and filter by them, instead of by a list of documents. The second check in PostgreSQL stays, so a change of readers still counts at once. Changing the readers then also has to update Qdrant.

## Before real documents are uploaded

Until then, only sample documents may be used.

- **Permanent deletion.** Removing a document hides it at once, but its file, text and embeddings stay in PostgreSQL (D44). An administrator needs an audited way to delete all three for good, for example when a document holds personal data. The audit record keeps who, when and which document, and none of its text.
- **Data handling of OpenRouter.** It is accepted for sample data only (D50). Before real documents or real customer questions are sent, settle what OpenRouter and the providers behind it store, for how long, where, and under which agreement. OpenRouter says that it samples a small number of prompts to categorize them, and that its labels for providers' policies are not definitive.

## Not planned

The other future enhancements in SRS section 9, and everything excluded from the MVP in section 7.
