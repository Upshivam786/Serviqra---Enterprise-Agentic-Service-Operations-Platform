# Phase 3 design: approvals and business tools

**Status:** approved on 24 December 2026, with every recommended answer in section 11. The decisions from D19 on are in [SRS section 11](../requirements/SRS.md#decisions-on-approvals). Values marked **proposed** below are approved too. All eight slices are built. Written 23 December 2026.

**Goal:** a manager approves or rejects each sensitive action, and an approved action takes effect exactly once. No AI in this phase.

**How to read values:** each limit, deadline and rule names its source. Anything marked **proposed** came from this design rather than a policy file.

## 1. Actions

These are the tools named in SRS section 3.4, and no others.

| Action | Inputs | Kind | Approval | Runs against |
|---|---|---|---|---|
| `create_refund_request` | case, reason code, reason | Write, sensitive | **Always** | Our database, plus a payment provider: **simulated** |
| `update_case_status` | case, version, status, summary | Write | No | Our database (exists) |
| `assign_case` | case, version, team, assignee | Write | No | Our database (exists) |
| `escalate_case` | case, version, reason | Write | No | Our database (exists) |
| `add_case_note` | case, text, reply or internal | Write | No | Our database (exists) |
| `get_case_details` | case | Read | No | Our database (exists) |
| `get_order_status` | order | Read | No | Our database (exists) |
| `get_customer_profile` | case | Read | No | Our database |
| `search_company_policy` | – | Read | – | Not in this phase: it is built in Phase 4 |

- **Every refund needs approval, whatever the amount.** Source: `refund_policy` in `data/policies.json`, "A human must approve any refund before the order database is updated".
- **Case actions need none.** `case_policy.py` already limits them, and they can be undone or continued. The tools call the existing services and add no rules of their own.
- **`get_customer_profile`** returns the ID and name of a case's customer, never the email address (D37). It has no API route.
- **Left out:** the policy files also mention cancelling orders, replacements and waiving shipping fees. The SRS names no tool for them.

### The refund

The order comes from the case (`cases.order_id`), and the amount and currency from the order. The caller cannot supply either.

| Rule | Source |
|---|---|
| An order is refunded at most once | `refund_policy`: "Orders already refunded cannot be refunded again" |
| The refund is the full order amount | **Proposed.** `orders.refunded` is yes or no, so a partial refund could not be recorded |
| Orders that are not delivered can be proposed | `refund_policy`: "delayed, lost, or undelivered orders may be submitted for human review" |
| Returns: within 30 calendar days of delivery | `return_window` |
| Damaged or incorrect items: reported within 7 days of delivery | `return_window`, `damaged` |
| Later requests are still possible, but flagged | `return_window`: they "require manual support review and are not automatically approved" |
| The case's creation date counts as the day of the return or report | **Proposed** |
| A flagged request can be approved only with a note | **Proposed** |

The reason code is `not_delivered`, `return` or `damaged_or_incorrect` (**proposed**). It must match the order: `not_delivered` for orders without a delivery date, the other two for delivered orders. The approver confirms the item's condition, which the system cannot check.

**What running it does:** the simulated provider "refunds" the amount, then the order is marked `refunded`. Source: `refund_timing`, "the teaching demo marks the order as refund approved in PostgreSQL. No real payment provider is integrated", and SRS section 3.4. Every response and record of it says `simulated: true`.

## 2. Who may do what

| | Propose | Approve or reject | Cancel | Read |
|---|---|---|---|---|
| Customer | No | No | No | No (see section 6) |
| Support agent | On cases assigned to them | No | Their own proposals | On cases assigned to them |
| Manager | On any case | Yes, except their own | Any | All |
| Administrator, auditor | No | No | No | All, audited |

- **Nobody approves their own proposal.** The database already enforces it (`ck_approval_requests_no_self_approval`). The service checks it first, to give a clear error.
- So a manager's proposal needs a **second manager**.
- Approval belongs to managers. Source: SRS section 2 and FR-033. Administrators do not approve.
- Support agents and managers propose under the same conditions as they change a case's status. On an **escalated** case only a manager may propose, because proposing moves the case out of escalated (D6).
- Someone who can no longer read a request cannot cancel it either: an agent whose case was reassigned gets the same 404 as for a missing one. A manager can cancel it.
- An account with the customer role and a staff role is refused (R3).

## 3. Limits and deadlines

The policy files contain **no amounts and no deadlines**, so all of these are **proposed**. They are settings with these defaults, and the application refuses to start with invalid ones.

| Value | Proposed | Note |
|---|---|---|
| A support agent may propose up to | INR 10,000 | Above that, a manager proposes |
| A manager may propose and approve up to | INR 50,000 | Above that the proposal is refused; no role in the SRS ranks above manager |
| Other currencies | Refused | No exchange rates exist. All sample orders are in INR |
| A pending request is marked overdue after | 24 hours | FR-039, "escalation": it moves to the top of the managers' list. The case status does not change |
| A pending request expires after | 72 hours | FR-039, "timeouts": nothing runs |
| An approved action must start within | 24 hours | Otherwise it expires too, for example after a long outage |
| Attempts to run | 5, after 0, 1, 5, 15 and 60 minutes | Then it needs attention (D32); it is never called failed (D30) |

The sample orders cost between INR 19.99 and 399, so tests will use lower limits. Nothing is ever approved automatically.

## 4. States

```
pending ──► approved ──► executing ──► executed
   │            │            │
   ├► rejected  ├► expired   └► failed
   │            └► failed
   ├► cancelled
   └► expired
```

| State | Meaning | Set by |
|---|---|---|
| `pending` | Waiting for a manager | Proposer |
| `approved` | Decided, not started | Manager |
| `executing` | Being run or retried | System |
| `executed` | Done, once | System |
| `rejected` | Refused, with a note | Manager |
| `cancelled` | Withdrawn before a decision | Proposer or manager |
| `expired` | Too late; nothing ran | System |
| `failed` | Certainly had no effect | System |

The last five are final. If the recheck before running fails, a request goes from `approved` straight to `failed`. To try again, someone makes a new proposal, which needs a new approval. An approval cannot be withdrawn once given, because running starts at once.

### Effect on the case

Only transitions already in `case_policy.TRANSITIONS` are used, all through `deny_system_transition`.

| Moment | Case |
|---|---|
| Proposed, case in progress | in progress → waiting for approval |
| Proposed by a manager, case escalated | escalated → waiting for approval |
| Approved, executing | No change |
| Any final state | waiting for approval → in progress |
| Final state, but the case was escalated meanwhile | Stays escalated; only a manager moves it on (D6) |

No other status allows a proposal. The outcome never resolves the case: a person does, with a summary.

**A request never leaves its case blocked (D25).** Every final state releases the case in the same transaction. A manager can cancel any pending request, including one past its deadline.

**One new rule is needed (proposed).** Today a manager could resolve an escalated case while its refund is still open, and the refund could then run on a resolved or closed case. So an escalated case with an open approval cannot change status until the approval is decided or cancelled. The error is `approval_open`. Replies, notes, assignment, category and priority stay possible.

These transitions complete FR-005.

## 5. Safety

**Inputs cannot change.** They are fixed when proposed, not only when approved. A database trigger refuses changes to the action, case, order, amount, currency, reason, proposer and deadline, refuses deletion, and allows only the state changes in section 4.

**Everything is rechecked.** When deciding, and again just before the first attempt, under locks:

- the request is in the right state and not too old, by the database clock;
- the order still belongs to the case's customer, has the same amount and currency, and is not refunded;
- the approver is an active manager, within their limit, and not the proposer;
- the proposer is active and still has a role that may propose this amount.

The order must also still match the reason: one that was delivered since is no longer `not_delivered` (D28).

If the recheck when approving fails, the request stays pending, and a manager can reject or cancel it: these need no recheck of the order or the proposer. If the recheck before running fails, the request becomes `failed` with a code. Reassigning the case does not invalidate a proposal (**proposed**).

**It takes effect once.** Four independent protections:

1. **State under a row lock.** Of two simultaneous decisions, one wins and the other gets a 409.
2. **A unique index** allows one request per order that is open or executed, and another allows one open request per case.
3. **One worker per attempt.** Moving to `executing` is committed before the provider is called, with a 5-minute claim (**proposed**).
4. **An idempotency key**, the request's ID, goes to the provider. The same key never pays twice.

**Running it takes three steps,** so a crash at any point can be recovered:

1. Recheck, move to `executing`, commit.
2. Call the provider with the key. No database lock is held.
3. Save the result, mark the order refunded, finish the request, move the case. All in one transaction.

**Failures.**

| What happens | Result |
|---|---|
| Provider unavailable, or no answer | Retried on the schedule in section 3 (D31) |
| Provider refuses | `failed`, with its code |
| Crash before or during step 2 | After the claim ends, the worker sends the same key again (D30). The provider answers with the refund it already made, or makes it |
| Crash before step 3, or the result cannot be saved | The provider reports the refund as done; step 3 runs. The recheck is skipped, because the money has already moved |
| Outcome still unknown after 5 attempts | Stays `executing`, is flagged for staff, and is checked hourly without paying (D32). It is never called failed while it might have worked |

The simulated provider has its own table with a unique key, saves separately from our records, and can be told to fail in tests. With a real provider, "once" would also depend on it honouring the key.

**Locks** extend the existing order: team, membership, user, case, then approval request, then order. The 5-second limit and errors stay the same.

### Tool calls

`app/tools` holds a fixed registry of the tools in section 1, their schemas, and one runner. Nothing else calls a tool, and no API route exposes them yet. For each call the runner:

1. refuses unknown tools, and inputs with unknown fields or wrong types;
2. loads the user's current permissions. The user and the request ID come from the server, never from the inputs (D35);
3. calls the service, which applies its own rules, history and audit;
4. for a write, saves the `tool_calls` row in the same transaction (D36);
5. audits the call as `tool.called`. A refused or failed call is audited separately, because its transaction is rolled back.

**Time limit.** A call may take 15 seconds, set by `TOOL_TIMEOUT_SECONDS`. After that no query starts, PostgreSQL cancels the running one, and nothing is committed. When every database connection is in use, a call waits at most 5 seconds for one (D39). Auditing a failed call has a short limit of its own. If the database is away, the failure is only logged. If a timeout or a lost connection hides whether the change was saved, repeating the call with the same request ID gives the answer.

**Errors** have a code, a fixed message, and advice:

| `retry` | Meaning | Codes |
|---|---|---|
| `same_request` | Repeat with the same request ID; it is never applied twice | `timeout`, `concurrent_update`, `unavailable` |
| `read_again` | Read the case, decide again, and use a new request ID | `stale_version` |
| `no` | Repeating will not help | All others |

## 6. Audit, history and customers

| Audit record | Actor |
|---|---|
| `approval.proposed`, `approval.approved`, `approval.rejected`, `approval.cancelled` | The person |
| `approval.overdue`, `approval.expired`, `approval.execution_started`, `approval.needs_attention`, `approval.executed`, `approval.failed` | System |
| `approval.listed`, `approval.viewed` | Administrators and auditors (as D10) |

Records hold IDs, action, amount, currency, states, codes and the attempt number. They never hold the reason or the note. Each is saved in the same transaction as its change.

**Staff history:** new internal case events `approval_requested`, `approval_decided` and `approval_finished`, with the request's ID and state. A rejection is recorded once, as `approval_decided`.

**Customers see:**
- the case status, including waiting for approval, as today;
- `refunded` on their own order once it is done;
- whatever staff write in a reply.

**Customers never see** the request, amount limits, reason, note, flags, failures, or who proposed or decided. A rejection appears only as the case returning to in progress, so staff should reply to explain it.

## 7. API

| Method and path | Who | Body |
|---|---|---|
| `POST /cases/{id}/approvals` | Assigned agent, manager | action, reason code, reason, case version |
| `GET /approvals` | Staff, as in section 2 | Filters: state, case. Paged, those that need attention first, then overdue |
| `GET /approvals/{id}` | Staff, as in section 2 | – |
| `POST /approvals/{id}/approve` | Manager, not the proposer | note, required if flagged |
| `POST /approvals/{id}/reject` | Manager, not the proposer | note, required |
| `POST /approvals/{id}/cancel` | Proposer, manager | – |

- Proposing changes the case status, so it needs the case version (R2). Decisions and cancelling need none: the inputs cannot change, and the state is checked under a lock.
- Reasons and notes are 1 to 1,000 characters, as for escalation.
- There is no route to run an action or to call the provider.
- Hidden and missing requests give the same 404. Customers always get 403.
- New 409 codes: `approval_open`, `already_decided`, `approval_expired`, `already_refunded`, `order_changed`, `proposer_not_eligible`. A request that fails its second check before running carries the reason as `failure_code`, for example `order_changed` or `approver_not_eligible`. New 403 code: `own_proposal`. New 422 codes: `amount_over_limit`, `unsupported_currency`, `not_refundable`, `case_without_order`.

After approving, the request itself makes the first attempt, so the manager usually sees `executed` at once (D29). A small **background worker** handles deadlines, retries and recovery. It is a CLI command in the same image, run as a new Docker Compose service. Deadlines are also checked on every decision, so a stopped worker can never let an expired request through.

## 8. Migration

**Yes, one is needed: `0004`.** The table from Phase 1 is only a foundation:

- its states are only pending, approved and rejected;
- its `decision_complete` rule demands a human decision-maker for every state except pending, so nothing could be cancelled or expire;
- it has no amount, deadline, attempt or result columns, and no unique indexes or triggers;
- `case_events` accepts only the known event types.

The migration will:

1. Extend `approval_requests` with those states, columns, checks, indexes and the trigger. The self-approval rule stays.
2. Create `simulated_refunds`, the simulated provider's records.
3. Allow the three new case event types.

No existing migration is edited. No code has ever written to `approval_requests`, so the upgrade stops if it finds rows, rather than guess their amounts and deadlines. The downgrade refuses to destroy approval records unless told to, as in 0003.

## 9. Build slices

Each is one commit with its own tests, and leaves everything working.

| # | Slice | Main tests |
|---|---|---|
| 1 | Migration 0004 and models | Upgrade, downgrade, every constraint, the trigger |
| 2 | `approval_policy.py`, pure like `case_policy.py`, and the settings | Every role, state, limit and window, including the exact boundaries |
| 3 | Propose, list, view, cancel, and the `approval_open` rule | Case status changes, hidden cases, outdated versions, two proposals at once, customer responses |
| 4 | Approve and reject | Own proposal, role lost while waiting, approve against reject, approve against cancel, two approvals at once |
| 5 | Run the refund with the simulated provider | Failed rechecks, temporary and final failures, a crash at each step, runs at the same time: always one refund |
| 6 | Background worker | Overdue, expiry at the boundary, retry, recovery, two workers at once |
| 7 | Tool layer: read or write, structured results, the tools in section 1 | Each tool gives the same permissions and errors as its service |
| 8 | README, SRS status, one full run in Docker | Propose, approve, restart during the run, exactly one refund |

## 10. Requirements

| Requirement | Slice |
|---|---|
| FR-005 waiting for approval | 3 to 6 |
| FR-026 read and write operations | 7 |
| FR-028 approval for sensitive operations | 3 to 5 |
| FR-029 structured results | 7 |
| FR-030 business actions audited | 3 to 6 |
| FR-032 managers see pending approvals | 3 |
| FR-033 approve or reject | 4 |
| FR-034 who and when | 1, 4 |
| FR-037 rejected requests never run | 4, 5 |
| FR-038 no duplicate execution | 1, 5, 6 |
| FR-039 timeouts and escalation | 6 |
| FR-048 policy checks | 2, 4, 5 |

**Not in this phase:** agents proposing actions, and pausing and resuming their workflows (Phase 6); notifications; screens; real payments; partial refunds.

## 11. Decisions needed

1. **Full refunds only?** Recommended: yes.
2. **Limits:** agents propose up to INR 10,000, managers propose and approve up to INR 50,000? Recommended: yes, as adjustable settings.
3. **Deadlines:** overdue after 24 hours, expired after 72, approved actions start within 24? Recommended: yes.
4. **Late returns and damage reports:** allowed, flagged, and approved only with a note? Recommended: yes. The policy asks for manual review, not refusal.
5. **Escalated cases with an open approval cannot change status until it is decided or cancelled?** Recommended: yes. This adds a rule to `case_policy.py`.
6. **Migration 0004 and a background worker service?** Recommended: yes. Without the worker, deadlines and crash recovery would depend on someone opening the request.

All six recommended answers were approved on 24 December 2026.
