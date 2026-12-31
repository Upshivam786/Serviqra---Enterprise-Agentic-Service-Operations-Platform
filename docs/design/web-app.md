# Staff web app design: first version

**Status:** approved on 28 December 2026, with every recommended answer in section 11. The decisions are D83 to D89 in [SRS section 11](../requirements/SRS.md#decisions-on-the-web-app). Changing the status (section 4.5) was added later, on 31 December 2026 (D113).

**Goal:** a support agent signs in, opens a case, reads it, asks for an AI draft, checks and edits it, and decides. Until now this works only through the API.

**In this version:** sign-in, the case list, the case page with messages and notes, changing the status, and AI drafts.

**Not in this version:** screens for customers, assigning, escalation, opening a closed case again, refunds and approvals, documents, orders, administration, notifications, and other languages.

## 1. Principles

- **The API decides, the app shows.** Hiding a button is only a help. Every permission is checked by the API, as today.
- **Everything people or the AI wrote is plain text.** It is never shown as HTML or Markdown, and links in it are not clickable.
- **What the AI wrote is always marked,** and looks different from what a person wrote.
- **Nothing is sent by itself.** Only the button on the preview sends a reply, and it says that the customer will get it.
- **No text is lost.** After an error, or when the session ends, what the agent typed is still there.

## 2. Technology

The SRS names React with TypeScript. The skeleton in `frontend/` already uses them with Vite, and CI checks it with Oxlint and a build. This design keeps all of it.

The SRS named no library for the following. Approved with D87:

| Need | Library | Why |
|---|---|---|
| Addresses such as `/cases/{id}` | React Router | Links, the back button and reloading work |
| Reading and refreshing data | TanStack Query | Loading and error states, retries, and asking again while a draft is made |
| Types of the API | `openapi-typescript`, run in CI | A changed API breaks the build and not the screen |
| Unit tests | Vitest with `@vitest/browser-playwright`, and Testing Library | Use the settings of Vite |
| Browser tests | Playwright with axe | Real browsers, and automatic checks for accessibility |

No library for components and no global store: there are four screens.

## 3. Who sees what

The app is for staff. A customer who signs in reads "This app is for staff" and is signed out.

| | Support agent | Manager | Administrator, auditor |
|---|---|---|---|
| Case list | Cases assigned to them, and unassigned cases of their teams | All | All, audited |
| Case page, messages, internal notes | The same cases | All | All, audited |
| Write a reply or a note | Only on cases assigned to them | Yes | No |
| Change the status, resolve | Only on cases assigned to them, as the API allows | Yes, also escalated cases, and closing | No |
| Read drafts | On the cases they can see | All | All, audited |
| Ask for a draft, preview, accept, reject | Only on cases assigned to them | No | No |

These are the rules of the API today. For a case someone may not see, the API answers 404, and the app says "This case does not exist, or you may not see it."

## 4. Screens

### 4.1 Sign-in: `/sign-in`

```
+----------------------------------------------+
|                  Serviqra                    |
|  Email     [______________________________]  |
|  Password  [______________________________]  |
|            [ Sign in ]                       |
|  ! The email or password is not right.       |
+----------------------------------------------+
```

- **Who:** everyone.
- **Endpoints:** `POST /api/v1/auth/session`, which answers with the name and roles. After a reload, `GET /api/v1/auth/me`. `DELETE /api/v1/auth/session` signs out.
- Without a session, every page shows the sign-in at its own address, so people are back where they were.

| State | What is shown |
|---|---|
| Loading | The button reads "Signing in" and cannot be pressed twice |
| Empty | "Enter your email", next to the field |
| 401 | One message for both fields. It never says whether the email exists |
| 429 `sign_in_limit_reached` | "Too many failed sign-ins. Try again in 2 minutes.", from `Retry-After` |
| No network, 503 | "Serviqra cannot be reached. Try again." The email stays, the password is cleared |
| Session ended | "Please sign in again." Then back to the same page |

### 4.2 Case list: `/cases`

```
+------------------------------------------------------------------+
| Serviqra    Cases                        A. Agent   [ Sign out ] |
+------------------------------------------------------------------+
| ( Mine )  ( Unassigned in my teams )  ( All )     Status [ Any v]|
+------------------------------------------------------------------+
| Number     Subject                Status       Priority  Opened  |
| CASE-1042  Lost parcel            In progress  High      2 h ago |
| CASE-1039  Returning a kettle     Open         Low       1 d ago |
+------------------------------------------------------------------+
|                         1 to 50 of 214        [ Back ] [ Next ]  |
+------------------------------------------------------------------+
```

- **Who:** all staff. "All" means all that this person may see. "Mine" and "Unassigned" are for agents.
- **Endpoints:** `GET /api/v1/cases?limit&offset`, newest first. The filters `assigned` and `status` are M1. Customers may not use `assigned`, because it would tell them whether somebody has their case (D5).

| State | What is shown |
|---|---|
| Loading | Grey rows, and "Loading cases" for screen readers |
| Empty | "No case is assigned to you." With a filter: "No case matches", and a button that clears it |
| Error | "The cases could not be loaded", and "Try again". Rows already shown stay |
| 403 `role_conflict` | "Your account has roles that do not go together. Ask an administrator." |

### 4.3 Case page: `/cases/{id}`

```
+------------------------------------------------------------------+
| < Cases   CASE-1042  Lost parcel                                 |
| In progress | High | Refunds and returns | Assigned to you       |
+--------------------------------------+---------------------------+
| Description                          | AI draft                  |
|  The tracking says my parcel ...     |  (section 4.4)            |
|                                      |                           |
| Messages and notes                   |                           |
|  Customer 10:02                      |                           |
|   Is there any news?                 |                           |
|  [Internal] B. Boss 10:15            |                           |
|   Called the carrier.                |                           |
|                                      |                           |
| (o) Reply to customer                |                           |
| ( ) Internal note                    |                           |
| [__________________________________] |                           |
| [ Send to customer ]                 |                           |
+--------------------------------------+---------------------------+
| History (closed)                                               v |
+------------------------------------------------------------------+
```

- **Who:** staff who may see the case. The box for writing appears only for the assigned agent and managers, and not on a closed case.
- **Endpoints:** `GET /cases/{id}`, `GET /cases/{id}/notes`, `POST /cases/{id}/replies`, `POST /cases/{id}/internal-notes`. Both answers name the people in them (M2).
- **Reply or note:** they differ in colour, in label and in the words on the button ("Send to customer", "Save for colleagues"). A new page always starts with "Internal note", because that mistake is harmless.
- Notes come oldest first, at most 100 at once. The app loads the last page first, and "Show earlier" for the rest.

| State | What is shown |
|---|---|
| Loading | The heading first, then grey blocks |
| Empty | "No messages yet." The description is always there |
| 404 | "This case does not exist, or you may not see it." |
| 409 `case_closed` | "The case was closed meanwhile." The text stays, to be copied |
| 409 `concurrent_update` | "Nothing was saved. Try again." The text stays |
| 503, 5xx, or the answer is lost | "We do not know whether it was saved." The messages are loaded again before a second try. The same text sent again has the same key, so it is saved only once (M5) |
| The case is hidden or may not be written on any more | Says so. The text stays, to be copied |
| Session ended | After signing in again, the text is still there, for the same person only, and as an internal note |

### 4.4 AI draft, on the case page

**Asking**

```
| AI draft                              |
| The AI suggests. You decide.          |
| [ Ask for a draft ]                   |
```

```
| AI draft                              |
| Working on it. This can take up to    |
| 3 minutes. You can go on meanwhile.   |
```

**Reading and deciding**

```
| AI draft            Expires in 7 days |
| Summary (only for staff)              |
|  The parcel is lost ...               |
|---------------------------------------|
| Category  [ Refunds and returns  v ]  |
|  AI: the customer asks for money back |
| Priority  [ High                 v ]  |
| [ Accept ]  [ Reject ]                |
|---------------------------------------|
| Reply                                 |
|  1 Hello [name],                      |
|  2 You can ask for a refund.      (1) |
| Sources                               |
|  (1) Refund and returns policy, v1    |
|      "Refund requests for delayed..." |
| [ Edit and preview ]  [ Reject ]      |
```

**Editing and preview**, over the whole width:

```
+------------------------------------------------------------------+
| Your reply                       | What the customer will get    |
| [ Hello Asha,                  ] |  Hello Asha,                  |
| [ You can ask for a refund     ] |  You can ask for a refund     |
| [ within 60 days.              ] |  within 60 days.              |
| [ You also get a voucher.      ] |  You also get a voucher.      |
+------------------------------------------------------------------+
| ! 2 sentences have no source. Nothing proves them.               |
|                                                                  |
|   CHANGED, LOST ITS SOURCE   sentence 2                          |
|     Now:    You can ask for a refund within 60 days.             |
|     Before: You can ask for a refund.                            |
|     Source: Refund and returns policy                            |
|                                                                  |
|   NEW, NO SOURCE             sentence 3                          |
|     You also get a voucher.                                      |
|                                                                  |
|   [ ] I checked these 2 sentences, and they are right.           |
|                                                                  |
|   [ Back to the draft ]                    [ Send to customer ]  |
+------------------------------------------------------------------+
```

- **Who:** all staff who may read internal notes can read a draft. Only the assigned agent sees the buttons.
- **Endpoints**, all under `/api/v1/cases/{case_id}/drafts`: `POST`, `GET`, `GET /{id}`, `POST /{id}/classification/accept` and `/reject`, `POST /{id}/reply/preview`, `/accept` and `/reject`.
- **While it is made,** the app asks `GET /{id}` every 2 seconds, after 30 seconds every 5, and stops when the page is hidden. Only the page of the assigned agent does this. For others there is a button "Refresh", because each read by an administrator or auditor is recorded.
- **The two warnings** come from `sentences_without_source` in the preview, with exactly the words of the API: "new, no source" and "changed, lost its source". They differ in text and symbol, never only in colour. A sentence that was left out has the second label, and "Now: left out".
- **Confirming:** `confirmation` from the preview is valid for exactly that text. With every change of the text the preview is marked as old, the tick is taken away, and "Send to customer" waits for a new preview. The app never confirms by itself.
- **Accepting** sends the text, the case version and the confirmation. Category and reply are decided separately. There is no "accept all".
- **Rejecting** asks for one of the reasons of the API: wrong facts, wrong or missing source, misses the question, wrong tone, not needed.

| State | What is shown |
|---|---|
| Empty | "No draft yet", and the button for the assigned agent |
| Handover | The message of the API, such as "The company documents do not answer this. Please answer it yourself", with the summary, category and passages found. No reply |
| Failed | The message of the API, the parts that were finished, and "Ask again" |
| Outdated | Why, for example "The customer wrote again". Accepting is off. "Ask for a new draft" and "Reject" stay |
| A source was replaced | The reply cannot be accepted, the category can (D79) |
| 422 `source_loss_not_confirmed` | A new preview is loaded: "The text changed. Check these sentences again." |
| 422 `sources_not_editable` | "Remove the line with the sources. The app adds it." |
| 409 `stale_version` | The case is loaded again. The text stays, and a new preview is needed |
| 409 `draft_already_decided` | What was decided, and by whom |
| Sending, and the answer is lost | The case and the draft are loaded again. If exactly this text was sent, the app says so. If not: "We do not know whether it was sent." The text stays, and another try needs a new preview. The API sends the reply of a draft at most once |
| The draft cannot be used any more, while somebody is editing | Why. The changed text stays, to be copied |
| 409 `drafts_off`, 422 `sample_data_only` | The button is replaced by the reason |
| 429 `draft_limit_reached`, 503 `draft_budget_reached` | The message of the API, and when to try again, from `Retry-After` |

### 4.5 Changing the status, on the case page

Added on 31 December 2026 (D113), after the owner tried the app and could not finish a case.

```
| Change the status                                      |
| The customer sees the status.                          |
| [ Set to: Waiting for customer ]  [ Resolve the case ] |
```

```
| How was it solved?                                     |
| The customer can read this text. Write nothing that is |
| only for colleagues.                                   |
| [____________________________________________________] |
| [ Preview the summary ]  [ Do not resolve now ]        |
```

```
| The customer will read this. Resolve the case?         |
|  You got a new kettle.                                 |
| [ Change the text ]                                    |
| [ Yes, resolve and show it to the customer ]           |
```

- **Who:** the assigned agent and managers. The API says which changes it would accept from this person now: `status_changes` in the answer of `GET /cases/{id}`, worked out by the same rules as the change itself. So the app has no copy of the rules. The API still checks every change, and its rules are the same as before.
- **Endpoint:** `POST /cases/{id}/status`, with the version of the case that the person saw. For resolving and closing that is the version at the moment of the question.
- **Resolving** needs a summary, a preview and a confirmation. **Closing,** which only managers can do, asks once more, because the app cannot open a case again yet.
- **Not here:** escalating, assigning, opening a closed case again, and approvals. They stay in Phase 7b.

| State | What is shown |
|---|---|
| Nothing is allowed | Nothing |
| Empty or too long | The problem, next to the field. Nothing is sent |
| 409 `stale_version`, `concurrent_update` | "The case changed meanwhile, so nothing was saved. Read it again before you decide." The case is loaded again, and the text stays |
| The case cannot be resolved any more, or is hidden | Why. The summary stays, to be copied |
| The answer is lost | The case is loaded again. If its history has this change by this person, the app says so. If not: "We do not know whether it was saved." The text stays |
| Session ended | After signing in again, the summary is still there, for the same person only |

## 5. Missing in the API

| # | Missing | Proposal | Needed for |
|---|---|---|---|
| M1 | Filters of the case list: the API only pages | `GET /cases?assigned=me\|none&status=` within what the person may see | Case list |
| M2 | Names. Cases and notes hold only IDs. The customer's name can be read by an AI tool, but not through a route | `people` in the answer of `GET /cases/{id}` and `/notes`: ID, name and whether customer or staff, only for people of this case. The customer's name follows D37: agents of the queue do not get it | Case page |
| M3 | A session for browsers, and signing out | Section 6 | Sign-in |
| M4 | A limit on failed sign-ins | For each account and address together, with a wait that grows, and 429 with `Retry-After` (D90) | Sign-in |
| M5 | Protection against sending a reply twice | A header `Idempotency-Key`, with the rules of D36 | Replies outside a draft. Accepting a draft is already safe |
| M6 | When a draft expires. The rule of 7 days is only in the code | `expires_at` in the answer of a draft | AI draft |

All six are built.

Not missing: the app knows who is assigned from the case and `GET /auth/me`, so it can hide buttons without a new route.

## 6. Sign-in security

**For programs** the API returns a token in the body, valid for 30 minutes, with no way to renew or end it. A script on the page could read a token kept in the browser's storage.

**For browsers: a cookie that no script can read** (D83). It is built.

- `POST /auth/session` checks the password as today and sets a token as a cookie, of a kind that does not work in the header: `HttpOnly`, `Secure`, `SameSite=Strict`, `Path=/api`. The body holds no token. `DELETE /auth/session` removes it.
- **Requests from other sites:** on every changing request with the cookie, the API also checks that `Origin` is the address of the app, from the setting `WEB_ORIGIN`. The token in the `Authorization` header stays for other programs, and needs no such check.
- **Length:** 30 minutes, renewed while the person works, and at most 10 hours. Then they sign in again. Roles and blocked accounts already count at once, because the API reads them on every request.
- **Signing out** removes the cookie. A copied token would stay valid until it ends, at most 30 minutes. Ending it at once needs a list in the database, which can wait.

Also:

- App and API have the same address, because the API serves the app (D96). So no other site gets access and CORS stays off.
- A strict `Content-Security-Policy`: only own scripts, no inline scripts, no frames. Also `X-Content-Type-Options`, `Referrer-Policy: no-referrer`, and HTTPS only.
- Texts of cases are kept in memory only: not in the browser's storage, not in addresses, not in error reports. After signing out the memory is cleared.
- Answers of the API get `Cache-Control: no-store`, so the back button on a shared computer shows nothing.
- Packages have fixed versions with checksums, as the backend's.

## 7. Accessibility

Target: WCAG 2.2 AA.

- Everything works with the keyboard, in a sensible order, with a visible focus.
- Every field has a label. Errors stand next to the field and are read aloud.
- A finished draft, a new preview and an error are announced (`aria-live`), without moving the focus.
- After a preview with warnings, the focus goes to the heading of the warnings.
- Meaning is never shown only by colour. Contrast is at least 4.5 to 1.
- It works at 200% zoom and at a width of 320 pixels, where the draft comes below the messages.
- Times are shown in the person's zone, with the full date for screen readers.

## 8. Tests

| Kind | What it proves |
|---|---|
| Unit | The states of each screen; that a text changed after the preview cannot be sent; that `<script>` and links are shown as text |
| Contract | The types are made from `/openapi.json` in CI. A difference fails the build |
| Browser, against the real API with the fake model in Docker | Sign in, open a case, ask for a draft, edit it, see both warnings, confirm, send, and find exactly that text as the customer |
| Roles, in the browser | Agent, manager, auditor and customer see only what section 3 says |
| Security | The cookie cannot be read by scripts; a request from another site is refused; signing out clears everything |
| Accessibility | axe on every screen and state, also at 200% zoom and 320 pixels, and once by hand with a keyboard and a screen reader |

The browser tests run in Chromium, Firefox and WebKit, the engine of Safari. WebKit takes the cookie only over HTTPS, so its tests use HTTPS with a certificate made for them. This is not Safari itself.

No test calls a real model.

## 9. Build slices

Each is one pull request with its own tests.

| # | Slice | Changes the API |
|---|---|---|
| 1 (built) | Session cookie, signing out, limit on failed sign-ins (M3, M4) | Yes |
| 2 (built) | Frame of the app: addresses, types from the API, security headers, tests in CI, sign-in screen | No |
| 3 (built) | Case list with filters (M1) | Yes |
| 4 (built) | Case page, reading, with names (M2) | Yes |
| 5 (built) | Writing replies and internal notes (M5) | Yes |
| 6 (built) | Drafts: ask, wait, read, category and priority, reject (M6) | Yes |
| 7 (built) | Edit, preview, both warnings, confirm and send | No |
| 8 (built, except the test by hand) | All browser tests, accessibility by hand, serving the app from Docker (D96) | No |
| Later (built) | Changing the status, section 4.5 | Yes: `status_changes` |

The [test by hand](../testing/web-app-by-hand.md) with a keyboard and a screen reader is written, and waits for a person.

## 10. Place in the roadmap

The roadmap had the whole web app as Phase 7, after Phase 6, because its screens for acting agents need Phase 6. Nothing in this first version does: it needs only Phase 2 and the drafts of Phase 5, whose code is built.

**Approved (D84):** Phase 7 is split. This version becomes **Phase 7a** and comes after the measurements of Phase 5 (slice 10) and before Phase 6. The rest, with approvals, managers, customers, administration and agents that act, stays as **Phase 7b** after Phase 6.

- **For it:** people can try drafts, and their decisions show whether these help before agents may act. That is what the measuring of accepted, edited and rejected drafts was built for.
- **Against it:** Phase 6 starts later, and some screens will change when agents act.

## 11. Decisions

All were approved as recommended on 28 December 2026. For question 7, the name Serviqra and neutral colours are used for now.

1. **Session as a cookie that scripts cannot read?** Recommended: yes. Without it, everyone signs in again after each reload, or a token lies in the browser's storage.
2. **Phase 7a before Phase 6?** Recommended: yes (section 10).
3. **The API additions M1 to M6?** Recommended: all six.
4. **May agents take an unassigned case in this version?** Only the assigned agent can ask for a draft, and `POST /cases/{id}/claim` exists. Recommended: yes, one button on the case page, in slice 4.
5. **The libraries of section 2?** Recommended: yes. The SRS names only React and TypeScript.
6. **Longest session of 10 hours, and 30 minutes without work?** Recommended: yes, as settings.
7. **Name, logo and colours?** The roadmap asks you for them. Until then: the name Serviqra, and neutral colours with enough contrast.

## 12. Not verified

- No agent has tried these sketches. This was planned before slice 6 and is still open.
- Whether `Retry-After` and all messages of the API are clear enough for staff without changes.
- How long real drafts take. The waiting text assumes the limit of 3 minutes.
