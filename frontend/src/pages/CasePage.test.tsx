import { screen, waitFor, within } from '@testing-library/react'
import { expect, test } from 'vitest'
import { userEvent } from 'vitest/browser'
import type { User } from '../api/client.ts'
import type { CasePage } from '../cases/words.ts'
import { COLLEAGUE, CUSTOMER, event, ME, note, noteList, page, people, sample, TEAM } from '../test/samples.ts'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from '../test/setup.tsx'

const ID = sample(7).id
const CASE = `GET /api/v1/cases/${ID}`
const NOTES = `GET /api/v1/cases/${ID}/notes`
const CLAIM = `POST /api/v1/cases/${ID}/claim`
const queued = { team_id: TEAM }
const mine = { team_id: TEAM, assigned_to_user_id: ME }

function start(
  answers: Record<string, (url: URL) => Reply> = {},
  roles: User['roles'] = ['support_agent'],
) {
  const requests = fakeApi({
    'GET /api/v1/auth/me': () => json({ ...agent, roles }),
    [CASE]: () => json(page(mine)),
    [NOTES]: () => json(noteList([])),
    ...answers,
  })
  const client = open(`/cases/${ID}`)
  const asked = (method: string, path = '') =>
    requests
      .filter((one) => one.method === method && one.url.pathname === `/api/v1/cases/${ID}${path}`)
      .map(({ url }) => url.search)
  return { client, asked }
}

const fact = (name: string) => screen.getByText(name, { selector: 'dt' }).nextSibling!.textContent

test('shows the case, who is on it, and what was written', async () => {
  const notes = [
    note(1),
    note(2, { author_user_id: ME }),
    note(3, { author_user_id: COLLEAGUE, visibility: 'internal' }),
  ]
  start({ [NOTES]: () => json(noteList(notes)) })
  const heading = await screen.findByRole('heading', { name: 'CASE-000007 Sample 7' })
  await waitFor(() => expect(heading).toBe(document.activeElement))
  expect(screen.getByText('The text of the case')).toBeVisible()
  expect(['Status', 'Priority', 'Category', 'Customer', 'Assigned to'].map(fact)).toEqual([
    'Open',
    'Medium',
    'Refunds and returns',
    'Cleo Customer',
    'You',
  ])
  await screen.findByText('Message 1')
  const items = within(screen.getByRole('region', { name: 'Messages and notes' })).getAllByRole('listitem')
  const read = items.map((item) => [
    item.querySelector('.tag')!.textContent,
    item.querySelector('strong')!.textContent,
    item.querySelector('.written')!.textContent,
  ])
  expect(read).toEqual([
    ['From the customer', 'Cleo Customer (customer)', 'Message 1'],
    ['Reply to customer', 'Synthetic Agent', 'Message 2'],
    ['Internal note', 'Carl Colleague', 'Message 3'],
  ])
})

test('what people wrote stays text, and out of the title and the address', async () => {
  const text = '<script>document.title="x"</script> <img src=x onerror=alert(1)>\nhttps://example.com'
  start({
    [CASE]: () =>
      json(page({ ...mine, subject: text, description: text }, { events: [event({ reason: text })] })),
    [NOTES]: () => json(noteList([note(1, { body: text })])),
  })
  await userEvent.click(await screen.findByText('History'))
  await waitFor(() => expect(document.querySelectorAll('.written')).toHaveLength(3))
  for (const element of document.querySelectorAll('.written')) expect(element.textContent).toBe(text)
  expect(document.querySelectorAll('article script, article img')).toHaveLength(0)
  const links = [...document.querySelectorAll('article a')].map((link) => link.textContent)
  expect(links).toEqual(['Back to the cases'])
  expect(document.title).toBe('CASE-000007 · Serviqra')
})

test('whoever may not know the customer does not read a name', async () => {
  const hidden = people.map((one) => (one.id === CUSTOMER ? { ...one, name: null } : one))
  start({
    [CASE]: () => json(page(queued, { people: hidden })),
    [NOTES]: () => json(noteList([note(1)], { people: hidden })),
  })
  await screen.findByText('Message 1')
  expect(fact('Customer')).toBe('Not shown to you')
  expect(document.querySelector('.messages strong')!.textContent).toBe('Customer')
})

test('the history in words, closed at first', async () => {
  const events = [
    event({ actor_user_id: CUSTOMER }),
    event({ event_type: 'claimed', details: { from: null, to: ME } }),
    event({ event_type: 'assigned', actor_user_id: COLLEAGUE, details: { from: ME, to: COLLEAGUE } }),
    event({ event_type: 'priority_changed', details: { from: 'low', to: 'critical' } }),
    event({
      event_type: 'status_changed',
      actor_user_id: null,
      from_status: 'waiting_for_customer',
      to_status: 'in_progress',
    }),
    event({ event_type: 'status_changed', to_status: 'escalated', reason: 'Too difficult' }),
    event({ event_type: 'approval_requested', details: { status: 'pending' } }),
    event({ event_type: 'approval_requested', details: { status: 'pending', run_id: 'r1' } }),
    event({ event_type: 'approval_decided', details: { status: 'approved' } }),
  ]
  start({ [CASE]: () => json(page(mine, { events })) })
  const summary = await screen.findByText('History')
  expect(document.querySelectorAll('.history li')).toHaveLength(0)
  await userEvent.click(summary)
  await expect.poll(() => document.querySelectorAll('.history li').length).toBe(events.length)
  const lines = [...document.querySelectorAll('.history li > p:first-child')].map(
    (line) => line.firstChild!.textContent + line.childNodes[1].textContent! + line.childNodes[2].textContent,
  )
  expect(lines).toEqual([
    'Cleo Customer (customer) opened the case',
    'Synthetic Agent took the case',
    'Carl Colleague gave the case to Carl Colleague',
    'Synthetic Agent changed the priority from Low to Critical',
    'The system changed the status from Waiting for customer to In progress',
    'Synthetic Agent changed the status to Escalated',
    'Synthetic Agent asked for the approval of a refund',
    'Synthetic Agent asked for the approval of a refund, through the AI',
    'Synthetic Agent changed the request for a refund to: approved',
  ])
  expect(screen.getByText('Too difficult')).toBeVisible()
  await userEvent.click(summary)
  await expect.poll(() => document.querySelectorAll('.history li').length).toBe(0)
})

test('empty, loading and hidden', async () => {
  let release: (answer: Response) => void = () => {}
  start({ [CASE]: () => new Promise<Response>((resolve) => (release = resolve)) })
  expect((await screen.findByText('Loading the case')).getAttribute('role')).toBe('status')
  release(json(page(mine)))
  expect(await screen.findByText('No messages yet.')).toBeVisible()
})

test.each(['not-an-id', '..%2F..%2Fauth%2Fme', ID])('a case that is hidden or missing: %s', async (id) => {
  const requests = fakeApi({
    'GET /api/v1/auth/me': () => json(agent),
    [CASE]: () => refusal(404, 'case_not_found'),
  })
  open(`/cases/${id}`)
  expect(await screen.findByText('This case does not exist, or you may not see it.')).toBeVisible()
  expect(requests.filter(({ url }) => url.pathname !== '/api/v1/auth/me')).toHaveLength(id === ID ? 1 : 0)
})

test('the case or only its messages cannot be loaded', async () => {
  let isUp = false
  let areNotesUp = false
  start({
    [CASE]: () => (isUp ? json(page(mine)) : refusal(500, 'error')),
    [NOTES]: () => (areNotesUp ? json(noteList([note(1)])) : refusal(500, 'error')),
  })
  expect((await screen.findByRole('alert')).textContent).toBe('The case could not be loaded.')
  isUp = true
  await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByText('The messages could not be loaded.')).toBeVisible()
  expect(screen.getByText('The text of the case')).toBeVisible()
  areNotesUp = true
  await userEvent.click(screen.getByRole('button', { name: 'Load the messages again' }))
  expect(await screen.findByText('Message 1')).toBeVisible()
  expect(screen.queryByRole('alert')).toBeNull()
})

test('starts with the newest messages, and shows earlier ones', async () => {
  const all = Array.from({ length: 230 }, (_, n) => note(n))
  const { asked } = start({
    [NOTES]: (url) => {
      const offset = Number(url.searchParams.get('offset'))
      return json(noteList(all.slice(offset, offset + 100), { total: 230 }))
    },
  })
  expect(await screen.findByText('Message 229')).toBeVisible()
  expect(document.querySelectorAll('.messages li')).toHaveLength(100)
  expect(asked('GET', '/notes')).toEqual(['?limit=100&offset=0', '?limit=100&offset=130'])
  await userEvent.click(screen.getByRole('button', { name: 'Show earlier (100 of 130)' }))
  expect(await screen.findByText('Message 30')).toBeVisible()
  await userEvent.click(screen.getByRole('button', { name: 'Show earlier (30 of 30)' }))
  expect(await screen.findByText('Message 0')).toBeVisible()
  const shown = [...document.querySelectorAll('.messages .written')].map((one) => one.textContent)
  expect(shown).toEqual(all.map(({ body }) => body))
  expect(screen.queryByRole('button', { name: /Show earlier/ })).toBeNull()
})

// --- Taking a case ---

test('an agent takes the case', async () => {
  let isMine = false
  const { asked } = start({
    [CASE]: () => json(page(isMine ? mine : queued)),
    [CLAIM]: () => {
      isMine = true
      return json(sample(7, mine))
    },
  })
  await userEvent.dblClick(await screen.findByRole('button', { name: 'Take this case' }))
  expect(await screen.findByText('You have this case now.')).toBe(document.activeElement)
  expect(fact('Assigned to')).toBe('You')
  expect(screen.queryByRole('button', { name: 'Take this case' })).toBeNull()
  expect(asked('POST', '/claim')).toHaveLength(1)
})

test.each<[string, Partial<CasePage['case']>, User['roles'], boolean]>([
  ['unassigned', queued, ['support_agent'], true],
  ['waiting for the customer', { ...queued, status: 'waiting_for_customer' }, ['support_agent'], true],
  ['escalated', { ...queued, status: 'escalated' }, ['support_agent'], false],
  ['closed', { ...queued, status: 'closed' }, ['support_agent'], false],
  ['of a colleague', { ...queued, assigned_to_user_id: COLLEAGUE }, ['support_agent', 'manager'], false],
  ['without a team', {}, ['support_agent', 'manager'], false],
  ['for a manager', queued, ['manager'], false],
  ['for an auditor', queued, ['auditor'], false],
  ['for an administrator', queued, ['administrator'], false],
])('the button to take a case: %s', async (_name, changes, roles, isOffered) => {
  start({ [CASE]: () => json(page(changes)) }, roles)
  await screen.findByText('The text of the case')
  expect(screen.queryAllByRole('button', { name: 'Take this case' })).toHaveLength(isOffered ? 1 : 0)
})

test('a colleague was faster, and the case is hidden now', async () => {
  let isTaken = false
  start({
    [CASE]: () => (isTaken ? refusal(404, 'case_not_found') : json(page(queued))),
    [CLAIM]: () => {
      isTaken = true
      return refusal(409, 'stale_version')
    },
  })
  await userEvent.click(await screen.findByRole('button', { name: 'Take this case' }))
  expect(await screen.findByText('It changed meanwhile. A colleague may have it now.')).toBeVisible()
  expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('You can no longer see this case')
  expect(screen.queryByText('The text of the case')).toBeNull()
})

test.each<[string, Reply | (() => Reply), Partial<CasePage['case']>, string]>([
  ['somebody else has it', () => refusal(409, 'already_assigned'), { ...queued, assigned_to_user_id: COLLEAGUE }, 'A colleague was faster. The case is theirs now.'],
  ['something else changed', () => refusal(409, 'stale_version'), queued, 'The case changed at the same moment. Try again.'],
  ['the team is inactive', () => refusal(422, 'inactive_team', 'The support team is inactive.'), queued, 'The support team is inactive.'],
  ['the answer was lost, but it worked', () => new TypeError('Failed to fetch'), mine, 'You have this case now.'],
  ['nobody answers', () => new TypeError('Failed to fetch'), queued, 'Serviqra cannot be reached, so we do not know whether it worked. Try again.'],
])('taking a case: %s', async (_name, answer, after, message) => {
  let current: Partial<CasePage['case']> = queued
  start(
    {
      [CASE]: () => json(page(current)),
      [CLAIM]: () => {
        current = after
        return (answer as () => Reply)()
      },
    },
    ['support_agent', 'manager'],
  )
  await userEvent.click(await screen.findByRole('button', { name: 'Take this case' }))
  expect(await screen.findByText(message)).toBeVisible()
})

test('the session ends while taking a case', async () => {
  const { client } = start({ [CASE]: () => json(page(queued)), [CLAIM]: signedOut })
  await userEvent.click(await screen.findByRole('button', { name: 'Take this case' }))
  expect(await screen.findByText('Please sign in again.')).toBeVisible()
  expect(client.getQueriesData({ queryKey: ['case'] })).toEqual([])
})
