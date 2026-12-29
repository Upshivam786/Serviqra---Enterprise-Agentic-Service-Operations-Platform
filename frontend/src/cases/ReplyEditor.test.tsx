import { screen, waitFor, within } from '@testing-library/react'
import { expect, test } from 'vitest'
import { userEvent } from 'vitest/browser'
import type { components } from '../api/schema.d.ts'
import type { User } from '../api/client.ts'
import { decision, DRAFT, draft, ME, note, noteList, page, sample, TEAM } from '../test/samples.ts'
import { agent, fakeApi, json, open, refusal, signedOut, type Reply } from '../test/setup.tsx'
import type { Draft, StaffCase } from './words.ts'

type Preview = components['schemas']['ReplyPreviewResponse']
const CASE = `/api/v1/cases/${sample(7).id}`
const ONE = `${CASE}/drafts/${DRAFT}`
const mine = { team_id: TEAM, assigned_to_user_id: ME }
const lost = () => new TypeError('Failed to fetch')
const DRAFTED = draft().reply!.text!
const EDITED = 'Thank you.\nYou can return it within 60 days.\nYou also get a voucher.'
const LINE = '\n\nSources: Returns policy (Part 1)'

const UNPROVEN: Preview['sentences_without_source'] = [
  {
    label: 'changed, lost its source',
    position: 2,
    text: 'You can return it within 60 days.',
    drafted_sentence: 2,
    drafted_text: 'You can return it within 30 days.',
    documents: ['Returns policy'],
  },
  {
    label: 'new, no source',
    position: 3,
    text: 'You also get a voucher.',
    drafted_sentence: null,
    drafted_text: null,
    documents: [],
  },
]

/** As the API answers: only the text as drafted needs no confirmation. */
function previewOf(text: string): Preview {
  const isDrafted = text === DRAFTED
  return {
    text: isDrafted ? text + LINE : text,
    sources: isDrafted ? LINE.trim() : null,
    warning: isDrafted ? null : 'Sentences to confirm. No company document proves what you wrote.',
    sentences_without_source: isDrafted ? [] : UNPROVEN,
    confirmation: isDrafted ? null : `of ${text}`,
  }
}

function sentDraft(text: string): Draft {
  const now = draft({ case_version: 5 })
  now.reply!.decision = {
    ...decision,
    outcome: 'edited',
    reason: null,
    note_id: note(1).id,
    text,
    confirmed_sentences_without_source: [],
    confirmed_new_sentences: [],
  }
  return now
}

type State = { case: Partial<StaffCase>; draft: Draft; isHidden: boolean; user: User }
type Body = { text: string; version: number; confirmation: string | null }

function start(
  accept: (state: State, body: Body) => Reply = (state, body) =>
    json((state.draft = sentDraft(previewOf(body.text).text))),
  preview: (text: string) => Reply = (text) => json(previewOf(text)),
) {
  const state: State = { case: mine, draft: draft(), isHidden: false, user: agent }
  const seen = (answer: () => Reply) => () =>
    state.isHidden ? refusal(404, 'case_not_found') : answer()
  const bodyOf = ({ body }: RequestInit) => JSON.parse(String(body)) as Body
  const requests = fakeApi({
    'GET /api/v1/auth/me': () => json(state.user),
    'POST /api/v1/auth/session': () => json(state.user),
    [`GET ${CASE}`]: seen(() => json(page(state.case))),
    [`GET ${CASE}/notes`]: seen(() => json(noteList([]))),
    [`GET ${CASE}/drafts`]: seen(() => json({ items: [state.draft], total: 1 })),
    [`GET ${CASE}/drafts/${DRAFT}`]: seen(() => json(state.draft)),
    [`GET ${CASE}/drafts/${draft().id.replace('3000', '3001')}`]: seen(() => json(state.draft)),
    [`POST ${CASE}/replies`]: () => json({}, 201),
    [`POST ${ONE}/reply/preview`]: (_url, options) => preview(bodyOf(options).text),
    [`POST ${ONE}/reply/accept`]: (_url, options) => accept(state, bodyOf(options)),
  })
  open(`/cases/${sample(7).id}`)
  const sent = (what: 'preview' | 'accept') =>
    requests
      .filter(({ url }) => url.pathname === `${ONE}/reply/${what}`)
      .map(({ options }) => bodyOf(options))
  return { state, sent }
}

const field = () => screen.findByLabelText<HTMLTextAreaElement>('Your reply')
const button = (name: string | RegExp) => screen.findByRole('button', { name })
const send = () => button('Send to customer')
const tick = () => screen.findByRole<HTMLInputElement>('checkbox')
const isBlocked = async () => (await send()).getAttribute('aria-disabled') === 'true'
const shown = () => screen.findByRole('region', { name: 'What the customer will get' })

async function edit(text?: string) {
  await userEvent.click(await button('Edit and preview'))
  if (text !== undefined) await userEvent.fill(await field(), text)
}
async function editAndPreview(text = EDITED) {
  await edit(text)
  await userEvent.click(await button('Preview'))
  await screen.findByText('The preview is ready.')
}

test('nothing can be sent before a preview, and unchanged text needs no confirmation', async () => {
  const { sent } = start()
  await edit()
  expect(document.activeElement).toBe(await field())
  expect((await field()).value).toBe(DRAFTED)
  expect(await isBlocked()).toBe(true)
  await userEvent.click(await send(), { force: true })
  expect(sent('accept')).toEqual([])
  await userEvent.click(await button('Preview'))
  await screen.findByText('The preview is ready.')
  expect((await shown()).querySelector('.written')!.textContent).toBe(DRAFTED + LINE)
  expect(screen.queryByRole('checkbox')).toBeNull()
  await userEvent.dblClick(await send())
  const done = await screen.findByText('Sent to the customer.')
  await waitFor(() => expect(document.activeElement).toBe(done))
  expect(sent('accept')).toEqual([{ text: DRAFTED, version: 4, confirmation: null }])
  expect(screen.queryByLabelText('Your reply')).toBeNull()
  expect(screen.queryByLabelText('Your changed reply, to copy')).toBeNull()
})

test('both warnings, in the words of the API, with a sign, the focus and one confirmation', async () => {
  const { sent } = start()
  await editAndPreview()
  const heading = screen.getByRole('heading', { name: '2 sentences have no source' })
  await waitFor(() => expect(document.activeElement).toBe(heading))
  const [changed, added] = within(heading.closest('section')!).getAllByRole('listitem')
  expect(changed.textContent).toContain('≠ changed, lost its source sentence 2 of your reply')
  expect(changed.textContent).toContain('NowYou can return it within 60 days.')
  expect(changed.textContent).toContain('BeforeYou can return it within 30 days.')
  expect(changed.textContent).toContain('Returns policy')
  expect(added.textContent).toContain('+ new, no source sentence 3 of your reply')
  expect(added.textContent).not.toContain('Before')
  expect((await tick()).checked).toBe(false)
  expect(await isBlocked()).toBe(true)
  await userEvent.click(await send(), { force: true })
  expect(sent('accept')).toEqual([])
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText('Sent to the customer.')
  expect(sent('accept')).toEqual([{ text: EDITED, version: 4, confirmation: `of ${EDITED}` }])
})

test('a deleted sentence is shown as left out', async () => {
  start(undefined, (text) =>
    json({
      ...previewOf(EDITED),
      text,
      sentences_without_source: [{ ...UNPROVEN[0], position: null, text: null }],
    }),
  )
  await editAndPreview('Thank you.')
  await screen.findByRole('heading', { name: '1 sentence has no source' })
  const [one] = within((await tick()).closest('section')!).getAllByRole('listitem')
  expect(one.textContent).toContain('changed, lost its source sentence 2 of the draft')
  expect(one.textContent).toContain('Nowleft out')
  await screen.findByLabelText('I checked this sentence, and it is right.')
})

test('every change makes the preview old and removes the tick, even one that is taken back', async () => {
  const { sent } = start()
  await editAndPreview()
  await userEvent.click(await tick())
  expect(await isBlocked()).toBe(false)
  await userEvent.fill(await field(), `${EDITED}!`)
  await screen.findByText(/^This preview is old\./)
  expect((await tick()).checked).toBe(false)
  expect((await tick()).disabled).toBe(true)
  expect(await isBlocked()).toBe(true)
  await userEvent.fill(await field(), EDITED)
  expect(await isBlocked()).toBe(true)
  await userEvent.click(await send(), { force: true })
  expect(sent('accept')).toEqual([])
  await userEvent.click(await button('Preview again'))
  await screen.findByText('The preview is ready.')
  // The app never confirms by itself.
  expect((await tick()).checked).toBe(false)
  expect(await isBlocked()).toBe(true)
})

test('typing on while the preview is on its way: it is old when it comes', async () => {
  let answer: (response: Response) => void
  start(undefined, () => new Promise<Response>((resolve) => (answer = resolve)))
  await edit(EDITED)
  await userEvent.click(await button('Preview'))
  await userEvent.fill(await field(), 'Another text')
  answer!(json(previewOf(EDITED)))
  await screen.findByText(/^This preview is old\./)
  expect(document.activeElement).toBe(await field())
  expect(await isBlocked()).toBe(true)
})

test('an old confirmation: a new preview is loaded, and nothing is confirmed', async () => {
  const { sent } = start(() => refusal(422, 'source_loss_not_confirmed'))
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText('The text changed. Check these sentences again.')
  await waitFor(() => expect(sent('preview')).toHaveLength(2))
  await screen.findByText('The preview is ready.')
  expect((await tick()).checked).toBe(false)
  expect(await isBlocked()).toBe(true)
  expect(sent('accept')).toHaveLength(1)
})

test('someone else changed the case: the text stays, and a new preview is needed', async () => {
  const { state, sent } = start((now, body) => {
    if (body.version === 5) return json((now.draft = sentDraft(body.text)))
    now.case = { ...mine, priority: 'critical' }
    now.draft = draft({ case_version: 5 })
    return refusal(409, 'stale_version')
  })
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText(/^The case changed meanwhile, and nothing was saved\./)
  expect(document.querySelector('.facts')!.textContent).toContain('Critical')
  expect((await field()).value).toBe(EDITED)
  expect(await isBlocked()).toBe(true)
  await userEvent.click(await button('Preview again'))
  await screen.findByText('The preview is ready.')
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText('Sent to the customer.')
  expect(sent('accept').map(({ version }) => version)).toEqual([4, 5])
  expect(state.draft.reply!.decision!.text).toBe(EDITED)
})

test.each<[string, Partial<Draft>, Partial<StaffCase>, Response, string]>([
  [
    'the customer wrote again',
    { state: 'outdated', outdated_reasons: ['new_message'] },
    mine,
    refusal(409, 'draft_outdated', 'Request a new draft.'),
    'There is a new message on the case.',
  ],
  ['too old', { state: 'expired' }, mine, refusal(409, 'draft_expired', 'Too old.'), 'too old to be used'],
  [
    'given to a colleague of the team',
    { state: 'outdated', outdated_reasons: ['reassigned'] },
    { team_id: TEAM },
    refusal(403, 'forbidden'),
    'The case has changed hands since.',
  ],
  [
    'closed',
    { state: 'outdated', outdated_reasons: ['case_closed'] },
    { ...mine, status: 'closed' },
    refusal(409, 'case_closed', 'The case is closed.'),
    'The case was closed.',
  ],
])('%s while editing: nothing is sent, and the text can be copied', async (_name, change, now, answer, why) => {
  start((state) => {
    state.draft = draft(change)
    state.case = now
    return answer
  })
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  const copy = await screen.findByLabelText<HTMLTextAreaElement>('Your changed reply, to copy')
  expect([copy.value, copy.readOnly]).toEqual([EDITED, true])
  expect(screen.getByText(/^It was not sent\./)).toBeVisible()
  expect(document.body.textContent).toContain(why)
  expect(screen.queryByRole('button', { name: 'Send to customer' })).toBeNull()
  await userEvent.click(await button('Remove this text'))
  expect(screen.queryByLabelText('Your changed reply, to copy')).toBeNull()
})

test('the case is hidden by now: the text can still be copied', async () => {
  start((state) => {
    state.isHidden = true
    return refusal(404, 'case_not_found')
  })
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByRole('heading', { name: 'You can no longer see this case' })
  expect(screen.getByLabelText<HTMLTextAreaElement>('Your changed reply, to copy').value).toBe(EDITED)
})

test('the answer is lost, but it was sent: the page finds out, and nothing is sent again', async () => {
  const { sent } = start((state, { text }) => {
    state.draft = sentDraft(text)
    return lost()
  })
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText('Sent to the customer.')
  expect(screen.queryByRole('alert')).toBeNull()
  expect(screen.queryByLabelText('Your changed reply, to copy')).toBeNull()
  expect(sent('accept')).toHaveLength(1)
})

test('nothing arrived: the text stays, and another try needs a new preview', async () => {
  const { sent } = start(() => refusal(503, 'unavailable'))
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText(/^We do not know whether it was sent\./)
  expect((await field()).value).toBe(EDITED)
  expect((await tick()).checked).toBe(false)
  expect(await isBlocked()).toBe(true)
  expect(sent('accept')).toHaveLength(1)
})

test('it was sent at an earlier try, whose answer was lost', async () => {
  let tries = 0
  start((state, { text }) => {
    if (++tries === 1) return lost() // still on its way
    state.draft = sentDraft(text)
    return refusal(409, 'draft_already_decided', 'Already decided.')
  })
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText(/^We do not know whether it was sent\./)
  await userEvent.click(await button('Preview again'))
  await screen.findByText('The preview is ready.')
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await screen.findByText('Sent to the customer.')
})

test.each([
  ['its own line with sources', refusal(422, 'sources_not_editable', 'x'), 'Remove the line with the sources. The app adds it.'],
  ['no answer', lost(), 'The preview could not be loaded. Try again.'],
])('a preview that fails: %s', async (_name, answer, text) => {
  start(undefined, () => answer)
  await edit(EDITED)
  await userEvent.click(await button('Preview'))
  await screen.findByText(text)
  expect((await field()).value).toBe(EDITED)
  expect(await isBlocked()).toBe(true)
})

test('an empty or too long reply is not even previewed', async () => {
  const { sent } = start()
  await edit(' \n')
  await userEvent.click(await button('Preview'))
  await screen.findByText('Write something first.')
  await userEvent.fill(await field(), 'a'.repeat(5001))
  await userEvent.click(await button('Preview'))
  await screen.findByText('The text is too long: 5,001 of 5,000 characters.')
  expect(sent('preview')).toEqual([])
})

test('back to the draft keeps the changes, until they are discarded', async () => {
  start()
  await edit(EDITED)
  await userEvent.click(await button('Back to the draft'))
  await waitFor(async () => expect(document.activeElement).toBe(await button('Go on editing')))
  await userEvent.click(await button('Go on editing'))
  expect((await field()).value).toBe(EDITED)
  await userEvent.click(await button('Back to the draft'))
  await userEvent.click(await button('Discard my changes'))
  await edit()
  expect((await field()).value).toBe(DRAFTED)
})

test.each([
  ['the same person', agent, EDITED],
  ['another person', { ...agent, id: sample(99).id }, null],
])('the session ends while sending; then %s signs in', async (_name, user, text) => {
  const { state } = start(() => signedOut())
  await editAndPreview()
  await userEvent.click(await tick())
  await userEvent.click(await send())
  await userEvent.fill(await screen.findByLabelText('Email'), 'agent@example.com')
  await userEvent.fill(screen.getByLabelText('Password'), 'synthetic')
  state.user = user
  await userEvent.click(await button('Sign in'))
  await screen.findByText('The kettle leaks.')
  if (text === null) {
    expect(document.body.textContent).not.toContain('voucher')
    expect(screen.queryByDisplayValue(EDITED)).toBeNull()
  } else {
    expect((await field()).value).toBe(text)
    expect(await isBlocked()).toBe(true)
    expect(screen.queryByRole('checkbox')).toBeNull()
  }
})

test('markup and links in the preview and the warnings are only text', async () => {
  const nasty = '<img src=x onerror="document.title=1"><script>alert(1)</script> https://example.com'
  start(undefined, () =>
    json({
      ...previewOf(EDITED),
      text: nasty,
      warning: nasty,
      sentences_without_source: [{ ...UNPROVEN[0], text: nasty, drafted_text: nasty, documents: [nasty] }],
    }),
  )
  await editAndPreview()
  const editor = (await field()).closest('.editor')!
  expect(editor.textContent!.split(nasty)).toHaveLength(6)
  expect(editor.querySelector('a, img, script')).toBeNull()
  expect([localStorage.length, sessionStorage.length]).toEqual([0, 0])
})

test('the browser asks before it closes a page with a changed reply', async () => {
  start()
  const isStopped = () => !window.dispatchEvent(new Event('beforeunload', { cancelable: true }))
  await edit()
  expect(isStopped()).toBe(false)
  await userEvent.fill(await field(), EDITED)
  expect(isStopped()).toBe(true)
})

test('the session ends while previewing: the text is there again after signing in', async () => {
  start(undefined, () => signedOut())
  await edit(EDITED)
  await userEvent.click(await button('Preview'))
  await userEvent.fill(await screen.findByLabelText('Email'), 'agent@example.com')
  await userEvent.fill(screen.getByLabelText('Password'), 'synthetic')
  await userEvent.click(await button('Sign in'))
  expect((await field()).value).toBe(EDITED)
})
