import { screen, waitFor } from '@testing-library/react'
import { expect, test } from 'vitest'
import { userEvent } from 'vitest/browser'
import type { User } from '../api/client.ts'
import { COLLEAGUE, ME, note, noteList, page, sample, TEAM } from '../test/samples.ts'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from '../test/setup.tsx'
import type { Note, StaffCase } from './words.ts'

const PATH = `/api/v1/cases/${sample(7).id}`
const TEXT = 'Hello,\nwe are <b>looking</b> into it.'
const mine = { team_id: TEAM, assigned_to_user_id: ME }
const lost = () => new TypeError('Failed to fetch')

/** A small API: `write` says what it answers, and `state` what the case has become. */
function start(write: (saved: Note) => Reply = () => json({}, 201), roles: User['roles'] = ['support_agent']) {
  const state = { case: mine as Partial<StaffCase>, notes: [] as Note[], isHidden: false, me: agent as User }
  const add = (visibility: Note['visibility']) => (_url: URL, { body }: RequestInit) =>
    write(note(50, { visibility, author_user_id: ME, body: JSON.parse(String(body)).body }))
  const requests = fakeApi({
    'GET /api/v1/auth/me': () => json({ ...state.me, roles }),
    'POST /api/v1/auth/session': () => json({ ...state.me, roles }),
    'DELETE /api/v1/auth/session': () => new Response(null, { status: 204 }),
    'GET /api/v1/cases': () => json({ items: [sample(7, mine)], total: 1 }),
    [`GET ${PATH}`]: () =>
      state.isHidden ? refusal(404, 'case_not_found') : json(page(state.case)),
    [`GET ${PATH}/notes`]: () =>
      state.isHidden ? refusal(404, 'case_not_found') : json(noteList(state.notes)),
    [`POST ${PATH}/replies`]: add('customer'),
    [`POST ${PATH}/internal-notes`]: add('internal'),
  })
  const client = open(`/cases/${sample(7).id}`)
  const sent = () =>
    requests
      .filter(({ method, url }) => method === 'POST' && url.pathname.startsWith(PATH))
      .map(({ url, options }) => ({
        route: url.pathname.slice(PATH.length + 1),
        body: JSON.parse(String(options.body)),
        key: new Headers(options.headers).get('Idempotency-Key'),
        address: url.search,
      }))
  return { state, sent, requests, client }
}

const field = () => screen.findByLabelText<HTMLTextAreaElement>(/^Your (reply|note)/)
const button = (name: string) => screen.getByRole('button', { name })
async function reply(text = TEXT) {
  await userEvent.fill(await field(), text)
  await userEvent.click(screen.getByLabelText('Reply to customer'))
}

test('starts with an internal note, and says clearly which of the two it is', async () => {
  start()
  const text = await field()
  const form = text.closest('form')!
  const look = () => {
    const { borderColor, borderStyle, backgroundColor } = getComputedStyle(form)
    const { backgroundColor: ofButton } = getComputedStyle(form.querySelector('button')!)
    return [borderColor, borderStyle, backgroundColor, ofButton]
  }
  expect(screen.getByLabelText('Internal note')).toBeChecked()
  expect(screen.getByLabelText('Your note for colleagues')).toBe(text)
  expect(screen.getByText('Only staff can read this, never the customer.')).toBeVisible()
  expect(button('Save for colleagues')).toBeVisible()
  const internal = look()
  await userEvent.click(screen.getByLabelText('Reply to customer'))
  expect(screen.getByLabelText('Your reply to the customer')).toBe(text)
  expect(screen.getByText('The customer gets this text.')).toBeVisible()
  expect(button('Send to customer')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Save for colleagues' })).toBeNull()
  look().forEach((value, n) => expect(value).not.toBe(internal[n]))
})

test.each([
  ['Internal note', 'Save for colleagues', 'internal-notes', 'Saved for colleagues.'],
  ['Reply to customer', 'Send to customer', 'replies', 'Sent to the customer.'],
])('%s: a double click sends it once, and the page shows it', async (option, name, route, done) => {
  const { state, sent } = start((saved) => {
    state.notes = [saved]
    return json(saved, 201)
  })
  await userEvent.fill(await field(), TEXT)
  await userEvent.click(screen.getByLabelText(option))
  await userEvent.dblClick(button(name))
  expect(await screen.findByText(done)).toBeVisible()
  expect(sent()).toEqual([
    { route, body: { body: TEXT }, key: expect.stringMatching(/^[0-9a-f-]{36}$/), address: '' },
  ])
  await waitFor(() =>
    expect(document.querySelector('.messages .written')!.textContent).toBe(TEXT),
  )
  expect((await field()).value).toBe('')
  expect(screen.getByLabelText('Internal note')).toBeChecked()
})

test('the same text again later is a new message', async () => {
  const { sent } = start()
  for (let n = 1; n <= 2; n++) {
    await reply('Any news?')
    await userEvent.click(button('Send to customer'))
    await waitFor(() => expect(sent()).toHaveLength(n))
    await screen.findByText('Sent to the customer.')
  }
  expect(sent()[0].key).not.toBe(sent()[1].key)
})

test('empty or too long: nothing is sent, and nothing is cut off', async () => {
  const { sent } = start()
  await userEvent.fill(await field(), ' \n ')
  await userEvent.click(button('Save for colleagues'))
  expect((await screen.findByRole('alert')).textContent).toBe('Write something first.')
  expect(await field()).toBe(document.activeElement)
  await userEvent.fill(await field(), '😀'.repeat(5001))
  await userEvent.click(button('Save for colleagues'))
  await screen.findByText('The text is too long: 5,001 of 5,000 characters.')
  expect((await field()).value).toHaveLength(10_002)
  expect(sent()).toEqual([])
  await userEvent.fill(await field(), '😀'.repeat(5000))
  await userEvent.click(button('Save for colleagues'))
  await waitFor(() => expect(sent()).toHaveLength(1))
})

test('a lost answer: the messages are loaded again, and a second try has the same key', async () => {
  let isUp = false
  const { state, sent, requests } = start((saved) => {
    state.notes = [saved] // it was saved, only the answer is missing
    return isUp ? json(saved, 201) : lost()
  })
  await reply()
  const reads = () => requests.filter(({ url }) => url.pathname === `${PATH}/notes`).length
  const before = reads()
  await userEvent.click(button('Send to customer'))
  expect((await screen.findByRole('alert')).textContent).toMatch(/^We do not know whether it was saved\./)
  expect(reads()).toBeGreaterThan(before)
  expect(document.querySelector('.messages .written')!.textContent).toBe(TEXT)
  expect((await field()).value).toBe(TEXT)
  expect(screen.getByLabelText('Reply to customer')).toBeChecked()

  // Another text is another message. The first one, typed again, keeps its key.
  await userEvent.fill(await field(), 'Something else')
  await userEvent.click(button('Send to customer'))
  await waitFor(() => expect(sent()).toHaveLength(2))
  await waitFor(() => expect(button('Send to customer').getAttribute('aria-disabled')).toBe('false'))
  isUp = true
  await userEvent.fill(await field(), TEXT)
  await userEvent.click(button('Send to customer'))
  expect(await screen.findByText('Sent to the customer.')).toBeVisible()
  const keys = sent().map(({ key }) => key)
  expect(keys[2]).toBe(keys[0])
  expect(keys[1]).not.toBe(keys[0])
  expect(screen.queryByRole('alert')).toBeNull()
})

test.each<[string, () => Reply, RegExp]>([
  ['busy', () => refusal(503, 'unavailable', 'The service is busy.'), /^We do not know/],
  ['broken', () => refusal(500, 'error'), /^We do not know/],
  ['the key is taken', () => refusal(409, 'request_id_reused'), /^We do not know/],
  ['another change', () => refusal(409, 'concurrent_update'), /^Nothing was saved\. Try again\.$/],
  ['the API refuses the text', () => refusal(422, 'invalid_note_text', 'The text is blank.'), /^Nothing was saved\. The text is blank\.$/],
])('%s: the text stays', async (_name, answer, message) => {
  const { sent } = start(answer)
  await reply()
  await userEvent.click(button('Send to customer'))
  expect((await screen.findByRole('alert')).textContent).toMatch(message)
  expect((await field()).value).toBe(TEXT)
  await userEvent.click(button('Send to customer'))
  await waitFor(() => expect(sent()).toHaveLength(2))
  const [first, second] = sent().map(({ key }) => key)
  expect(first === second).toBe(_name !== 'the key is taken')
})

test.each<[string, Partial<StaffCase>, () => Reply, string]>([
  ['closed', { ...mine, status: 'closed' }, () => refusal(409, 'case_closed'), 'The case was closed meanwhile. Nothing was saved.'],
  ['given to a colleague', { ...mine, assigned_to_user_id: null }, () => refusal(403, 'forbidden'), 'You may not write on this case any more. Nothing was saved.'],
])('the case was %s meanwhile: the text can still be copied', async (_name, after, answer, message) => {
  const { state } = start(() => {
    state.case = after
    return answer()
  })
  await reply()
  await userEvent.click(button('Send to customer'))
  expect((await screen.findByRole('alert')).textContent).toBe(message)
  const copy = screen.getByLabelText<HTMLTextAreaElement>('Your text, to copy')
  expect(copy.value).toBe(TEXT)
  expect(copy.readOnly).toBe(true)
  expect(screen.getByText('It was not saved.')).toBeVisible()
  expect(screen.queryByRole('button', { name: /Send|Save/ })).toBeNull()
})

test('the case is hidden meanwhile: the case goes, the text stays', async () => {
  const { state } = start(() => {
    state.isHidden = true
    return refusal(404, 'case_not_found')
  })
  await reply()
  await userEvent.click(button('Send to customer'))
  expect(await screen.findByText('You can no longer see this case')).toBeVisible()
  expect(screen.queryByText('The text of the case')).toBeNull()
  expect(screen.getByLabelText<HTMLTextAreaElement>('Your text, to copy').value).toBe(TEXT)
})

test.each<[string, Partial<StaffCase>, User['roles'], boolean]>([
  ['the assigned agent', mine, ['support_agent'], true],
  ['an agent of the queue', { team_id: TEAM }, ['support_agent'], false],
  ['a manager', { ...mine, assigned_to_user_id: COLLEAGUE }, ['manager'], true],
  ['a manager, closed case', { status: 'closed' }, ['manager'], false],
  ['an administrator', mine, ['administrator'], false],
  ['an auditor', mine, ['auditor'], false],
])('the field is offered to %s: %s', async (_name, changes, roles, isOffered) => {
  const { state, client } = start(undefined, roles)
  await screen.findByText('The text of the case')
  state.case = changes
  await client.refetchQueries({ queryKey: ['case'] })
  await waitFor(() => expect(screen.queryAllByRole('textbox')).toHaveLength(isOffered ? 1 : 0))
})

async function signInAgain() {
  await screen.findByText('Please sign in again.')
  await userEvent.fill(screen.getByLabelText('Email'), 'agent@example.com')
  await userEvent.fill(screen.getByLabelText('Password'), 'a sample password')
  await userEvent.click(button('Sign in'))
}

test('the session ends: the text waits for the same person, as an internal note', async () => {
  let isIn = false
  const { sent } = start(() => (isIn ? json({}, 201) : signedOut()))
  await reply()
  await userEvent.click(button('Send to customer'))
  isIn = true
  await signInAgain()
  expect((await field()).value).toBe(TEXT)
  expect(screen.getByText(/^This is what you had not sent yet\./)).toBeVisible()
  expect(screen.getByLabelText('Internal note')).toBeChecked()
  await userEvent.click(screen.getByLabelText('Reply to customer'))
  await userEvent.click(button('Send to customer'))
  await screen.findByText('Sent to the customer.')
  expect(new Set(sent().map(({ key }) => key)).size).toBe(1)
})

test('somebody else signs in: they never get the text', async () => {
  const { state } = start(signedOut)
  await reply()
  await userEvent.click(button('Send to customer'))
  await screen.findByText('Please sign in again.')
  state.me = { ...agent, id: COLLEAGUE, full_name: 'Carl Colleague' }
  state.case = { ...mine, assigned_to_user_id: COLLEAGUE }
  await signInAgain()
  expect((await field()).value).toBe('')
})

test('the text survives another page, but not signing out', async () => {
  start()
  await reply()
  await userEvent.click(screen.getByRole('link', { name: 'Back to the cases' }))
  await userEvent.click(await screen.findByRole('link', { name: 'Sample 7' }))
  expect((await field()).value).toBe(TEXT)
  await userEvent.click(button('Sign out'))
  await userEvent.fill(await screen.findByLabelText('Email'), 'agent@example.com')
  await userEvent.fill(screen.getByLabelText('Password'), 'a sample password')
  await userEvent.click(button('Sign in'))
  await userEvent.click(await screen.findByRole('link', { name: 'Sample 7' }))
  expect((await field()).value).toBe('')
})

test('the text is in no storage, and the browser asks before it is lost', async () => {
  start()
  const leave = () => !dispatchEvent(new Event('beforeunload', { cancelable: true }))
  expect((await field()).autocomplete).toBe('off')
  expect(leave()).toBe(false)
  await reply('Kept nowhere 7Q4')
  expect(leave()).toBe(true)
  const kept = JSON.stringify([{ ...localStorage }, { ...sessionStorage }, history.state])
  expect(kept + document.title + location.href).not.toContain('7Q4')
  await userEvent.click(button('Send to customer'))
  await screen.findByText('Sent to the customer.')
  expect(leave()).toBe(false)
})
