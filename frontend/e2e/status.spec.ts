/** Every change of the status that the app offers, and that the API refuses all others. */
import type { Page } from '@playwright/test'
import {
  addressOf,
  asManager,
  caseOfCustomer,
  expect,
  expectAccessible,
  expectNoSidewaysScrolling,
  openCase,
  test,
  writeAsCustomer,
} from './app.ts'

const BUTTON: Record<string, string> = {
  open: 'Set to: Open',
  in_progress: 'Set to: In progress',
  waiting_for_approval: 'Set to: Waiting for approval',
  waiting_for_customer: 'Set to: Waiting for customer',
  escalated: 'Set to: Escalated',
  resolved: 'Resolve the case',
  closed: 'Close the case',
}
const TEXT = 'You got a new <b>kettle</b>.\nhttps://example.com'
const YES = 'Yes, resolve and show it to the customer'
const CHANGED =
  'The case changed meanwhile, so nothing was saved. Read it again before you decide. Your text is still here.'

const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true })
const field = (page: Page) => page.getByLabel('How was it solved?')
const nowIs = (page: Page, status: string) =>
  expect(page.getByText(`The status is now: ${status}.`)).toBeVisible()

/** The buttons for exactly these. The same session asks the API directly for every other one. */
async function expectOffered(page: Page, offered: string[], refusals: number[] = [409]) {
  for (const [status, name] of Object.entries(BUTTON)) {
    await expect(button(page, name)).toHaveCount(offered.includes(status) ? 1 : 0)
  }
  const url = `/api/v1${new URL(page.url()).pathname}`
  const read = async () => ((await (await page.request.get(url)).json()) as { case: { version: number } }).case
  const before = await read()
  for (const status of Object.keys(BUTTON).filter((one) => !offered.includes(one))) {
    const data = { status, version: before.version, ...(status === 'resolved' ? { resolution_summary: 'x' } : {}) }
    const answer = await page.request.post(`${url}/status`, { data, headers: { Origin: new URL(page.url()).origin } })
    expect(refusals, status).toContain(answer.status())
  }
  expect(await read()).toEqual(before)
}

async function resolve(page: Page, text = TEXT) {
  await button(page, 'Resolve the case').click()
  await expect(field(page)).toBeFocused()
  await field(page).fill(text)
  await button(page, 'Preview the summary').click()
  await expect(page.getByRole('heading', { name: 'The customer will read this. Resolve the case?' })).toBeFocused()
}

const escalate = (send: (method: string, path: string, data: object) => Promise<void>) =>
  send('POST', '/escalate', { reason: 'Only for us' })

test('a support agent: every change there is, and no other', async ({ page, browser }) => {
  const subject = 'Status: agent'
  await openCase(page, 'writer', subject)
  await expectOffered(page, ['in_progress'])
  await button(page, 'Set to: In progress').dblclick()
  await nowIs(page, 'In progress')
  await expectOffered(page, ['waiting_for_customer', 'resolved'])
  await button(page, 'Set to: Waiting for customer').click()
  await nowIs(page, 'Waiting for customer')
  await expectOffered(page, ['in_progress', 'resolved'])
  await button(page, 'Set to: In progress').click()
  await nowIs(page, 'In progress')

  await resolve(page)
  await expect(page.locator('.resolving .written')).toHaveText(TEXT)
  expect(await page.locator('article b, article .written a').count()).toBe(0)
  expect(await caseOfCustomer(page)).toEqual({ status: 'in_progress', summaries: [] })
  await expectAccessible(page)
  await button(page, YES).dblclick()
  await nowIs(page, 'Resolved')
  expect(await caseOfCustomer(page)).toEqual({ status: 'resolved', summaries: [TEXT] })
  // Closing is for the customer or a manager.
  await expectOffered(page, ['in_progress'], [403, 409])
  await button(page, 'Set to: In progress').click()
  await nowIs(page, 'In progress')

  await asManager(browser, page, subject, escalate)
  await page.reload()
  await expect(page.getByRole('definition').filter({ hasText: 'Escalated' })).toBeVisible()
  await expectOffered(page, [], [403, 409])
})

test('a manager: every change there is, and no other', async ({ page, browser }) => {
  const subject = 'Status: manager'
  await openCase(page, 'manager', subject)
  await expectOffered(page, ['waiting_for_customer', 'resolved'])
  await asManager(browser, page, subject, escalate)
  await page.reload()
  await expectOffered(page, ['in_progress', 'resolved'])
  await button(page, 'Set to: In progress').click()
  await nowIs(page, 'In progress')
  await button(page, 'Set to: Waiting for customer').click()
  await nowIs(page, 'Waiting for customer')
  await resolve(page)
  await button(page, YES).click()
  await nowIs(page, 'Resolved')
  await expectOffered(page, ['in_progress', 'closed'])

  await button(page, 'Close the case').click()
  await expect(page.getByRole('heading', { name: 'Close the case?' })).toBeFocused()
  await expectAccessible(page)
  await button(page, 'Do not close it').click()
  expect((await caseOfCustomer(page)).status).toBe('resolved')
  await button(page, 'Close the case').click()
  await button(page, 'Yes, close the case').dblclick()
  await nowIs(page, 'Closed')
  await expectOffered(page, [])
  await expect(page.getByRole('form', { name: 'Write' })).toBeHidden()
})

test('who may not change it is offered nothing, and is refused', async ({ page, browser }) => {
  for (const name of ['auditor', 'admin']) {
    const other = await browser.newPage()
    await openCase(other, name, 'Status: roles')
    await expectOffered(other, [], [403])
    await other.close()
  }
  // Work can start only once somebody has the case, also for a manager.
  await openCase(page, 'manager', 'Status: unassigned')
  await expectOffered(page, [])
  const other = await browser.newPage()
  await openCase(other, 'drafter', 'Status: unassigned')
  await expectOffered(other, [], [403])
  await other.goto(await addressOf(page, 'Status: roles'))
  await expect(other.getByRole('heading', { name: 'Case not found' })).toBeVisible()
  await other.close()
})

test('the customer writes meanwhile: a clear message, and the text stays', async ({ page }) => {
  await openCase(page, 'writer', 'Status: changed')
  await button(page, 'Set to: In progress').click()
  await nowIs(page, 'In progress')
  await button(page, 'Set to: Waiting for customer').click()
  await nowIs(page, 'Waiting for customer')
  await resolve(page)
  await writeAsCustomer(page, 'It is broken again')
  await button(page, YES).click()
  await expect(page.getByText(CHANGED)).toBeFocused()
  await expect(page.getByText('It is broken again')).toBeVisible()
  await expect(field(page)).toHaveValue(TEXT)
  expect(await caseOfCustomer(page)).toEqual({ status: 'in_progress', summaries: [] })
  await expectAccessible(page)
  await button(page, 'Preview the summary').click()
  await button(page, YES).click()
  await nowIs(page, 'Resolved')
})

test('the case is taken away meanwhile: the summary can still be copied', async ({ page, browser }) => {
  await openCase(page, 'writer', 'Status: moved')
  await resolve(page)
  await asManager(browser, page, 'Status: moved', (send) =>
    send('PUT', '/assignment', { team_id: null, assigned_to_user_id: null }),
  )
  await button(page, YES).click()
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('You can no longer see this case')
  await expect(page.getByLabel('Your summary of the solution, to copy')).toHaveValue(TEXT)
  await expectAccessible(page)
})

test('the answer is lost after saving: the page finds out that it worked', async ({ page }) => {
  await openCase(page, 'writer', 'Status: lost')
  await page.route('**/status', async (route) => {
    await route.fetch() // the API saves it
    await route.abort()
  })
  await button(page, 'Set to: In progress').click()
  await nowIs(page, 'In progress')
  await resolve(page)
  await button(page, YES).click()
  await nowIs(page, 'Resolved')
  expect((await caseOfCustomer(page)).summaries).toEqual([TEXT])
})

test('resolves with the keyboard alone', async ({ page }) => {
  await openCase(page, 'writer', 'Status: keyboard')
  await expect(page.getByRole('heading', { level: 1 })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(button(page, 'Set to: In progress')).toBeFocused()
  const outline = await button(page, 'Set to: In progress').evaluate((one) => getComputedStyle(one).outlineStyle)
  expect(outline).toBe('solid')
  await page.keyboard.press('Enter')
  await expect(page.getByText('The status is now: In progress.')).toBeFocused()
  for (let n = 0; n < 2; n++) await page.keyboard.press('Tab')
  await expect(button(page, 'Resolve the case')).toBeFocused()
  await page.keyboard.press('Space')
  await expect(field(page)).toBeFocused()
  await page.keyboard.type('Solved')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await expect(page.getByRole('heading', { name: 'The customer will read this. Resolve the case?' })).toBeFocused()
  for (let n = 0; n < 2; n++) await page.keyboard.press('Tab')
  await expect(button(page, YES)).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByText('The status is now: Resolved.')).toBeFocused()
  expect((await caseOfCustomer(page)).summaries).toEqual(['Solved'])
})

for (const colorScheme of ['light', 'dark'] as const) {
  test(`changing the status fits a small screen: ${colorScheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme })
    await page.setViewportSize({ width: 320, height: 640 })
    await openCase(page, 'writer', `Status: ${colorScheme}`)
    await expectAccessible(page)
    await button(page, 'Set to: In progress').click()
    await nowIs(page, 'In progress')
    await button(page, 'Resolve the case').click()
    await button(page, 'Preview the summary').click()
    await expect(page.getByRole('alert')).toHaveText('Write something first.')
    await expectAccessible(page)
    await field(page).fill('x'.repeat(300))
    await button(page, 'Preview the summary').click()
    await expect(button(page, YES)).toBeVisible()
    await expectNoSidewaysScrolling(page)
    await expectAccessible(page)
  })
}
