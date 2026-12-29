/**
 * Accessibility of the states that the real API shows only rarely, with made-up answers.
 * All other states are checked where the other tests reach them.
 */
import type { Page } from '@playwright/test'
import {
  decision,
  DRAFT,
  draft,
  ME,
  note,
  noteList,
  page as casePage,
  working,
} from '../src/test/samples.ts'
import { expect, expectAccessible, signIn, test } from './app.ts'

const CASE = casePage().case.id
const DRAFTS = `/api/v1/cases/${CASE}/drafts`
const LONG = 'Averylongwordwithoutanyspaces'.repeat(4)

type Answer = { status?: number; json?: unknown; headers?: Record<string, string> } | 'lost' | 'never'
const refusal = (status: number, code: string, detail: string, headers = {}): Answer => ({
  status,
  headers,
  json: { code, detail },
})

/** Answers by `METHOD /path`, whatever the real API would say. Later calls replace earlier ones. */
async function answer(page: Page, answers: Record<string, Answer>) {
  for (const [name, reply] of Object.entries(answers)) {
    const [method, path] = name.split(' ')
    await page.route(
      (url) => url.pathname === path,
      async (route) => {
        if (route.request().method() !== method) return route.fallback()
        if (reply === 'never') return
        if (reply === 'lost') return route.abort()
        await route.fulfill({ status: reply.status ?? 200, headers: reply.headers, json: reply.json })
      },
    )
  }
}

const me = {
  json: { id: ME, email: 'agent@example.com', full_name: 'Synthetic Agent', roles: ['support_agent'] },
}
const mine = (changes = {}) => ({
  json: casePage({ assigned_to_user_id: ME, status: 'in_progress', version: 4, ...changes }),
})

/** Opens a case of the agent, with this draft or none. */
async function openCase(page: Page, found: ReturnType<typeof draft> | null, more: Record<string, Answer> = {}) {
  await answer(page, {
    'GET /api/v1/auth/me': me,
    [`GET /api/v1/cases/${CASE}`]: mine(),
    [`GET /api/v1/cases/${CASE}/notes`]: { json: noteList([note(1)]) },
    [`GET ${DRAFTS}`]: { json: { items: found ? [found] : [], total: found ? 1 : 0 } },
    [`GET ${DRAFTS}/${DRAFT}`]: { json: found },
    ...more,
  })
  await page.goto(`/cases/${CASE}`)
  await expect(page.getByRole('heading', { level: 1 })).toBeVisible()
}
const panel = (page: Page) => page.getByRole('region', { name: 'AI draft' })

const OUTDATED = ['case_closed', 'reassigned', 'new_message', 'order_changed', 'source_changed'] as const
const DRAFT_STATES: Record<string, [Parameters<typeof draft>[0], string]> = {
  working: [working, 'Working on it.'],
  failed: [
    { ...working, status: 'failed', message: 'The AI took too long.', failure_code: 'timeout' },
    'Ask again',
  ],
  outdated: [{ state: 'outdated', outdated_reasons: [...OUTDATED] }, 'There is a new message on the case.'],
  expired: [{ state: 'expired' }, 'This draft is too old to be used.'],
  'source replaced': [
    {
      outdated_reasons: ['source_changed'],
      citations: [{ ...draft().citations[0], available: false, title: null, quotation: null }],
    },
    'This source was replaced',
  ],
  'long texts': [
    {
      messages_left_out: true,
      summary: LONG,
      reply: { text: `${LONG}\n${LONG}`, decision: null },
      citations: [{ ...draft().citations[0], title: LONG, section: LONG, quotation: LONG }],
    },
    'The AI did not read its oldest messages.',
  ],
  'decided, and the texts are deleted': [
    {
      classification: { ...draft().classification!, decision: { ...decision, category: null, priority: null } },
      reply: {
        text: null,
        decision: {
          ...decision,
          note_id: null,
          text: null,
          confirmed_sentences_without_source: [],
          confirmed_new_sentences: [],
        },
      },
    },
    'The texts of this draft were deleted.',
  ],
}

for (const [name, [changes, words]] of Object.entries(DRAFT_STATES)) {
  test(`draft: ${name}`, async ({ page }) => {
    await openCase(page, draft(changes))
    await expect(panel(page)).toContainText(words)
    await expectAccessible(page)
  })
}

const REFUSALS: [string, Answer, string][] = [
  ['off', refusal(409, 'drafts_off', 'AI drafts are switched off.'), 'AI drafts are switched off.'],
  ['real customer', refusal(422, 'sample_data_only', 'Only sample cases.'), 'Only sample cases.'],
  ['limit', refusal(429, 'draft_limit_reached', 'Limit.', { 'Retry-After': '1800' }), 'in 30 minutes'],
  ['budget', refusal(503, 'draft_budget_reached', 'Used up.', { 'Retry-After': '7200' }), 'in 2 hours'],
  ['lost', 'lost', 'We do not know whether it worked.'],
  ['asking', 'never', 'Asking'],
]
for (const [name, reply, words] of REFUSALS) {
  test(`asking for a draft: ${name}`, async ({ page }) => {
    await openCase(page, null, { [`POST ${DRAFTS}`]: reply })
    await panel(page).getByRole('button', { name: 'Ask for a draft' }).click()
    await expect(panel(page)).toContainText(words)
    await expectAccessible(page)
  })
}

test('the draft and the messages: loading, and not loaded', async ({ page }) => {
  await openCase(page, null, {
    [`GET ${DRAFTS}`]: 'never',
    [`GET /api/v1/cases/${CASE}/notes`]: 'never',
  })
  await expect(panel(page)).toContainText('Loading the draft')
  await expect(page.getByText('Loading messages')).toBeAttached()
  await expectAccessible(page)
  const failed = { status: 500, json: { detail: 'x', code: 'error' } }
  await openCase(page, null, { [`GET ${DRAFTS}`]: failed, [`GET /api/v1/cases/${CASE}/notes`]: failed })
  await expect(panel(page)).toContainText('The draft could not be loaded.')
  await expect(page.getByText('The messages could not be loaded.')).toBeVisible()
  await expectAccessible(page)
})

const preview = {
  text: 'Thank you.',
  confirmation: 'x',
  warning: 'Nothing proves these sentences.',
  sentences_without_source: [
    { label: 'changed, lost its source', position: null, drafted_sentence: 2, text: null, drafted_text: 'You can return it within 30 days.', documents: ['Returns policy'] },
    { label: 'new, no source', position: 2, drafted_sentence: null, text: LONG, drafted_text: null, documents: [] },
  ],
}
const PREVIEW = `POST ${DRAFTS}/${DRAFT}/reply/preview`
const ACCEPT = `POST ${DRAFTS}/${DRAFT}/reply/accept`

async function edit(page: Page) {
  await panel(page).getByRole('button', { name: 'Edit and preview' }).click()
  await panel(page).getByRole('button', { name: 'Preview', exact: true }).click()
}

for (const [name, reply, words] of [
  ['with the line of sources', refusal(422, 'sources_not_editable', 'x'), 'Remove the line with the sources.'],
  ['lost', 'lost', 'The preview could not be loaded. Try again.'],
  ['loading', 'never', 'Loading the preview'],
] as [string, Answer, string][]) {
  test(`preview: ${name}`, async ({ page }) => {
    await openCase(page, draft(), { [PREVIEW]: reply })
    await edit(page)
    await expect(panel(page)).toContainText(words)
    await expectAccessible(page)
  })
}

test('preview: a sentence was left out', async ({ page }) => {
  await openCase(page, draft(), { [PREVIEW]: { json: preview } })
  await edit(page)
  await expect(panel(page)).toContainText('left out')
  await expect(panel(page).getByRole('heading', { name: '2 sentences have no source' })).toBeFocused()
  await expectAccessible(page)
})

for (const [name, reply, words] of [
  ['the case changed', refusal(409, 'stale_version', 'x'), 'The case changed meanwhile'],
  ['decided before', refusal(409, 'draft_already_decided', 'This part of the draft was already decided.'), 'already decided'],
  ['the text changed', refusal(422, 'source_loss_not_confirmed', 'x'), 'Check these sentences again.'],
  ['nobody knows', 'lost', 'We do not know whether it was sent.'],
  ['on its way', 'never', 'Sending to the customer'],
] as [string, Answer, string][]) {
  test(`sending: ${name}`, async ({ page }) => {
    await openCase(page, draft(), { [PREVIEW]: { json: preview }, [ACCEPT]: reply })
    await edit(page)
    await panel(page).getByRole('checkbox').check()
    await panel(page).getByRole('button', { name: 'Send to customer' }).click()
    await expect(panel(page)).toContainText(words)
    await expectAccessible(page)
  })
}

for (const [name, reply, words] of [
  ['another change', refusal(409, 'concurrent_update', 'x'), 'Nothing was saved. Try again.'],
  ['on its way', 'never', 'Saving for colleagues'],
] as [string, Answer, string][]) {
  test(`writing: ${name}`, async ({ page }) => {
    await openCase(page, null, { [`POST /api/v1/cases/${CASE}/internal-notes`]: reply })
    await page.getByLabel('Your note for colleagues').fill('A note')
    await page.getByRole('button', { name: 'Save for colleagues' }).click()
    await expect(page.getByRole('form', { name: 'Write' })).toContainText(words)
    await expectAccessible(page)
  })
}

test('a long case has a button for earlier messages', async ({ page }) => {
  const notes = Array.from({ length: 100 }, (_, n) => note(n))
  await openCase(page, null, { [`GET /api/v1/cases/${CASE}/notes`]: { json: { ...noteList(notes), total: 150 } } })
  await expect(page.getByRole('button', { name: 'Show earlier (50 of 50)' })).toBeVisible()
  await expectAccessible(page)
})

test('taking a case: on its way, and nobody knows', async ({ page }) => {
  const free = { assigned_to_user_id: null, team_id: CASE, status: 'open' }
  const claim = `POST /api/v1/cases/${CASE}/claim`
  await openCase(page, null, { [`GET /api/v1/cases/${CASE}`]: mine(free), [claim]: 'never' })
  await page.getByRole('button', { name: 'Take this case' }).click()
  await expect(page.getByRole('button', { name: 'Taking the case' })).toBeVisible()
  await expectAccessible(page)
  await openCase(page, null, { [`GET /api/v1/cases/${CASE}`]: mine(free), [claim]: 'lost' })
  await page.getByRole('button', { name: 'Take this case' }).click()
  await expect(page.getByText('so we do not know whether it worked')).toBeVisible()
  await expectAccessible(page)
})

test('the list: roles that do not go together, and a page that is empty by now', async ({ page }) => {
  await answer(page, {
    'GET /api/v1/auth/me': me,
    'GET /api/v1/cases': refusal(403, 'role_conflict', 'x'),
  })
  await page.goto('/cases')
  await expect(page.getByRole('alert')).toContainText('roles that do not go together')
  await expectAccessible(page)
  await answer(page, { 'GET /api/v1/cases': { json: { items: [], total: 60 } } })
  await page.goto('/cases?page=3')
  await expect(page.getByText('This page is empty by now.')).toBeVisible()
  await expectAccessible(page)
})

test('signing in: on its way, no answer, and the session ended', async ({ page }) => {
  await page.goto('/sign-in')
  await answer(page, { 'POST /api/v1/auth/session': 'never' })
  await signIn(page, 'agent')
  await expect(page.getByRole('button', { name: 'Signing in' })).toBeVisible()
  await expectAccessible(page)
  await page.reload()
  await answer(page, { 'POST /api/v1/auth/session': 'lost' })
  await signIn(page, 'agent')
  await expect(page.getByRole('alert')).toHaveText('Serviqra cannot be reached. Try again.')
  await expect(page.getByLabel('Email')).toHaveValue('agent@example.com')
  await expectAccessible(page)

  await openCase(page, null, { [`GET ${DRAFTS}`]: { status: 401, json: { detail: 'x' } } })
    .catch(() => undefined) // the sign-in may be there before the heading of the case
  await expect(page.getByText('Please sign in again.')).toBeVisible()
  await expectAccessible(page)
})

test('nothing answers: while loading, instead of a page, and when signing out', async ({ page }) => {
  await answer(page, { 'GET /api/v1/auth/me': 'never' })
  await page.goto('/cases')
  await expect(page.getByRole('status')).toHaveText('Loading')
  await expectAccessible(page)
  await answer(page, { 'GET /api/v1/auth/me': 'lost' })
  await page.goto('/cases')
  await expect(page.getByRole('heading', { name: 'Serviqra cannot be reached' })).toBeVisible()
  await expectAccessible(page)
  await openCase(page, null, { 'DELETE /api/v1/auth/session': 'lost' })
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('alert')).toContainText('You are still signed in')
  await expectAccessible(page)
})
