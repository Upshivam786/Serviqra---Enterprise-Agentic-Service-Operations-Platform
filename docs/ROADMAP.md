# Roadmap

What remains of the [SRS](requirements/SRS.md) after Phases 3 and 4 and most of Phase 5, in the order it should be built. Status as of 29 December 2026; [SRS section 11](requirements/SRS.md#11-implementation-status) has the details.

Each incomplete requirement is listed once, in the phase that **completes** it. Some of its groundwork may come earlier. Requirements already complete are not listed.

| Phase | Goal | Needs | You provide |
|---|---|---|---|
| 3 (built) | Approvals and business tools | Phase 2 | Nothing more |
| 4 (built) | Knowledge retrieval | Phase 2 | The real policy documents, before real use |
| 5 (mostly built) | AI agents that investigate and draft | Phases 3 and 4 | Nothing more for the measurements |
| 7a (built, not tested by a person) | Web app, first version for support agents | Phase 2, and the drafts of Phase 5 | Someone to try the screens |
| 6 | AI agents that act, with memory | Phase 5 | Agent permissions, retention period |
| 7b | Web app, all roles | Phases 3, 6 and 7a | Branding, languages, feedback on the screens |
| 8 | Monitoring and deployment | Phases 6 and 7b | Hosting account, domain, performance targets |

## Why this order

It follows the suggested order: approvals, knowledge, agents, web app, monitoring with deployment. The dependencies justify four changes:

- **Business tools come with approvals.** An approval needs an action to approve. Building both first, without AI, means agents later get tools whose limits are already tested.
- **Agents come in two phases.** They first only read, classify and draft. They act only once their quality has been measured.
- **Tracing and quality evaluation come with the first agents, not at the end.** Without them, agent mistakes cannot be explained or measured. Only overall measurement and deployment stay in the last phase.
- **The web app comes in two parts (D84).** Support agents get their screens for cases and drafts before agents may act. So people decide about real drafts first, and show whether they help.

Phases 3 and 4 do not depend on each other.

## Phase 3: Approvals and business tools

**Goal:** managers approve or reject sensitive actions, and an approved action runs exactly once. No AI yet: staff and tests create the requests.

**Status:** built, in the eight slices of the [design](design/phase-3-approvals.md#9-build-slices). The rules are decisions D19 to D40. All its requirements are complete.

**Done when:** a simulated refund request moves its case to waiting for approval; approving it runs the refund once, even if it is approved twice at the same moment or retried after a crash; rejecting or timing out never runs it; and every step is in the audit log.

## Phase 4: Knowledge retrieval

**Goal:** administrators add approved documents, and searches return only passages the reader may see.

**Built,** with the [design](design/phase-4-knowledge.md) and decisions D41 to D58: administrators upload, review and approve documents, and searches return only what each person may read, with the source. FR-019, FR-020 and FR-024 are complete.

**Still open:**

- **Quality target missed.** The right policy came first for every new question and nothing hidden was shown, but questions that no policy answers still return passages, and [no lowest score fixes that](design/phase-4-knowledge.md#second-measurement-24-december-2026). The lowest score stays 0.58 (D56), and Phase 5 checks whether the passages answer the question.
- **Real documents** need the points under [Before real documents are uploaded](#before-real-documents-are-uploaded), and test questions of their own.

**Done when:** an administrator uploads a document, a search for its subject returns the right passage with its source, and a person without permission gets no passage and no hint that one exists.

## Phase 5: AI agents that investigate and draft

**Goal:** agents classify new cases, gather the facts and draft an answer with sources. They only suggest, and take no action themselves.

**Built:** slices 1 to 8 of the [design](design/phase-5-drafting-agents.md#13-build-slices): the workflow up to a checked reply with sources, the routes to ask, read, edit, accept and reject, and 60 labelled example cases with a measuring command. Only a fake model has been used.

**Next:** the paid measurements (9 and 10). The owner checked all 60 labels on 28 December 2026 and corrected nine.

| ID | Requirement in short |
|---|---|
| FR-003 | Classify cases by category and intent |
| FR-011 | A supervisor agent coordinates |
| FR-021 | Agents retrieve relevant knowledge |
| FR-058 | Evaluate classification and retrieval |
| FR-059 | No unnecessary sensitive data in traces |

Also from SRS section 4: workflow state is persistent and interrupted workflows recover (4.2); agent logic is separate from business tools (4.3); every workflow is traceable, and audit records stay separate from traces (4.4); agent workflows have scenario tests (4.6).

**Depends on:** Phase 3 for the tools agents read through, and Phase 4 for knowledge.

**You provided:** a budget for OpenRouter (D50, D64), and the check of the labels (D65). Decisions D59 to D82 settled the rest. Traces in Langfuse (FR-054) moved to Phase 8 (D61).

**Done when:** on your labelled examples, classification and retrieval reach the agreed quality; a question the documents cannot answer is reported as such; a run interrupted by a restart finishes; and each run can be followed in our own records without customer details.

## Phase 7a: Web app, first version

**Goal:** a support agent signs in, finds a case, reads it, asks for an AI draft, checks and edits it, and decides, all in the browser. Managers, administrators and auditors can read.

It comes before Phase 6 (D84). The [design](design/web-app.md) has the screens, the rules for signing in and [eight build slices](design/web-app.md#9-build-slices). The rules are decisions D83 to D97, and D113.

**Built:** slices 1 to 8: the session of the browser with the limit on failed sign-ins, the frame with the sign-in screen, the case list with filters, the case page with names and a button to take a case, writing replies and internal notes, and AI drafts: asking, reading, deciding about category and priority, and editing, previewing, confirming and sending the reply. Changing the status and resolving were added afterwards. An agent can now do the whole work. One Compose command starts the API with the app, and the browser tests run in three browser engines.

**Still open:** the [test by hand](testing/web-app-by-hand.md) with a keyboard and a screen reader, at most 15 minutes. It is needed before anyone uses the app for real.

**Tried by the owner,** with the fake model. In their own words:

> I tried the app on 29 December 2026 as the sample agent, with the fake model. Signing in, the case list, taking a case, an internal note, a reply to the customer and asking for a draft all worked. The draft was a handover, so I have not tried editing a draft or the two warnings yet. I have not tried the manager's view or the screen reader checklist.
>
> 1. After my reply the case stayed "Open", and I found no way to change its status or resolve it in the app.
> 2. When I copied the page, History showed the numbers 1 to 7 without text.
> 3. A new draft showed "Expires in 6 days" right after it was made. It should say 7 days.

- **Point 1 is built.** Status changes were left out of this version on purpose. On 31 December 2026 the owner decided to add them now (D113). The case page offers what the API allows, and resolving asks for a summary that the customer can read ([design](design/web-app.md#45-changing-the-status-on-the-case-page)). Escalating, assigning, opening a closed case again and approvals stay in Phase 7b.
- **Point 2 is fixed.** The history had its text on the screen and for screen readers. Only Firefox copied a closed history as numbers without text.
- **Point 3 is fixed.** The days are now counted by the calendar.

**Depends on:** Phase 2 for cases, and the drafts of Phase 5.

**You provide:** one support agent, or someone in that role, who tries the screens. This was planned before slice 6 and is still open.

**Done when:** in browser tests, an agent finds a case, asks for a draft, edits it, sees both warnings, confirms and sends it, and the customer has exactly that text; every role sees only what it may; and the screens pass the accessibility checks.

## Phase 6: AI agents that act, with memory

**Goal:** agents use the business tools within their permissions, wait for approval when needed, and remember earlier conversations.

**Approved:** the [design](design/phase-6-acting-agents.md), with decisions D98 to D112. It has nine build slices.

**Built:** slices 1 to 4: the tables and the setting, the table of agents and tools with the second permission check, the run up to the request to the manager, and the pause, the way back and the drafted outcome, with the warning if the case changes meanwhile. It is switched off, works only with the fake model, and has no route to start it. **Open:** stopping a run, memory, deleting after the periods, the routes, and measuring with a real model (slices 5 to 9).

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

**You provide:** which tools each agent may use, whose permissions an agent has when it works for a customer, how long conversations and memory are kept, and how long saved tool calls (`tool_calls`) are kept. Until that is decided, no saved call is deleted (D36). Once its row is deleted, a repeated call would be applied again. Replies and notes of the web app have a row there too (D93).

**Done when:** the refund workflow in SRS section 6.2 runs from request to outcome with a manager's approval in the middle, including across a restart; a rejected request changes nothing; no test can make an agent exceed its user's permissions or reveal another customer's data; and old memory is removed after the set period.

## Phase 7b: Web app, all roles

**Goal:** customers, agents, managers, administrators and auditors do all their work in the browser. It builds on Phase 7a.

No requirement in SRS section 3 covers this. It comes from the "basic enterprise dashboard" in section 7, and React with TypeScript in section 5.

**Depends on:** the APIs of the phases whose screens it shows: Phase 2 for cases, Phase 3 for approvals, Phase 6 for agent activity; and Phase 7a.

**You provide:** logo and colours (D89), the languages to support, and someone from each role to try the screens.

**Done when:** in browser tests, a customer opens a case and follows it to closure, an agent and a manager handle it, and a manager decides an approval, each seeing only what their role allows.

## Phase 8: Monitoring and deployment

**Goal:** the platform runs in the cloud, and its speed and results are measured.

| ID | Requirement in short |
|---|---|
| FR-054 | Traces in Langfuse |
| FR-055 | Measure latency and workflow outcomes |

Also from SRS section 4: errors, latency and token usage are measurable (4.4); API, agent and retrieval latency are benchmarked, targets are set, and the application can scale horizontally (4.5).

**Depends on:** all earlier phases.

**You provide:** a Google Cloud project with permission to create resources in it, and a hosting budget, a domain name, performance targets after the first measurements, and who receives alerts.

**Done when:** a tagged version deploys through GitHub Actions and Terraform, passes a smoke test, can be rolled back, raises an alert when made to fail, and meets the agreed targets under load. All 14 acceptance criteria in SRS section 8 pass.

**To decide:** the SRS names Google Cloud deployment as an objective (section 1.3), but also lists production deployment as a future enhancement (section 9), and gives it no requirement ID. If the MVP should only run in Docker, this phase shrinks to monitoring and benchmarks.

## Before any real payment provider

Refunds are only simulated, and real payments are outside the MVP. Before a real provider is connected, this must exist:

- **Settling a refund that needs attention.** After every attempt is used, a refund with an unknown outcome stays `executing` and blocks its case and order (D32). Authorized staff need a way to settle it as refunded or not refunded, after checking with the provider. Each settlement is audited with who decided, when, and what the provider answered. Who may do this is still to be decided.

## More than 2,000 documents for one person

A search covers at most 2,000 documents. Someone who may read more gets the error `too_many_documents`, never a search over part of them (D54). Before that happens, store each document's reader groups in Qdrant and filter by them, instead of by a list of documents. The second check in PostgreSQL stays, so a change of readers still counts at once. Changing the readers then also has to update Qdrant.

## Before real customers or real data

Until this is decided, only invented people and sample data may be used.

- **A second sign-in step,** for example a code from a phone app. The limit on failed sign-ins only slows down guessing for each address (D90). Somebody with many addresses can go on guessing the password of one account. To decide: whether there is a second step, for which roles, and how a person gets back in after losing their phone.

## Before real documents are uploaded

Until then, only sample documents may be used.

- **Permanent deletion.** Removing a document hides it at once, but its file, text and embeddings stay in PostgreSQL (D44). An administrator needs an audited way to delete all three for good, for example when a document holds personal data. The audit record keeps who, when and which document, and none of its text.
- **Data handling of OpenRouter.** It is accepted for sample data only (D50), and the application refuses to use it in production (D57). Before real documents or real customer questions are sent, settle what OpenRouter and the providers behind it store, for how long, where, and under which agreement. OpenRouter says that it samples a small number of prompts to categorize them, and that its labels for providers' policies are not definitive.

## Not planned

The other future enhancements in SRS section 9, and everything excluded from the MVP in section 7.
