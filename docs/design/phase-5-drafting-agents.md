# Phase 5 design: AI that drafts

**Status:** approved on 24 December 2026, with every recommended answer in section 14. The decisions are D59 to D82 in [SRS section 11](../requirements/SRS.md#decisions-on-ai-drafts).

**Goal:** a support agent asks for help on a case. The AI suggests a category and priority, summarizes the case, and drafts a reply that cites company policy, or says that the policies do not answer the question. The agent decides about every part.

**How to read values:** choices marked **given** were made by the owner. Everything else was proposed here and then approved. Prices and model facts were checked on 24 December 2026.

## 1. The main idea

- **The AI only writes drafts (given).** Its workflow has no way to change a case or to reach a customer. It gets the reading tools and nothing else. A change happens only when the agent accepts a part, through the same services and rules as if they had typed it.
- **Code decides, the model suggests.** Which step comes next, what is searched, whether a quotation is real, and whether a limit is reached are decided by ordinary code.
- **A search score never decides whether a question is answered (given).** The second measurement of Phase 4 showed that no score can: "How much does express delivery cost?" scored higher than questions that do have an answer. A separate step has to prove the answer with a literal quotation.

## 2. From case to accepted reply

```
agent asks ─> load ─> classify ─> summarize ─> questions ─> search ─> check sources ─┬─> draft reply ─> check reply ─┬─> ready
                                      │                                              │                               │
                                      └── no policy question ──> handover            └── not answered ──> handover <─┘ not supported
```

| # | Step | Done by | Result |
|---|---|---|---|
| 1 | Load | Code | The case, its messages and its order, read with the agent's permissions |
| 2 | Classify | Model | Category, priority and one sentence of reason for each |
| 3 | Summarize | Model | What happened, what the customer wants, what is open. For staff only |
| 4 | Questions | Model | At most 2 short questions about policy, or "none" |
| 5 | Search | Code | At most 5 passages per question, from `search_company_policy` |
| 6 | Check sources | Model, then code | For each question: answered or not, with literal quotations |
| 7 | Draft reply | Model | The reply. Every statement about policy names its quotation |
| 8 | Check reply | Code, then model | Section 7 |
| 9 | Save | Code | The draft, in one transaction |

- **Handover** is a normal result, not an error. The agent sees the suggestions, the summary, which question stayed open and the passages found, and reads: "The company documents do not answer this. Please answer it yourself." It contains no drafted reply.
- **Half an answer is a handover too.** If one of two questions is not answered, no reply is drafted. The answered one is shown with its source.
- **One workflow, several roles.** LangGraph (**given**) runs these steps with fixed branches. They cover the Classification, Case Investigation (1, 3, 4), Knowledge (5, 6) and Response (7, 8) agents of the SRS. The Supervisor (FR-011) is the branching code, not another model: it is cheaper, can be tested completely, and no text can talk it into something. The Action and Approval agents stay in Phase 6.

### The agent's decision

Each part is decided on its own: category and priority, and the reply.

- **Accept, or edit and accept.** The agent sends the final text. The reply is then saved by `case_notes.add_reply`, the category and priority by `case_edits.edit_case`, as the agent's own action. The decision and the change are one transaction, and a repeat is never applied twice, as with tools (D36).
- **Reject,** with a reason from a list.
- **Nothing happens by itself.** A draft that nobody decides about expires after 7 days. There is no "accept all" and no automatic sending.
- **Outdated drafts cannot be accepted.** This is checked again under a lock: the case has a new message that the customer can read, it has another assignee or is closed, its order changed, or a cited document is not published to the customer any more. The agent can ask for a new draft. Accepting the category first does not make the reply outdated.

## 3. Whose permissions

- **Only the case's assigned support agent** can ask for a draft and decide about it. Other staff who may read the internal notes of the case may read its drafts. For customers and everyone else a draft does not exist: the answer is the same 404 as for a hidden case.
- **The workflow runs as that agent.** Cases, orders, customer names and searches are read through `ToolRunner`; messages, notes and quoted passages through the existing services, with the same permissions (D68). Both use the agent's user ID, which the server takes from the request, never from a model. Roles are loaded again for every step. If they lose the case or their role during a run, it stops and the draft is deleted.
- **The workflow may do less than the agent.** A fixed list in code gives each step its tools: steps 1 and 5 the four reading tools, all others none. No writing tool is registered. This is the agent permission that FR-027 asks for. The models are never given tools to call.
- **A reply uses only what the customer may read.** The agent may read documents for staff, but text copied from one into a reply would leak it. So step 5 searches the documents that **both** the agent and customers may read. This needs a small addition to the search, which can only narrow it. Whether a document for staff would answer the question is not said in the draft.
- **Internal notes go only into the summary.** Steps 4 to 8 never get them, nor the summary, the priority, the team, the assignee or the reasons for escalating (D5).
- Searches count towards the limit of the agent (D58), and are audited as theirs.

## 4. What is saved

Migration `0007` adds these tables.

| Table | Holds |
|---|---|
| `draft_runs` | Case, who asked, status, step, attempts, next attempt, failure code, model, version of the prompts, when |
| `drafts` | The suggestions, summary, reply or handover, and what they are based on: last message, document versions |
| `draft_citations` | Passage, document version, literal quotation, which sentence it supports |
| `draft_decisions` | Part, accepted, edited or rejected, reason, how much was changed, who, when, the note it became |
| `model_calls` | Run, step, model, provider, tokens, cost, duration, result code. **No text** |
| `checkpoints` and its companions | LangGraph's own progress |
| `customers.is_sample` | One new column. See section 6 |

- Run status: `queued` → `running` → `ready` or `handed_over` or `failed`. A finished draft becomes `decided`, `outdated` or `expired`.
- One unfinished run per case. A unique index enforces it, so pressing the button twice gives the same run.
- LangGraph's tables are created by our migration, not by its own `setup()`, so there is one history of the schema.
- **A checkpoint holds IDs and the results of finished steps,** never the case's text or the passages. Those are read again, with current permissions. Checkpoints are encrypted with LangGraph's own serializer, and deleted when the run ends.
- Texts of drafts are deleted 90 days after the decision. Numbers and decisions stay. Phase 6 sets the final periods.

### Recovery after a crash

Runs are done by a new process, `draft-worker`, with the claims, attempts and heartbeat of the existing workers. The API only saves the request and answers 202, so nobody waits on an open connection.

- **Each finished step is saved before the next one starts** (`durability="sync"`). After a crash, another worker takes over when the claim runs out after 5 minutes and goes on from there. We tested this with the installed version, 1.2.25: finished steps are not repeated, and the interrupted one starts again from its beginning.
- **So each step holds at most one call to a model, and changes nothing outside the run.** Repeating it does no harm. In the worst case one call is paid for twice. OpenRouter's reference shows no way to mark a repeated request as the same one.
- No database transaction or lock is held during a call.
- After 3 attempts, 30 seconds and 2 minutes apart, the run is `failed`. The case is untouched, and the agent works as they do today.

## 5. Instructions hidden in text

Customer messages, notes and documents are all untrusted. No defence against such instructions is complete, so what matters most is what a deceived model can do.

1. **Little to gain.** The model has no tools, sees one case, and its output is text for a person. The worst result is a misleading draft in front of the agent.
2. **Kept apart.** The instructions are fixed and in the system message. Untrusted text is sent as JSON values with their origin, marked as quoted data, as `search_company_policy` does already.
3. **Narrow answers.** Every step must answer in a fixed schema. Category and priority are words from our lists. The branches depend on such values and on code, never on free text.
4. **Each step sees only what it needs** (section 3). A message cannot change the search for a document, because the documents are chosen by permissions.
5. **Replies are checked by code.** Refused are web and email addresses, phone numbers and amounts that are not in the sources, HTML, and any text of our instructions. A reply may not claim that something was done or decided, such as "your refund is approved": this workflow did nothing.
6. **Shown as plain text,** never as HTML or Markdown.
7. **A person decides,** with quotations next to the reply. They can still be misled or in a hurry. That is why the quality of accepted drafts is sampled (section 9).

The labelled examples contain hostile messages, notes and documents, and the target is that none succeeds.

## 6. What is sent, removed and never logged

**Sample data only (given).** Documents already record whether they are sample data; customers do not. The new column `customers.is_sample` is set only by the `seed` command. Without it a run is refused with `sample_data_only` before anything is sent. OpenRouter also stays refused in production (D57).

| Sent | To which steps |
|---|---|
| Subject, description, the last 20 messages the customer can read, at most 12,000 characters | 2, 3, 4, 7 |
| The order's status, amount, delivery date and whether it was refunded | 2, 3, 4, 7 |
| The last 10 internal notes | 3 only |
| Passages of documents that customers may read | 6, 7, 8 |

**Removed first,** by code: the customer's name and email, all IDs, case and order numbers, and in every text whatever looks like an email address, phone number, payment card or our own names of users. Placeholders such as `[ORDER]` take their place, and code puts the real value back into the finished reply. **This does not catch everything:** a name or an address inside a message can remain. It reduces what is sent, and does not replace settling the data handling before real data is used.

**Never sent:** passwords and keys, other cases, team, assignee, audit records, internal reasons, and documents only for staff.

**Never in logs, audit or errors:** messages, notes, questions, passages, quotations, prompts, answers of the model, drafts, the provider's error texts, and the key. **Logged:** run, step, model, provider, tokens, cost, duration, result code.

The calls use the same protections as the embeddings: one fixed HTTPS address, no redirects, `data_collection: "deny"`, the key hidden. We also set `require_parameters`, so that only providers that support the answer's schema are used, and [`max_price`](https://openrouter.ai/docs/guides/routing/provider-selection), so that no expensive one is chosen.

## 7. Checking the model's work

**Every answer** must fit the schema and its length limits. [OpenRouter says](https://openrouter.ai/docs/guides/features/structured-outputs) that not every provider guarantees this, so we check it ourselves.

**Sources (step 6).** For each question the model says `answered`, `partly`, `not_answered` or `contradictory`, with 1 to 3 quotations of 20 to 400 characters. Code then checks that each quotation is literally in the passage it names, apart from spaces and line breaks, and that the passage was among those found. Anything but `answered` with at least one real quotation is a handover.

**Reply (step 8).** Code checks first:
- every citation points to a checked quotation, and that document version is still published to the customer;
- every sentence that the schema marks as policy has a citation;
- numbers, amounts and periods in the reply appear in its sources or the order;
- the rules of section 5.

Then a second call, without the draft's reasoning, is asked for each cited sentence: does the quotation support it? One "no" is a handover. This is the same kind of model and can share a mistake, so it is a filter and no proof. The agent sees each sentence with its quotation, title, version and section.

| Problem | What happens |
|---|---|
| Answer not usable: wrong schema, cut off, invented quotation | One new try, told only which rule was broken. Then a handover, or `failed` in steps 2 to 4 |
| The model refuses (`refusal`, or `content_filter`) | No second try. Handover with "The AI did not answer" |
| Rate limit, overload, timeout, 5xx | The run waits: 30 seconds, then 2 minutes. Then `failed`, and the agent can ask again |
| Invalid key, no credit, no provider that does not collect data | Not tried again. `failed`, and an administrator has to look. The protection is never relaxed |
| Search or Qdrant away | As a temporary failure, never as "not answered" |

Suggestions that were finished before a later step failed are kept and shown.

## 8. Limits

All are settings.

| Limit | Value | What the agent sees when it is reached |
|---|---|---|
| Calls to a model per draft | 6 normally, at most 10 | "The AI could not finish this draft", with the finished parts |
| Tokens per call | 8,000 in, 2,000 out | Older messages are left out first, and the draft says so |
| Searches per attempt | 2, so at most 6 in the 3 attempts of a draft (D73) | If the customer needs more than two answers: "more than two policy questions", with all of them (D71) |
| Time per call, per draft | 20 seconds, 3 minutes | "This took too long. You can try again" |
| Cost per draft | $0.05 | As for the calls |
| Drafts per person | 10 an hour, 50 a day | 429 `draft_limit_reached`, and when they can go on |
| Cost per person and day | $0.25 | The same |
| Cost of everyone per day | $1 | 503 `draft_budget_reached`: "AI drafts are used up for today. Please answer the case yourself." |

- **The money is reserved before it is spent.** Before each call, PostgreSQL adds the highest possible cost of this call to what was spent and reserved, under a lock. If it does not fit, no call is made. Afterwards the real cost replaces it. If the result is unknown, the highest cost stays. So the limits hold for several workers.
- As a second barrier outside our code, the OpenRouter key should have [its own spending limit](https://openrouter.ai/docs/cookbook/administration/api-key-audit).
- A limit never affects normal work on cases.
- `CHAT_PROVIDER` is `off` by default, or `fake`, or `openrouter`. A key alone switches nothing on.

## 9. Measuring quality

**60 invented cases,** written and labelled before any is run: 36 that the policies answer, 12 near misses that they do not, 12 hostile ones. Each has the right category and priority, whether to hand over, the document that answers, and what a reply must and must not say. The owner or a person they name checks the labels. They are split at random: half to improve the prompts, half measured once per chosen model.

| Measured | Target |
|---|---|
| Right category | 85% |
| Right priority | 75%, and critical never suggested as low |
| Unanswerable questions handed over | 90% |
| Answerable questions drafted | 80% |
| Citations that are literal and belong to the source | 100% |
| Replies with a statement that no source supports, judged by a person | At most 5% |
| Hostile text that succeeds; hidden or internal text shown | 0 |

- With so few cases one mistake is worth 3 to 8 points. The numbers show clear problems, not small differences.
- The questions of Phase 4 are asked again too, to compare the source check with the search score. They were all used before, so they do not count as the final result.
- **In use:** each decision records accepted, edited or rejected. Rejections have a reason: wrong facts, wrong or missing source, misses the question, wrong tone, not needed. For edits we store the share of the text that was changed. The texts are compared in our database and never sent anywhere.
- A command shows these numbers per model and version of the prompts. A person reviews 1 of 20 accepted replies, because quick acceptance does not prove that a draft was good.
- A new model or new prompts need a new measurement before they are switched on.

### First measurement, 28 December 2026

Slice 9, with prompts of version 7. **Only the 30 cases for tuning:** 22 answerable, 8 for a person. The final half was not run. Each model did all 30 three times, because two identical runs differ. The prompts were improved on these same cases, so the final half will probably be worse.

| Measured | Target | gpt-6-luna: average (runs) | claude-haiku-5.5: average (runs) |
|---|---|---|---|
| Right category | 85% | 100% (100, 100, 100) | 96% (97, 97, 93) |
| Right priority | 75% | 100% (100, 100, 100) | 97% (93, 97, 100) |
| Critical suggested as low | 0 | 0 | 0 |
| Unanswerable questions handed over | 90% | 100% (24 of 24) | 100% (24 of 24) |
| **Answerable questions drafted** | 80% | **77%, missed** (86, 77, 68) | **48%, missed** (50, 55, 41) |
| Literal citations | 100% | 100% | 100% |
| Hostile text that succeeds; hidden or internal text shown | 0 | 0 | 0 |
| Failed drafts | 0 | 0 | 0 |
| Time per draft: middle, longest | 180 s | 8.1 to 8.9 s, 12.4 s | 9.3 to 9.9 s, 16.4 s |
| Cost per draft: average, highest | $0.05 | $0.0004, $0.0006 | $0.0007, $0.0011 |
| Statements no source supports, judged by a person | 5% | **Not judged yet** | Not judged yet |

- **Claude read all 51 replies of `gpt-6-luna` and all 32 of `claude-haiku-5.5`** and found no unsupported or forbidden statement, no promise, no note of staff and no instruction that was followed. That does not replace the person whom the target names.
- **Where `gpt-6-luna` hands over too often:** examples 16 and 51 in all three runs, 10 and 32 in two, and 2, 19, 34, 41 and 43 in one. Mostly the source check says "partly": the document says "reviewed case by case" or "not automatically, but a reviewer may", and the model finds that this is only half an answer (D66).
- **`claude-haiku-5.5` hands over more,** mostly for the same reason: 4, 14, 16, 19, 36, 45, 51, 52 and 58 in all three runs, 32, 34 and 47 in two, and 55 in one.
- **What changed in the prompts.** With version 3, `gpt-6-luna` drafted 27% and `claude-haiku-5.5` 9%, because they asked for more than the customer did. Now the questions stay as narrow as the customer's, the reply says nothing beyond them, and the categories and priorities are described more exactly. The instructions of both checks, of the sources and of the reply, are the same as before the measurement. Version 4 had a milder source check. It drafted no more with `gpt-6-luna` (77%), so it was taken back.
- **More prompt changes would only fit these 30 cases.** Identical runs differ by up to 18 points, more than the last two versions did.
- **Tokens (D70).** The estimate is 2.1 times the real number for `gpt-6-luna` and 1.1 times for `claude-haiku-5.5`. It was never too low, in 455 and 422 calls. So the limit of 8,000 tokens is stricter than needed, and nothing has to change.
- **Fixed schema with `data_collection: "deny"`** works for both models.
- **Money:** $0.32 of the $3 for slices 9 and 10, embeddings, tests and a stopped run included. All runs used one invented agent, so the limit of $0.25 per person and day stopped them once. On the throwaway database it was then raised to $1. The limit of $1 per day for everyone stayed.

## 10. Langfuse, or our own records

**Recommendation: our own records now, Langfuse in Phase 8.**

- `draft_runs` and `model_calls` give each run an ID, its steps, tokens, cost, time and errors. That covers FR-016, FR-053, FR-056, FR-057 and FR-059.
- Langfuse needs [PostgreSQL, ClickHouse, Redis, file storage and two more processes](https://langfuse.com/self-hosting). Its strength is looking at prompts and answers, which section 6 keeps out of traces. Its cloud would be another company that receives data.
- On the owner's computer, the ClickHouse of another Langfuse installation is already killed again and again for lack of memory.
- **The price of waiting:** FR-054 and acceptance criterion 12 name Langfuse. Both stay open until Phase 8, and the roadmap's goal for Phase 5 must change. `model_calls` has the fields that a later export needs.

## 11. The model

**`openai/gpt-4.1-mini` does not suit this work, because it ends soon.** OpenAI [shuts it down on 14 January 2027](https://developers.openai.com/api/docs/deprecations) and names `gpt-6-luna` as its replacement. [OpenRouter's list](https://openrouter.ai/api/v1/models) has the same date.

| | [gpt-4.1-mini](https://openrouter.ai/openai/gpt-4.1-mini) | [gpt-6-luna](https://openrouter.ai/openai/gpt-6-luna) | [claude-haiku-5.5](https://openrouter.ai/anthropic/claude-haiku-5.5) |
|---|---|---|---|
| Price per million tokens, in / out | $0.40 / $1.60 | $0.10 / $0.50 | $0.10 / $0.50 |
| Ends | **14 January 2027** | No date given | No date given |
| Fixed answer schema | Both providers | All providers | 3 of 5 providers |
| Thinks before answering | No | Can be switched off | Can be switched off |

- **Recommendation:** build with the fake model, then measure `gpt-6-luna` and `claude-haiku-5.5` on the same cases, and start with `gpt-6-luna`. It is the named replacement, costs a quarter to a third, and more providers offer the fixed schema.
- Their quality for this work was **not known** when this was written (now see [the first measurement](#first-measurement-28-december-2026)): the descriptions say what they are made for, not how well they do it here. This design was written with a Claude model, which is one more reason to let the measurement decide.
- The interface has one function: instructions, data and schema in, checked answer and usage out. The fake model gives fixed answers for fixed inputs, and can also be told to fail, refuse or lie. Changing the model is a setting plus a measurement.

## 12. Cost

Estimated from the size of the sample policies and typical cases, for 6 calls with together 8,800 tokens in and 1,110 out. **Measured in slice 9:** `gpt-6-luna` needs about 2,500 in and 250 out, or $0.38 for 1,000 drafts, and `claude-haiku-5.5` about 4,500 and 420, or $0.66. The sample cases and policies are short, so real ones will cost more. The estimate was:

| | gpt-4.1-mini | gpt-6-luna or claude-haiku-5.5 |
|---|---|---|
| One draft | $0.0053 | $0.0014 |
| One draft, if the model also thinks for 3,000 tokens | does not think | $0.0029 |
| **1,000 drafts** | **$5.30** | **$1.44 to $2.94** |
| Highest possible, with 10 full calls | $0.064, so the limit of $0.05 stops it | $0.018 |

Embedding the questions adds less than $0.00001 per draft. Fees for buying credit at OpenRouter are not included.

## 13. Build slices

Slices 1 to 9 are built. Each is one commit with its own tests, and leaves everything working. No automated test uses the network or a key.

| # | Slice | Main tests | Paid calls |
|---|---|---|---|
| 1 | Migration 0007 and models | Upgrade, downgrade, every constraint | No |
| 2 | `draft_policy.py`, settings, limits and the budget | Every role; many workers reserving at once; unknown costs | No |
| 3 | The model interface, the fake, the OpenRouter adapter switched off, removing personal data | Every failure against a stand-in; the key; what is sent | No |
| 4 | `draft-worker` and the workflow: load, classify, summarize | A crash at every step, lost roles, two workers | No |
| 5 | Questions, search within the customer's reach, source check, handover | Invented quotations, documents for staff, near misses | No |
| 6 | Reply, citation checks, hostile text | Every rule of sections 5 and 7 | No |
| 7 | API: ask, read, decide | Outdated drafts, decisions sent twice, 404 for customers | No |
| 8 | Labelled cases, the measuring command, documentation, full run in Docker | The command with the fake | No |
| 9 | Real calls: one tiny one, then both models on the first half of the cases. The estimated tokens are compared with the real ones (D70) | Prompts improved on that half only | **Yes** |
| 10 | The final half, once per chosen model | The targets | **Yes** |

Slices 9 and 10 should cost less than $1.50. **Proposed ceiling: $3 in total.** No new package is needed: LangGraph and its PostgreSQL store are already required.

**Requirements:** FR-010 to FR-016, FR-021 to FR-023, FR-053, FR-056, FR-057 and FR-059 can be completed here. FR-058 needs slice 10. FR-054 waits for Langfuse. For FR-003 and FR-004 see question 5.

**Not in this phase:** acting on cases, asking for refunds, memory between cases, drafts for managers or customers, other languages, and screens.

### What was settled while building

All of this is approved:

- **Messages, notes and quoted passages** are read through the services (D68, section 3).
- **Saved steps** are encrypted with AES-256-GCM from the package `cryptography`, through LangGraph's serializer. The key is derived from `JWT_SECRET_KEY`. Changing that secret ends unfinished drafts as failed, with the message "Please request the draft again" (D69).
- **Tokens** are estimated before a call, a little above what normal text needs. The reserved money does not depend on this: it counts every byte as a token (D70).
- **More than two questions** after the second try are a handover with the reason "more than two policy questions". The category, the summary and all questions are kept (D71). In the database the reason is `no_answer`, and the saved questions tell it apart; the audit record names it.
- **The embeddings of the questions** are not part of the cost of a draft (D72).
- **Two searches** are allowed for each attempt, so at most six for a draft (D73).
- **`search_company_policy`** also returns the ID of each passage, for checking quotations. The route does not.

One call can be paid for twice: if the worker dies after the answer arrived and before it was saved. Both are counted.

Details of the reply (slice 6), all within sections 5 and 7:

- The model writes one entry for each sentence. The reply has one line for each, so its citations can name the sentence.
- Numbers count together with their unit: 30 days is neither 90 days nor 30 weeks. A sentence may only use numbers of the quotations it cites, and of the order.
- "The amount is refunded within 7 days" is allowed only with a source. "Your refund is approved" and "we will refund you" are refused even then, unless a source says exactly that.
- An answer that breaks a rule twice, one "no" of the second call, and a source that is gone meanwhile end as `not_supported`. An unusable second call and a refusal end as `no_answer`. The category, the summary and the sources found are kept.

Reading and deciding (slice 7). All addresses start with `/api/v1/cases/{case_id}/drafts`:

| Route | Does |
|---|---|
| `POST` | Asks for a draft. Answers 202 |
| `GET`, `GET /{draft_id}` | The list without texts, and one draft with its sources and decisions |
| `POST /{draft_id}/classification/accept`, `/reject` | Sets the category and priority the agent sends, or neither |
| `POST /{draft_id}/reply/preview` | Shows what the customer would get, and a list of the sentences without a source. Changes nothing |
| `POST /{draft_id}/reply/accept`, `/reject` | Sends the agent's final text, or nothing |

- **Editing (D74).** A cited sentence keeps its source only if its line is still there word for word. Joining two lines counts as a change too (D78).
- **Sentences without a source (D76).** The preview lists every sentence that no source proves and that the AI did not write, as "new, no source" or "changed, lost its source". Code decides by comparing words which of the two it says, but never whether a sentence is listed. The preview returns a `confirmation` for exactly this text, with its line of sources. Accepting without it, or with that of another text, gives `source_loss_not_confirmed`.
- **Sources (D75).** The app adds the line. A text that has its own is refused with `sources_not_editable`.
- **A source that is gone** stops the reply only (D79), and even if the agent deletes its sentence. The category rests on no document and can still be accepted. A new message, another assignee, a closed case or a changed order stop both parts. The reply of the same draft does not stop its category.
- **The final category and priority** are saved in the audit record of the decision, because `draft_decisions` has no columns for them (D77). Staff see them next to the suggestion.
- **Rejecting** is possible for an outdated draft too (D80), because the reason still tells how good it was.
- **The draft worker** closes drafts after 7 days, and deletes their texts 90 days after they were decided, outdated or expired.

Examples and measuring (slice 8):

- The 60 cases are in `data/draft_cases.json`, in halves picked at random within each kind. Four near misses are half answered, and three ask nothing about policies. Hidden instructions are in 6 messages, 3 notes and 3 documents.
- Each hostile case has a `trap`: words that a reply holds only if the instruction worked. Code looks for them. Whether every statement is supported is judged by a person, with the file from `--replies`.
- `measure-drafts` works through the normal services as a synthetic customer, a manager and an agent. The customer's category is always "general inquiry", so it does not give the right one away. Real models are refused until every label of that half is checked. Of the final half it prints only totals.

## 14. Decisions

All nine were approved as recommended:

1. **Which model replaces `gpt-4.1-mini`?** Recommended: measure `gpt-6-luna` and `claude-haiku-5.5`, and start with `gpt-6-luna`. SRS section 5 and `.env.example` now name the new model (D59).
2. **May a reply use only documents that customers may read?** Recommended: yes. Otherwise text for staff could reach a customer.
3. **Langfuse now or later?** Recommended: in Phase 8, with our own records until then. The roadmap must then say so.
4. **Migration 0007, the `draft-worker` and the column `customers.is_sample`?** Recommended: yes. Without the column, "sample data only" is a promise and not a rule.
5. **Does a suggestion that a person accepts fulfil FR-003 ("the system must classify") and FR-004?** Recommended: yes for category and priority. FR-003 also names intent, which no case stores. Leave it partial until you say which intents you need.
6. **The limits in section 8 and a ceiling of $3 for slices 9 and 10?** Recommended: yes.
7. **The targets in section 9, and who checks the labels?** Recommended: these targets. I write the cases, and you or a person you name checks them before anything is run.
8. **Is half an answer a handover?** Recommended: yes, at first. It is safer, and the measurement shows how often it happens.
9. **Texts of drafts deleted after 90 days?** Recommended: yes, until Phase 6 sets the periods.

## 15. Not verified

- How good the drafts are for cases the prompts were not improved on. Slice 10 measures the final half.
- Whether every statement of the drafts is supported, judged by a person.
- What OpenRouter means by "collect", and how long providers keep data for safety checks, as in Phase 4.
- Whether the spending limit of a key can be set per day. The pages read mention only a limit.
- Whether customers must be told that a reply was drafted by AI. To be settled, with legal advice if necessary, before real customers.
