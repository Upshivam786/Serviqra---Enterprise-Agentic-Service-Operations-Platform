import { screen, waitFor } from '@testing-library/react'
import { expect, test } from 'vitest'
import { userEvent } from 'vitest/browser'
import type { User } from '../api/client.ts'
import { COLLEAGUE, event, ME, noteList, page, sample, TEAM } from '../test/samples.ts'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from '../test/setup.tsx'
import type { CasePage, StaffCase, Status } from './words.ts'

const PATH = `/api/v1/cases/${sample(7).id}`
const TEXT = 'You got a new <b>kettle</b>.\nhttps://example.com'
const mine = { team_id: TEAM, assigned_to_user_id: ME, status: 'in_progress', version: 4 } as const
const lost = () => new TypeError('Failed to fetch')
type Body = { status: Status; version: number; resolution_summary?: string }

/** `answer` says what the API answers, and may change what the case has become. */
function start(
  answer: (body: Body, state: State) => Reply = save,
  offered: Status[] = ['waiting_for_customer', 'resolved'],
) {
  const state: State = { case: mine, offered, events: [], isHidden: false, isUp: true, me: agent }
  const requests = fakeApi({
    'GET /api/v1/auth/me': () => json(state.me),
    'POST /api/v1/auth/session': () => json(state.me),
    'DELETE /api/v1/auth/session': () => new Response(null, { status: 204 }),
    'GET /api/v1/cases': () => json({ items: [sample(7, mine)], total: 1 }),
    [`GET ${PATH}`]: () =>
      state.isHidden
        ? refusal(404, 'case_not_found')
        : state.isUp
          ? json(page(state.case, { events: state.events, status_changes: state.offered }))
          : refusal(500, 'error'),
    [`GET ${PATH}/notes`]: () => (state.isHidden ? refusal(404, 'x') : json(noteList([]))),
    [`POST ${PATH}/status`]: (_url, { body }) => answer(JSON.parse(String(body)), state),
  })
  const client = open(`/cases/${sample(7).id}`)
  const sent = () =>
    requests
      .filter(({ url }) => url.pathname === `${PATH}/status`)
      .map(({ options, url }) => {
        expect(url.search).toBe('')
        return JSON.parse(String(options.body)) as Body
      })
  return { state, sent, client }
}
type State = {
  case: Partial<StaffCase>
  offered: Status[]
  events: CasePage['events']
  isHidden: boolean
  isUp: boolean
  me: User
}

function save({ status, resolution_summary }: Body, state: State): Reply {
  state.case = { ...state.case, status, version: 5 }
  state.offered = status === 'resolved' ? ['in_progress'] : ['in_progress', 'resolved']
  state.events = [
    event({ event_type: 'status_changed', to_status: status, resolution_summary: resolution_summary ?? null }),
  ]
  return json(sample(7, state.case))
}

const button = (name: string) => screen.findByRole('button', { name })
const click = async (name: string) => userEvent.click(await button(name))
const field = () => screen.findByLabelText<HTMLTextAreaElement>('How was it solved?')
const status = () => screen.getByText('Status', { selector: 'dt' }).nextSibling!.textContent
const YES = 'Yes, resolve and show it to the customer'
async function check(text = TEXT) {
  await click('Resolve the case')
  await userEvent.fill(await field(), text)
  await click('Preview the summary')
}

const NAMES: Record<Status, string> = {
  open: 'Set to: Open',
  in_progress: 'Set to: In progress',
  waiting_for_approval: 'Set to: Waiting for approval',
  waiting_for_customer: 'Set to: Waiting for customer',
  escalated: 'Set to: Escalated',
  resolved: 'Resolve the case',
  closed: 'Close the case',
}

test.each<[Status[]]>([
  [[]],
  [['in_progress']],
  [['waiting_for_customer', 'resolved']],
  [['in_progress', 'resolved']],
  [['in_progress', 'closed']],
])('offers exactly what the API says: %j', async (offered) => {
  start(undefined, offered)
  await screen.findByText('The text of the case')
  const all = Object.values(NAMES)
  const shown = screen.getAllByRole('button').map((one) => one.textContent!)
  expect(shown.filter((name) => all.includes(name))).toEqual(offered.map((one) => NAMES[one]))
  expect(screen.queryAllByRole('heading', { name: 'Change the status' })).toHaveLength(offered.length ? 1 : 0)
  expect(screen.queryAllByText('The customer sees the status.')).toHaveLength(offered.length ? 1 : 0)
})

test('a double click changes the status once', async () => {
  const { sent } = start()
  await userEvent.dblClick(await button('Set to: Waiting for customer'))
  const done = await screen.findByText('The status is now: Waiting for customer.')
  await waitFor(() => expect(done).toBe(document.activeElement))
  expect(done.getAttribute('role')).toBe('status')
  expect(status()).toBe('Waiting for customer')
  expect(sent()).toEqual([{ status: 'waiting_for_customer', version: 4 }])
})

test('resolving: the summary, a preview as text, and a question before anything is saved', async () => {
  const { sent } = start()
  await click('Resolve the case')
  await waitFor(async () => expect(await field()).toBe(document.activeElement))
  expect(screen.getByText('The customer can read this text.')).toBeVisible()
  expect((await field()).autocomplete).toBe('off')
  await userEvent.fill(await field(), TEXT)
  await click('Preview the summary')
  const question = await screen.findByRole('heading', { name: 'The customer will read this. Resolve the case?' })
  await waitFor(() => expect(question).toBe(document.activeElement))
  expect(document.querySelector('.resolving .written')!.textContent).toBe(TEXT)
  expect(document.querySelectorAll('.resolving b, .resolving a')).toHaveLength(0)
  expect(sent()).toEqual([])

  await click('Change the text')
  await waitFor(async () => expect(await field()).toBe(document.activeElement))
  await userEvent.fill(await field(), 'Better')
  await click('Preview the summary')
  await userEvent.dblClick(await button(YES))
  expect(await screen.findByText('The status is now: Resolved.')).toBeVisible()
  expect(sent()).toEqual([{ status: 'resolved', version: 4, resolution_summary: 'Better' }])
  expect(screen.queryByLabelText('How was it solved?')).toBeNull()
  expect(screen.queryByText('Better')).toBeNull()
})

test('an empty or too long summary is not previewed, and putting it off keeps it', async () => {
  const { sent } = start()
  await check(' \n ')
  expect((await screen.findByRole('alert')).textContent).toBe('Write something first.')
  expect(await field()).toBe(document.activeElement)
  await userEvent.fill(await field(), 'x'.repeat(5001))
  await click('Preview the summary')
  expect(await screen.findByText('The text is too long: 5,001 of 5,000 characters.')).toBeVisible()
  await userEvent.fill(await field(), TEXT)
  await click('Do not resolve now')
  expect(screen.queryByLabelText('How was it solved?')).toBeNull()
  await click('Resolve the case')
  expect((await field()).value).toBe(TEXT)
  expect(sent()).toEqual([])
})

test('closing asks first', async () => {
  const { sent } = start(save, ['in_progress', 'closed'])
  await click('Close the case')
  const question = await screen.findByRole('heading', { name: 'Close the case?' })
  await waitFor(() => expect(question).toBe(document.activeElement))
  await click('Do not close it')
  expect(sent()).toEqual([])
  await click('Close the case')
  await userEvent.dblClick(await button('Yes, close the case'))
  expect(await screen.findByText('The status is now: Closed.')).toBeVisible()
  expect(sent()).toEqual([{ status: 'closed', version: 4 }])
})

const CHANGED = 'The case changed meanwhile, so nothing was saved. Read it again before you decide.'

test.each<[string, () => Reply, string]>([
  ['changed', () => refusal(409, 'stale_version'), CHANGED],
  ['changed at the same moment', () => refusal(409, 'concurrent_update'), CHANGED],
  ['refused by the API', () => refusal(409, 'approval_open', 'A request is open.'), 'Nothing was saved. A request is open.'],
  ['not answering', lost, 'We do not know whether it was saved. Look at the status above. If it is not what you chose, try again.'],
])('the case is %s: a clear message, and the text stays', async (_name, answer, message) => {
  const { state, sent } = start((_body, now) => {
    now.case = { ...mine, version: 9, subject: 'Changed by a colleague' }
    return answer()
  })
  await check()
  await click(YES)
  const shown = await screen.findByText(`${message} Your text is still here.`)
  await waitFor(() => expect(shown).toBe(document.activeElement))
  expect((await field()).value).toBe(TEXT)
  expect(screen.getByText('Changed by a colleague')).toBeVisible()

  // Asked again, on what is true now.
  await click('Preview the summary')
  await click(YES)
  await waitFor(() => expect(sent().map(({ version }) => version)).toEqual([4, 9]))
  expect(state.case.version).toBe(9)
})

test('the case changes between the preview and the confirmation: what was seen is what counts', async () => {
  const { state, sent, client } = start(() => refusal(409, 'stale_version'))
  await check()
  state.case = { ...mine, version: 8, subject: 'Changed by a colleague' }
  await client.refetchQueries({ queryKey: ['case'] })
  await screen.findByText('Changed by a colleague')
  await click(YES)
  await waitFor(() => expect(sent()).toHaveLength(1))
  expect(sent()[0].version).toBe(4)
})

test('a lost answer after saving: the history shows that it worked', async () => {
  const { sent } = start((body, state) => {
    save(body, state)
    return lost()
  })
  await check()
  await click(YES)
  expect(await screen.findByText('The status is now: Resolved.')).toBeVisible()
  expect(screen.queryByLabelText(/summary/i)).toBeNull()
  expect(sent()).toHaveLength(1)
})

test('a lost answer, and a colleague did the same: that is not mine', async () => {
  start((_body, state) => {
    state.events = [event({ event_type: 'status_changed', to_status: 'resolved', actor_user_id: COLLEAGUE, resolution_summary: TEXT })]
    state.case = { ...mine, status: 'resolved' }
    state.offered = ['in_progress']
    return lost()
  })
  await check()
  await click(YES)
  expect(await screen.findByText(/^We do not know whether it was saved\./)).toBeVisible()
  expect(screen.getByLabelText<HTMLTextAreaElement>('Your summary of the solution, to copy').value).toBe(TEXT)
})

test('nothing can be loaded any more', async () => {
  start((_body, state) => {
    state.isUp = false
    return lost()
  })
  await click('Set to: Waiting for customer')
  expect(await screen.findByText(/could not be loaded again\. Reload it before you try again\.$/)).toBeVisible()
})

test.each<[string, Partial<StaffCase>, () => Reply, string]>([
  ['closed', { ...mine, status: 'closed' }, () => refusal(409, 'stale_version'), CHANGED],
  ['closed, says the API', { ...mine, status: 'closed' }, () => refusal(409, 'case_closed'), 'The case was closed meanwhile. Nothing was saved.'],
  ['given away', { ...mine, assigned_to_user_id: null }, () => refusal(403, 'forbidden'), 'You may not change the status of this case any more. Nothing was saved.'],
])('the case was %s meanwhile: the summary can still be copied', async (_name, after, answer, message) => {
  start((_body, state) => {
    state.case = after
    state.offered = []
    return answer()
  })
  await check()
  await click(YES)
  expect(await screen.findByText(`${message} Your text is still here.`)).toBeVisible()
  const copy = screen.getByLabelText<HTMLTextAreaElement>('Your summary of the solution, to copy')
  expect([copy.value, copy.readOnly]).toEqual([TEXT, true])
  expect(screen.queryByRole('button', { name: YES })).toBeNull()
  await click('Remove this summary')
  expect(screen.queryByLabelText('Your summary of the solution, to copy')).toBeNull()
})

test('the case is hidden meanwhile: the case goes, the summary stays', async () => {
  start((_body, state) => {
    state.isHidden = true
    return refusal(404, 'case_not_found')
  })
  await check()
  await click(YES)
  expect(await screen.findByText('You can no longer see this case')).toBeVisible()
  expect(screen.getByLabelText<HTMLTextAreaElement>('Your summary of the solution, to copy').value).toBe(TEXT)
})

async function signInAgain() {
  await screen.findByText('Please sign in again.')
  await userEvent.fill(screen.getByLabelText('Email'), 'agent@example.com')
  await userEvent.fill(screen.getByLabelText('Password'), 'a sample password')
  await click('Sign in')
}

test('the session ends: the summary waits for the same person only, and in no storage', async () => {
  const { state } = start(signedOut)
  const leave = () => !dispatchEvent(new Event('beforeunload', { cancelable: true }))
  await button('Resolve the case')
  expect(leave()).toBe(false)
  await check('Kept nowhere 7Q4')
  expect(leave()).toBe(true)
  await click(YES)
  await signInAgain()
  expect((await field()).value).toBe('Kept nowhere 7Q4')
  const kept = JSON.stringify([{ ...localStorage }, { ...sessionStorage }, history.state])
  expect(kept + document.title + location.href).not.toContain('7Q4')

  await click('Preview the summary')
  await click(YES)
  await screen.findByText('Please sign in again.')
  state.me = { ...agent, id: COLLEAGUE, full_name: 'Carl Colleague' }
  await signInAgain()
  await click('Resolve the case')
  expect((await field()).value).toBe('')
})
