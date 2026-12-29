/** Section 3 of the design, for every role: what the page shows, and what the API refuses anyway. */
import { addressOf, expect, openCase, signIn, test } from './app.ts'

const CASE = 'Kettle leaks' // assigned to Wim Writer, in the team Repairs
const DRAFT = '00000000-0000-4000-8000-000000000000'
const REASON = { reason: 'not_needed' }

type Can = { write: boolean; ask: boolean; tabs: boolean }
const STAFF: Record<string, Can> = {
  writer: { write: true, ask: true, tabs: true },
  // Of the same team, but the case is assigned to somebody else.
  manager: { write: true, ask: false, tabs: false },
  admin: { write: false, ask: false, tabs: false },
  auditor: { write: false, ask: false, tabs: false },
}

for (const [name, can] of Object.entries(STAFF)) {
  test(`${name}: sees and may do what the design says`, async ({ page, baseURL }) => {
    await openCase(page, name, CASE)
    await expect(page.getByText('Known fault.')).toBeVisible()
    const panel = page.getByRole('region', { name: 'AI draft' })
    await expect(panel).toContainText('No draft yet.')
    await expect(page.getByRole('region', { name: 'Write' }).or(page.getByRole('form', { name: 'Write' }))).toHaveCount(
      can.write ? 1 : 0,
    )
    await expect(panel.getByRole('button', { name: 'Ask for a draft' })).toHaveCount(can.ask ? 1 : 0)
    await expect(panel.getByRole('button', { name: 'Refresh' })).toHaveCount(can.ask ? 0 : 1)

    // A hidden button protects nothing. The same session asks the API directly.
    const url = `/api/v1${await addressOf(page, CASE)}`
    const post = async (path: string, data: object = {}) =>
      (await page.request.post(url + path, { data, headers: { Origin: baseURL! } })).status()
    // Refused for its content only where the role may write at all.
    expect(await post('/replies', { body: ' ' })).toBe(can.write ? 422 : 403)
    expect(await post('/internal-notes', { body: ' ' })).toBe(can.write ? 422 : 403)
    if (!can.ask) {
      expect(await post('/drafts')).toBe(403)
      for (const path of ['preview', 'reject']) {
        const data = path === 'preview' ? { text: 'x' } : REASON
        expect([403, 404]).toContain(await post(`/drafts/${DRAFT}/reply/${path}`, data))
      }
      expect([403, 404]).toContain(await post(`/drafts/${DRAFT}/classification/reject`, REASON))
    }
    await page.goto('/cases')
    await expect(page.getByRole('table')).toBeVisible()
    await expect(page.getByRole('navigation', { name: 'Which cases' })).toHaveCount(can.tabs ? 1 : 0)
  })
}

test('an agent of the same team cannot open the case of a colleague', async ({ page, baseURL, browser }) => {
  const owner = await browser.newPage()
  await openCase(owner, 'writer', CASE)
  const address = new URL(owner.url()).pathname
  await owner.close()
  await page.goto(address)
  await signIn(page, 'drafter')
  await expect(page.getByRole('heading', { name: 'Case not found' })).toBeVisible()
  const headers = { Origin: baseURL! }
  const url = `/api/v1${address}`
  for (const path of ['', '/notes', '/drafts']) expect((await page.request.get(url + path)).status()).toBe(404)
  for (const [path, data] of [['/replies', { body: 'x' }], ['/drafts', {}]] as const) {
    expect((await page.request.post(url + path, { data, headers })).status()).toBe(404)
  }
})

test('a customer gets no screen, and nothing internal from the API', async ({ page, baseURL, browser }) => {
  const staff = await browser.newPage()
  await openCase(staff, 'writer', CASE)
  const address = new URL(staff.url()).pathname
  await staff.close()
  await page.goto(address)
  await signIn(page, 'customer')
  await expect(page.getByRole('status')).toHaveText('This app is for staff.')
  await expect(page.getByText(CASE)).toHaveCount(0)

  // The session of a customer, as a program would use it.
  const { E2E_PASSWORD: password } = process.env
  const headers = { Origin: baseURL! }
  const data = { email: 'customer@example.com', password }
  expect((await page.request.post('/api/v1/auth/session', { data, headers })).status()).toBe(200)
  const url = `/api/v1${address}`
  const notes = await (await page.request.get(`${url}/notes`)).text()
  expect(notes).toContain('We are looking into it.')
  for (const secret of ['Known fault.', 'Mara', 'Wim', 'internal']) expect(notes).not.toContain(secret)
  expect((await page.request.get(`${url}/drafts`)).status()).toBe(404)
  expect((await page.request.post(`${url}/drafts`, { headers })).status()).toBe(404)
  const note = await page.request.post(`${url}/internal-notes`, { data: { body: 'x' }, headers })
  expect(note.status()).toBe(403)
})
