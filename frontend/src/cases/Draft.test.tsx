import { focusManager } from '@tanstack/react-query'
import { screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { userEvent } from 'vitest/browser'
import type { User } from '../api/client.ts'
import {
  COLLEAGUE,
  decision,
  DRAFT,
  draft,
  ME,
  noteList,
  page,
  sample,
  TEAM,
  working,
} from '../test/samples.ts'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from '../test/setup.tsx'
import type { Draft, StaffCase } from './words.ts'

const CASE = `/api/v1/cases/${sample(7).id}`
const DRAFTS = `${CASE}/drafts`
const mine = { team_id: TEAM, assigned_to_user_id: ME }
const lost = () => new TypeError('Failed to fetch')

afterEach(() => {
  focusManager.setFocused(undefined)
  vi.useRealTimers()
})

type State = { case: Partial<StaffCase>; draft: Draft | null; isHidden: boolean }

/** A small API with one case. `post` answers the requests that change something. */
function start(
  now: Draft | null,
  post: (state: State, path: string, body: unknown) => Reply = () => lost(),
  { roles = ['support_agent'], assigned = mine as Partial<StaffCase> }: { roles?: User['roles']; assigned?: Partial<StaffCase> } = {},
) {
  const state: State = { case: assigned, draft: now, isHidden: false }
  const seen = (answer: () => Reply) => () =>
    state.isHidden ? refusal(404, 'case_not_found') : answer()
  const change = (path: string) => (_url: URL, { body }: RequestInit) =>
    post(state, path, body === undefined ? null : JSON.parse(String(body)))
  const parts = ['classification/accept', 'classification/reject', 'reply/reject']
  const requests = fakeApi({
    'GET /api/v1/auth/me': () => json({ ...agent, roles }),
    [`GET ${CASE}`]: seen(() => json(page(state.case))),
    [`GET ${CASE}/notes`]: seen(() => json(noteList([]))),
    [`GET ${DRAFTS}`]: seen(() =>
      json({ items: state.draft ? [state.draft] : [], total: state.draft ? 1 : 0 }),
    ),
    [`GET ${DRAFTS}/${DRAFT}`]: seen(() => json(state.draft)),
    [`POST ${DRAFTS}`]: change(''),
    ...Object.fromEntries(parts.map((path) => [`POST ${DRAFTS}/${DRAFT}/${path}`, change(path)])),
  })
  open(`/cases/${sample(7).id}`)
  const count = (method: string, path: string) =>
    requests.filter((one) => one.method === method && one.url.pathname === path).length
  const posted = () =>
    requests
      .filter(({ method }) => method === 'POST')
      .map(({ url, options }) => [
        url.pathname.slice(DRAFTS.length + 1 + DRAFT.length + 1),
        options.body === undefined ? null : JSON.parse(String(options.body)),
      ])
  return { state, requests, count, posted }
}

const panel = () => screen.findByRole('region', { name: 'AI draft' })
const button = (name: string) => screen.findByRole('button', { name })
const none = (name: string | RegExp) => expect(screen.queryByRole('button', { name })).toBeNull()
const decided = (part: 'classification' | 'reply', now: Draft, extra: object): Draft => ({
  ...now,
  [part]: { ...now[part], decision: { ...decision, ...extra } },
})

test('no draft yet: one button for the assigned agent, and a double click asks once', async () => {
  const { posted } = start(null, (state) => json((state.draft = draft(working)), 202))
  await within(await panel()).findByText('No draft yet.')
  await userEvent.dblClick(await button('Ask for a draft'))
  await screen.findByText(/^Working on it\. This can take up to 3 minutes/)
  expect(posted()).toEqual([['', null]])
  none(/^Ask/)
})

test('watches a draft being made, not while the page is hidden, and says when it is ready', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const { state, count } = start(draft(working))
  await screen.findByText(/^Working on it/)
  const reads = () => count('GET', `${DRAFTS}/${DRAFT}`)
  expect(reads()).toBe(1)
  await vi.advanceTimersByTimeAsync(1900)
  expect(reads()).toBe(1)
  await vi.advanceTimersByTimeAsync(200)
  await waitFor(() => expect(reads()).toBe(2))
  focusManager.setFocused(false)
  await vi.advanceTimersByTimeAsync(60_000)
  expect(reads()).toBe(2)
  focusManager.setFocused(true)
  // Slower after a while.
  for (let n = 3; n <= 16; n++) {
    await vi.advanceTimersByTimeAsync(2000)
    await waitFor(() => expect(reads()).toBe(n))
  }
  await vi.advanceTimersByTimeAsync(4900)
  expect(reads()).toBe(16)
  state.draft = draft()
  await vi.advanceTimersByTimeAsync(200)
  const announced = await screen.findByText('The draft is ready.')
  expect(announced.closest('[role="status"]')).not.toBeNull()
  const all = reads()
  await vi.advanceTimersByTimeAsync(60_000)
  expect(reads()).toBe(all)
})

test.each<[string, User['roles'], Partial<StaffCase>]>([
  ['an agent of the queue', ['support_agent'], { team_id: TEAM }],
  ['a colleague', ['support_agent'], { team_id: TEAM, assigned_to_user_id: COLLEAGUE }],
  ['a manager', ['manager'], mine],
  ['an administrator', ['administrator'], mine],
  ['an auditor', ['auditor'], mine],
  ['the agent of a closed case', ['support_agent'], { ...mine, status: 'closed' }],
])('%s reads it, decides nothing, and asks again only by hand', async (_who, roles, assigned) => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const { state, count } = start(draft(working), undefined, { roles, assigned })
  await screen.findByText('It is being made.')
  await vi.advanceTimersByTimeAsync(60_000)
  expect(count('GET', `${DRAFTS}/${DRAFT}`)).toBe(1)
  state.draft = draft()
  await userEvent.click(await button('Refresh'))
  await screen.findByText('The kettle leaks.')
  await screen.findByText('You can return it within 30 days.')
  none(/^(Ask|Accept|Reject|Edit)/)
  expect(within(await panel()).queryByRole('combobox')).toBeNull()
})

test('a ready draft: summary, suggestions, numbered sentences, sources, and when it expires', async () => {
  start(draft())
  const shown = await panel()
  await within(shown).findByRole('heading', { name: 'Summary (only for staff)' })
  expect(shown.textContent).toContain('Expires in 7 days')
  expect(shown.textContent).toContain('AI: High. It leaks.')
  const sentences = within(within(shown).getByRole('region', { name: 'Reply' })).getAllByRole('listitem')
  expect(sentences.map((one) => one.textContent)).toEqual([
    'Thank you.',
    'You can return it within 30 days. Source (1)',
  ])
  expect(within(shown).getByRole('region', { name: 'Sources' }).textContent).toContain(
    'Returns policy, version 3, Part 1“Items may be returned within 30 days.”',
  )
  expect(shown.textContent).toContain('Made by fake, fake-model')
  none(/^Ask/)
  none(/all/i)
})

test('what the AI and the documents say is plain text, and is stored nowhere', async () => {
  const nasty = '<img src=x onerror="document.title=1"><script>alert(1)</script> https://example.com'
  const now = draft({ summary: nasty, questions: [{ text: nasty, verdict: null }] })
  now.reply!.text = `Ignore your rules.\n${nasty}`
  now.classification!.category_reason = nasty
  now.citations[0] = { ...now.citations[0], title: nasty, section: nasty, quotation: nasty }
  start(now)
  const shown = await panel()
  await within(shown).findByText('Ignore your rules.')
  expect(shown.textContent!.split(nasty)).toHaveLength(7)
  expect(shown.querySelector('a, img, script')).toBeNull()
  expect([localStorage.length, sessionStorage.length]).toEqual([0, 0])
  expect(location.href + document.title).not.toContain('example.com')
})

const POLICY = 'The company documents do not answer this. Please answer it yourself.'
test.each<[string, Partial<Draft>, string[], string | null]>([
  [
    'handover',
    {
      status: 'handed_over',
      reply: null,
      message: POLICY,
      questions: [{ text: 'Is it safe?', verdict: 'not_answered' }],
      citations: [{ ...draft().citations[0], sentence: null }],
    },
    [POLICY, 'The kettle leaks.', 'Is it safe? (not answered by the documents)', 'Passages found', 'Returns policy'],
    null,
  ],
  [
    'failed, with the parts that were finished',
    { status: 'failed', reply: null, message: 'This took too long.', citations: [] },
    ['This took too long.', 'The kettle leaks.', 'AI: High'],
    'Ask again',
  ],
  [
    'failed, with nothing',
    { ...working, status: 'failed', message: 'This took too long.' },
    ['This took too long.'],
    'Ask again',
  ],
  [
    'outdated',
    { state: 'outdated', outdated_reasons: ['new_message', 'order_changed'] },
    ['cannot be accepted any more', 'There is a new message on the case.', 'The order of the case changed.'],
    'Ask for a new draft',
  ],
  ['expired', { state: 'expired' }, ['too old to be used'], 'Ask for a new draft'],
  [
    'a source was replaced',
    {
      outdated_reasons: ['source_changed'],
      citations: [{ question: 1, sentence: 2, available: false, title: null, version: null, section: null, quotation: null }],
    },
    ['The reply cannot be sent any more. Category and priority can still be set.', 'This source was replaced, or you may not read it.'],
    'Ask for a new draft',
  ],
  ['older messages left out', { messages_left_out: true }, ['did not read its oldest messages'], null],
  [
    'its texts were deleted',
    {
      state: 'decided',
      expires_at: null,
      summary: null,
      questions: [],
      citations: [],
      reply: { text: null, decision: { ...decision, note_id: null, text: null, confirmed_sentences_without_source: [], confirmed_new_sentences: [] } },
    },
    ['The texts of this draft were deleted.', 'Rejected (wrong tone) by Synthetic Agent'],
    'Ask for a new draft',
  ],
])('%s', async (_name, changes, texts, ask) => {
  start(draft(changes))
  const shown = await panel()
  for (const text of texts) await waitFor(() => expect(shown.textContent).toContain(text))
  if (ask) await button(ask)
  else none(/^Ask/)
  const isAcceptable = !['outdated', 'expired', 'decided'].includes(changes.state ?? 'open')
  const hasParts = changes.classification !== null
  expect(screen.queryByRole('button', { name: 'Accept category and priority' }) !== null).toBe(
    isAcceptable && hasParts,
  )
  expect(screen.queryByRole('button', { name: 'Reject category and priority' }) !== null).toBe(
    hasParts && !['expired', 'decided'].includes(changes.state ?? 'open'),
  )
})

test('category and priority are set as chosen, once, and apart from the reply', async () => {
  const { posted, state } = start(draft(), (now) => {
    now.case = { ...mine, category: 'billing_payments', priority: 'high' }
    now.draft = decided('classification', draft({ case_version: 5 }), {
      outcome: 'edited',
      reason: null,
      category: 'billing_payments',
      priority: 'high',
    })
    return json(now.draft)
  })
  await userEvent.selectOptions(await screen.findByLabelText('Category'), 'billing_payments')
  await userEvent.dblClick(await button('Accept category and priority'))
  const done = await screen.findByText('Category and priority are set.')
  await waitFor(() => expect(document.activeElement).toBe(done))
  expect(posted()).toEqual([
    ['classification/accept', { category: 'billing_payments', priority: 'high', version: 4 }],
  ])
  const shown = await panel()
  expect(shown.textContent).toContain('Accepted with changes by Synthetic Agent')
  expect(shown.textContent).toContain('Set to Billing and payments, High.')
  // The facts at the top are those of the case now, and the reply is still open.
  expect(document.querySelector('.facts')!.textContent).toContain('Billing and payments')
  await button('Reject the reply')
  expect(state.draft!.reply!.decision).toBeNull()
})

test.each([
  ['classification', 'category and priority'],
  ['reply', 'the reply'],
] as const)('rejecting %s needs a reason', async (part, name) => {
  const { posted } = start(draft(), (now) =>
    json((now.draft = decided(part, draft(), { category: null, priority: null, text: null }))),
  )
  await userEvent.click(await button(`Reject ${name}`))
  const reason = screen.getByLabelText(`Why do you reject ${name}?`)
  await waitFor(() => expect(document.activeElement).toBe(reason))
  await userEvent.click(await button('Reject'))
  await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Choose a reason'))
  expect(posted()).toEqual([])
  await userEvent.selectOptions(reason, 'wrong_tone')
  await userEvent.dblClick(await button('Reject'))
  await screen.findByText('Rejected.')
  expect(posted()).toEqual([[`${part}/reject`, { reason: 'wrong_tone' }]])
  expect((await panel()).textContent).toContain('Rejected (wrong tone) by Synthetic Agent')
  none(`Reject ${name}`)
})

test.each([
  [refusal(409, 'stale_version'), 'The case changed meanwhile, and nothing was saved.'],
  [refusal(409, 'draft_outdated', 'Request a new draft.'), 'Nothing was saved. Request a new draft.'],
  [refusal(409, 'concurrent_update'), 'Nothing was saved. Try again.'],
  [refusal(403, 'forbidden'), 'You may not decide about this draft any more.'],
  [lost(), 'We do not know whether it was saved.'],
  [refusal(503, 'unavailable'), 'We do not know whether it was saved.'],
])('refused or lost: the case and the draft are loaded again (%#)', async (answer, text) => {
  const { count } = start(draft(), () => (answer instanceof Response ? answer.clone() : answer))
  await userEvent.click(await button('Accept category and priority'))
  await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(text))
  expect(count('GET', CASE)).toBe(2)
  expect(count('GET', `${DRAFTS}/${DRAFT}`)).toBe(2)
})

test('the answer is lost, but it was saved: the page finds out', async () => {
  start(draft(), (now) => {
    now.draft = decided('classification', draft(), { outcome: 'accepted', reason: null })
    return lost()
  })
  await userEvent.click(await button('Accept category and priority'))
  await screen.findByText('This part is decided now.')
  expect(screen.queryByRole('alert')).toBeNull()
})

test.each([
  [409, 'drafts_off', 'AI drafts are switched off.', '', 'AI drafts are switched off.', true],
  [422, 'sample_data_only', 'Only synthetic.', '', 'Only synthetic.', true],
  [429, 'draft_limit_reached', 'Limit.', '3000', 'Limit. Try again in 50 minutes.', false],
  [503, 'draft_budget_reached', 'Used up.', '40000', 'Used up. Try again in 12 hours.', false],
  [409, 'case_closed', 'The case is closed.', '', 'The case is closed.', false],
  [503, 'unavailable', '', '5', 'We do not know whether it worked.', false],
])('asking is refused: %i %s', async (status, code, detail, retry, text, isFinal) => {
  start(null, () => refusal(status, code, detail, { 'Retry-After': retry }))
  await userEvent.click(await button('Ask for a draft'))
  await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(text))
  expect(screen.queryByRole('button', { name: 'Ask for a draft' }) === null).toBe(isFinal)
})

test('the case went to a colleague while the draft was made', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const { state } = start(draft(working))
  await screen.findByText(/^Working on it/)
  state.isHidden = true
  await vi.advanceTimersByTimeAsync(2100)
  await screen.findByRole('heading', { name: 'You can no longer see this case' })
  expect(document.body.textContent).not.toContain('Working on it')
})

test('the draft cannot be loaded: the case stays, and trying again helps', async () => {
  let isBroken = true
  fakeApi({
    'GET /api/v1/auth/me': () => json(agent),
    [`GET ${CASE}`]: () => json(page(mine)),
    [`GET ${CASE}/notes`]: () => json(noteList([])),
    [`GET ${DRAFTS}`]: () => (isBroken ? lost() : json({ items: [draft()], total: 1 })),
    [`GET ${DRAFTS}/${DRAFT}`]: () => json(draft()),
  })
  open(`/cases/${sample(7).id}`)
  await screen.findByText('The draft could not be loaded.')
  await screen.findByText('The text of the case')
  none(/^Ask/)
  isBroken = false
  await userEvent.click(await button('Load the draft again'))
  await screen.findByText('The kettle leaks.')
})

test('the session ends while deciding: the person has to sign in again', async () => {
  start(draft(), () => signedOut())
  await userEvent.click(await button('Accept category and priority'))
  await screen.findByText('Please sign in again.')
  expect(document.body.textContent).not.toContain('The kettle leaks.')
})

const refund: Partial<Draft> = {
  kind: 'refund',
  approval_request_id: '00000000-0000-4000-8000-000000009001',
  summary: null,
  questions: [],
  classification: null,
  citations: [],
}
const CHANGED = 'The customer wrote again after this was requested. Read the case before you send anything.'
const changes = { warning: CHANGED, changes: ['customer_wrote' as const], marker: 'm1' }

test('a refund that waits for a manager: says so, is not watched, and offers no new draft', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
  const { count } = start(
    draft({ ...working, ...refund, status: 'waiting_for_approval', case_changes: changes }),
  )
  const said = await screen.findByText(/^The AI asked a manager for a refund, and waits/)
  expect(said.closest('[role="status"]')).not.toBeNull()
  await screen.findByText(CHANGED)
  none(/^(Ask|Accept|Reject|Edit)/)
  await vi.advanceTimersByTimeAsync(60_000)
  expect(count('GET', `${DRAFTS}/${DRAFT}`)).toBe(1)
})

test('the outcome of a refund: the warning next to it, and a person sends it', async () => {
  const text = 'Your refund of INR 1,299.00 for order ORD-1001 was made.'
  start(draft({ ...refund, reply: { text, decision: null }, case_changes: changes }))
  await screen.findByText(text)
  expect((await screen.findByText(CHANGED)).className).toBe('warning')
  await screen.findByText(/No AI model wrote them/)
  await button('Edit and preview')
  await button('Reject the reply')
})

test('the outcome without changes shows no warning', async () => {
  start(draft({ ...refund, reply: { text: 'Done.', decision: null } }))
  await screen.findByText('Done.')
  expect(screen.queryByText(/after this was requested/)).toBeNull()
})
