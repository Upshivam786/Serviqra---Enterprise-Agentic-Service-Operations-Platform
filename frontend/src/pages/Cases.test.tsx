import { screen, waitFor, within } from '@testing-library/react'
import { expect, test } from 'vitest'
import { userEvent } from 'vitest/browser'
import type { User } from '../api/client.ts'
import type { StaffCase } from '../cases/words.ts'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from '../test/setup.tsx'

const ME = 'GET /api/v1/auth/me'
const CASES = 'GET /api/v1/cases'

function sample(n: number, changes: Partial<StaffCase> = {}): StaffCase {
  return {
    id: `00000000-0000-0000-0000-${String(n).padStart(12, '0')}`,
    case_number: `CASE-${String(n).padStart(6, '0')}`,
    order_id: null,
    subject: `Sample ${n}`,
    description: 'The text of the case',
    category: 'refunds_returns',
    status: 'open',
    version: 1,
    created_at: '2026-01-05T10:00:00Z',
    updated_at: '2026-01-05T10:00:00Z',
    resolved_at: null,
    closed_at: null,
    customer_id: '00000000-0000-0000-0000-00000000000c',
    created_by_user_id: '00000000-0000-0000-0000-00000000000c',
    team_id: null,
    assigned_to_user_id: null,
    priority: 'medium',
    ...changes,
  }
}

function start(path: string, answer: (url: URL) => Reply, roles: User['roles'] = ['support_agent']) {
  const requests = fakeApi({ [ME]: () => json({ ...agent, roles }), [CASES]: answer })
  open(path)
  const asked = () =>
    requests.filter(({ url }) => url.pathname === '/api/v1/cases').map(({ url }) => url.search)
  return asked
}

const none = () => json({ items: [], total: 0 })

test('shows the cases as a table, and texts only as text', async () => {
  const subject = '<img src=x onerror=alert(1)> https://example.com'
  start('/cases', () =>
    json({ items: [sample(2, { subject, priority: 'high', status: 'in_progress' })], total: 1 }),
  )
  const row = (await screen.findByText(subject)).closest('tr')!
  expect(within(row).getByRole('rowheader').textContent).toBe('CASE-000002')
  expect(within(row).getByText('In progress')).toBeVisible()
  expect(within(row).getByText('High')).toBeVisible()
  expect(row.querySelector('time')!.dateTime).toBe('2026-01-05T10:00:00Z')
  expect(row.querySelectorAll('img, a')).toHaveLength(0)
  expect(screen.queryByText('The text of the case')).toBeNull()
  expect(screen.getByRole('status').textContent).toBe('1 case')
})

test.each<[string, User['roles'], string, string]>([
  ['an agent starts with their own', ['support_agent'], '/cases', '?assigned=me&limit=50&offset=0'],
  ['a manager with all', ['manager'], '/cases', '?limit=50&offset=0'],
  ['an auditor has no tabs', ['auditor'], '/cases?view=mine', '?limit=50&offset=0'],
  [
    'everything from the address',
    ['support_agent'],
    '/cases?view=unassigned&status=escalated&page=3',
    '?assigned=none&status=escalated&limit=50&offset=100',
  ],
  [
    'nonsense in the address is left out',
    ['support_agent'],
    '/cases?view=toString&status=constructor&page=1e9',
    '?assigned=me&limit=50&offset=0',
  ],
])('%s', async (_name, roles, path, expected) => {
  const asked = start(path, none, roles)
  await waitFor(() => expect(asked()).toEqual([expected]))
  const isAgent = roles.includes('support_agent')
  expect(screen.queryAllByRole('navigation', { name: 'Which cases' })).toHaveLength(isAgent ? 1 : 0)
})

test('tabs and status ask the API again, from the first page', async () => {
  const asked = start('/cases?page=2', none)
  await userEvent.click(await screen.findByRole('link', { name: 'All' }))
  expect(screen.getByRole('link', { name: 'All' }).getAttribute('aria-current')).toBe('page')
  await userEvent.selectOptions(screen.getByLabelText('Status'), 'resolved')
  await waitFor(() =>
    expect(asked()).toEqual([
      '?assigned=me&limit=50&offset=50',
      '?limit=50&offset=0',
      '?status=resolved&limit=50&offset=0',
    ]),
  )
})

test('pages forward and back, with the focus on the list', async () => {
  start('/cases', (url) => {
    const offset = Number(url.searchParams.get('offset'))
    return json({ items: offset ? [sample(1)] : Array.from({ length: 50 }, (_, n) => sample(51 - n)), total: 51 })
  })
  expect(await screen.findByText('1 to 50 of 51')).toBeVisible()
  expect(screen.getByRole('button', { name: 'Back' })).toBeDisabled()
  await userEvent.click(screen.getByRole('button', { name: 'Next' }))
  expect(await screen.findByText('51 to 51 of 51')).toBeVisible()
  expect(screen.getByRole('region', { name: 'List of cases, page 2' })).toBe(document.activeElement)
  expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled()
  await userEvent.click(screen.getByRole('button', { name: 'Back' }))
  expect(await screen.findByText('1 to 50 of 51')).toBeVisible()
})

test('a page that is empty by now leads back to the first', async () => {
  start('/cases?page=4', (url) =>
    json({ items: url.searchParams.get('offset') === '0' ? [sample(1)] : [], total: 1 }),
  )
  await userEvent.click(await screen.findByRole('link', { name: 'Go to the first page' }))
  expect(await screen.findByText('Sample 1')).toBeVisible()
})

test('says that it is loading', async () => {
  start('/cases', () => new Promise(() => {}))
  expect((await screen.findByText('Loading cases')).getAttribute('role')).toBe('status')
  expect(document.querySelectorAll('.grey div')).toHaveLength(5)
})

test.each<[string, User['roles'], string]>([
  ['/cases', ['support_agent'], 'No case is assigned to you.'],
  ['/cases?view=unassigned', ['support_agent'], 'No case of your teams is unassigned.'],
  ['/cases?view=unassigned', ['support_agent', 'manager'], 'No case is unassigned.'],
  ['/cases', ['manager'], 'There are no cases.'],
])('empty: %s as %s', async (path, roles, message) => {
  start(path, none, roles)
  expect(await screen.findByText(message)).toBeVisible()
  expect(screen.queryByRole('navigation', { name: 'Pages' })).toBeNull()
})

test('empty because of the status: one button shows the others again', async () => {
  start('/cases?status=closed', (url) =>
    url.searchParams.has('status') ? none() : json({ items: [sample(1)], total: 1 }),
  )
  await userEvent.click(await screen.findByRole('button', { name: 'Show every status' }))
  expect(await screen.findByText('Sample 1')).toBeVisible()
  expect(screen.getByLabelText('Status')).toBe(document.activeElement)
})

test('an error can be tried again', async () => {
  let isUp = false
  const asked = start('/cases', () =>
    isUp ? json({ items: [sample(1)], total: 1 }) : refusal(500, 'error'),
  )
  expect((await screen.findByRole('alert')).textContent).toBe('The cases could not be loaded.')
  expect(asked()).toHaveLength(1) // trying alone does not help here
  isUp = true
  await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByText('Sample 1')).toBeVisible()
  expect(screen.queryByRole('alert')).toBeNull()
})

test('without a network it tries twice more, and keeps the rows it has', async () => {
  let isUp = true
  const requests = fakeApi({
    [ME]: () => json(agent),
    [CASES]: () =>
      isUp ? json({ items: [sample(1)], total: 1 }) : new TypeError('Failed to fetch'),
  })
  const client = open('/cases')
  await screen.findByText('Sample 1')
  isUp = false
  await client.refetchQueries({ queryKey: ['cases'] })
  expect((await screen.findByRole('alert')).textContent).toBe('The cases could not be loaded.')
  expect(screen.getByText('Sample 1')).toBeVisible()
  expect(requests.filter(({ url }) => url.pathname === '/api/v1/cases')).toHaveLength(1 + 3)
})

test('roles that do not go together', async () => {
  start('/cases', () => refusal(403, 'role_conflict'), ['customer', 'support_agent'])
  expect((await screen.findByRole('alert')).textContent).toBe(
    'Your account has roles that do not go together. Ask an administrator.',
  )
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
})

test('when the session ends, the cases go and the sign-in comes', async () => {
  let isIn = true
  fakeApi({
    [ME]: () => json(agent),
    [CASES]: () => (isIn ? json({ items: [sample(1)], total: 1 }) : signedOut()),
  })
  const client = open('/cases')
  await screen.findByText('Sample 1')
  isIn = false
  await client.refetchQueries({ queryKey: ['cases'] })
  expect(await screen.findByText('Please sign in again.')).toBeVisible()
  expect(screen.queryByText('Sample 1')).toBeNull()
  expect(client.getQueriesData({ queryKey: ['cases'] })).toEqual([])
})
