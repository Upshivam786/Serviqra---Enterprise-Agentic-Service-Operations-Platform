import { screen, waitFor } from '@testing-library/react'
import { expect, test } from 'vitest'
import { userEvent } from 'vitest/browser'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from './test/setup.tsx'

const ME = 'GET /api/v1/auth/me'
const SIGN_IN = 'POST /api/v1/auth/session'
const SIGN_OUT = 'DELETE /api/v1/auth/session'
const CASES = 'GET /api/v1/cases'
const noCases = () => json({ items: [], total: 0 })
const done = () => new Response(null, { status: 204 })

const email = () => screen.findByLabelText<HTMLInputElement>('Email')
const password = () => screen.getByLabelText<HTMLInputElement>('Password')

async function fillIn(name = 'agent@example.com', secret = 'a wrong password') {
  await userEvent.fill(await email(), name)
  await userEvent.fill(password(), secret)
  await userEvent.keyboard('{Enter}')
}

test('signs in, shows who it is, and keeps nothing in the browser', async () => {
  const requests = fakeApi({ [ME]: signedOut, [SIGN_IN]: () => json(agent), [CASES]: noCases })
  open('/sign-in')
  expect(await email()).toBe(document.activeElement)
  await fillIn(' agent@example.com ', 'correct horse')
  const heading = await screen.findByRole('heading', { name: 'Cases' })
  await waitFor(() => expect(document.activeElement).toBe(heading))
  expect(screen.getByText('Synthetic Agent')).toBeVisible()
  expect(document.title).toBe('Cases · Serviqra')

  const sent = requests.find((request) => request.method === 'POST')!
  expect(sent.options.body).toBe('{"email":"agent@example.com","password":"correct horse"}')
  expect(requests.every(({ url }) => url.search === '' || url.pathname.endsWith('/cases'))).toBe(true)
  expect([localStorage.length, sessionStorage.length, document.cookie]).toEqual([0, 0, ''])
})

test('names the empty field, and asks nobody', async () => {
  const requests = fakeApi({ [ME]: signedOut })
  open('/sign-in')
  await userEvent.click(await screen.findByRole('button', { name: 'Sign in' }))
  expect(screen.getByText('Enter your email')).toBeVisible()
  expect(screen.getByText('Enter your password')).toBeVisible()
  expect(await email()).toBe(document.activeElement)
  const description = (await email()).getAttribute('aria-describedby')!
  expect(document.getElementById(description)).toBe(screen.getByText('Enter your email'))
  expect(requests).toHaveLength(1)
})

test.each<[string, Reply, string]>([
  ['wrong', refusalWithoutCode(401), 'The email or password is not right.'],
  ['no network', new TypeError('Failed to fetch'), 'Serviqra cannot be reached. Try again.'],
  ['busy', refusal(503, 'service_busy'), 'Serviqra cannot be reached. Try again.'],
  ['proxy', new Response('<html>', { status: 502 }), 'Serviqra cannot be reached. Try again.'],
  ['garbled', new Response('<html>'), 'Serviqra cannot be reached. Try again.'],
  ['not an address', json({ detail: [{}] }, 422), 'Check the email address.'],
  [
    'limit',
    refusal(429, 'sign_in_limit_reached', 'x', { 'Retry-After': '61' }),
    'Too many failed sign-ins. Try again in 2 minutes.',
  ],
  [
    'short limit',
    refusal(429, 'sign_in_limit_reached', 'x', { 'Retry-After': '9' }),
    'Too many failed sign-ins. Try again in a minute.',
  ],
  ['other site', refusal(403, 'foreign_origin', 'Not from the app.'), 'Not from the app.'],
])('%s: says so, keeps the email and clears the password', async (_name, reply, message) => {
  fakeApi({ [ME]: signedOut, [SIGN_IN]: () => reply })
  open('/sign-in')
  await fillIn()
  expect(await screen.findByRole('alert')).toHaveTextContent(message)
  await waitFor(() => expect(password().value).toBe(''))
  expect((await email()).value).toBe('agent@example.com')
  expect(document.activeElement).toBe(password())
})

test('cannot be sent twice', async () => {
  let answer = (_response: Response) => {}
  const requests = fakeApi({
    [ME]: signedOut,
    [SIGN_IN]: () => new Promise((resolve) => (answer = resolve)),
    [CASES]: noCases,
  })
  open('/sign-in')
  await fillIn()
  const button = await screen.findByRole('button', { name: 'Signing in' })
  await userEvent.click(button, { force: true })
  await userEvent.keyboard('{Enter}')
  expect(requests.filter(({ method }) => method === 'POST')).toHaveLength(1)
  answer(json(agent))
  expect(await screen.findByRole('heading', { name: 'Cases' })).toBeVisible()
})

test.each([
  ['after signing in', signedOut],
  ['after opening the app', () => json({ ...agent, roles: ['customer'] })],
])('a customer reads that this is for staff, and is signed out: %s', async (_name, me) => {
  const customer = { ...agent, roles: ['customer'] }
  const requests = fakeApi({ [ME]: me, [SIGN_IN]: () => json(customer), [SIGN_OUT]: done })
  open('/cases')
  if (me === signedOut) await fillIn()
  expect(await screen.findByText('This app is for staff.')).toBeVisible()
  expect(requests.at(-1)!.method).toBe('DELETE')
  expect(requests.some(({ url }) => url.pathname === '/api/v1/cases')).toBe(false)
})

test('an unknown page says so, and only to people who are signed in', async () => {
  fakeApi({ [ME]: () => json(agent) })
  open('/nowhere')
  expect(await screen.findByRole('heading', { name: 'This page does not exist' })).toBeVisible()
})

test('without an answer about the session, one can try again', async () => {
  let isUp = false
  fakeApi({ [ME]: () => (isUp ? json(agent) : new TypeError('Failed to fetch')), [CASES]: noCases })
  open('/cases')
  expect(await screen.findByRole('heading')).toHaveTextContent('Serviqra cannot be reached')
  isUp = true
  await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
  expect(await screen.findByRole('heading', { name: 'Cases' })).toBeVisible()
})

test('signing out clears the memory', async () => {
  fakeApi({ [ME]: () => json(agent), [SIGN_OUT]: done, [CASES]: noCases })
  const client = open('/cases')
  await userEvent.click(await screen.findByRole('button', { name: 'Sign out' }))
  expect(await email()).toBe(document.activeElement)
  expect(client.getQueryCache().getAll().map(({ state }) => state.data)).toEqual([{ state: 'out' }])
  expect(screen.queryByText('Synthetic Agent')).toBeNull()
})

test('says that signing out did not work', async () => {
  fakeApi({ [ME]: () => json(agent), [SIGN_OUT]: () => new TypeError('x'), [CASES]: noCases })
  open('/cases')
  await userEvent.click(await screen.findByRole('button', { name: 'Sign out' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'You are still signed in, because Serviqra cannot be reached. Try again.',
  )
  expect(screen.getByText('Synthetic Agent')).toBeVisible()
})

test('signing out in another tab counts here too', async () => {
  let isIn = true
  fakeApi({ [ME]: () => (isIn ? json(agent) : signedOut()), [CASES]: noCases })
  const client = open('/cases')
  await screen.findByText('Synthetic Agent')
  client.setQueryData(['cases', 'kept'], 'a case')
  isIn = false
  new BroadcastChannel('serviqra-session').postMessage('changed')
  expect(await email()).toBeVisible()
  expect(client.getQueryData(['cases', 'kept'])).toBeUndefined()
})

function refusalWithoutCode(status: number) {
  return json({ detail: 'Incorrect email or password' }, status)
}
