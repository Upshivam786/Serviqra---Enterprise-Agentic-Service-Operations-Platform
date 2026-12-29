import type { Browser, Page } from '@playwright/test'
import { expect, expectAccessible, expectNoSidewaysScrolling, openCase, PASSWORD, test } from './app.ts'

const TEXT = 'Hello,\nyour <b>kettle</b> is on its way. https://example.com'
const field = (page: Page) => page.getByLabel(/^Your (reply|note)/)
const messages = (page: Page) =>
  page.getByRole('region', { name: 'Messages and notes' }).getByRole('listitem')
const idOf = (page: Page) => new URL(page.url()).pathname.split('/').pop()!

/** What the customer gets, asked as the customer. */
async function seenByCustomer(page: Page): Promise<string[]> {
  const data = { email: 'customer@example.com', password: PASSWORD }
  const login = await page.request.post('/api/v1/auth/login', { data })
  const { access_token: token } = (await login.json()) as { access_token: string }
  const response = await page.request.get(`/api/v1/cases/${idOf(page)}/notes`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  const text = await response.text()
  expect(text).not.toContain('Only for us')
  return (JSON.parse(text) as { items: { body: string }[] }).items.map(({ body }) => body)
}

/** A manager changes the case in another browser. */
async function asManager(browser: Browser, page: Page, subject: string, change: (send: Send) => Promise<void>) {
  const other = await browser.newPage()
  await openCase(other, 'manager', subject)
  const url = `/api/v1/cases/${idOf(page)}`
  await change(async (method, path, data) => {
    const { case: now } = (await (await other.request.get(url)).json()) as { case: { version: number } }
    const response = await other.request.fetch(url + path, {
      method,
      data: { version: now.version, ...data },
      headers: { Origin: new URL(page.url()).origin },
    })
    expect(response.status()).toBe(200)
  })
  await other.close()
}
type Send = (method: string, path: string, data: object) => Promise<void>

test('a note stays inside, a reply reaches the customer exactly once', async ({ page }) => {
  await openCase(page, 'writer', 'Writing: both')
  await expect(page.getByLabel('Internal note')).toBeChecked()
  await field(page).fill('Only for us')
  await page.getByRole('button', { name: 'Save for colleagues' }).dblclick()
  await expect(page.getByText('Saved for colleagues.')).toBeVisible()
  await expect(messages(page)).toHaveCount(1)
  expect(await seenByCustomer(page)).toEqual([])

  await page.getByLabel('Reply to customer').check()
  await field(page).fill(TEXT)
  await expectAccessible(page)
  await page.getByRole('button', { name: 'Send to customer' }).dblclick()
  await expect(page.getByText('Sent to the customer.')).toBeVisible()
  await expect(messages(page)).toHaveCount(2)
  await expect(messages(page).nth(1)).toContainText('<b>kettle</b>')
  expect(await page.locator('article b, article .written a').count()).toBe(0)
  await expect(page.getByLabel('Internal note')).toBeChecked()
  expect(await seenByCustomer(page)).toEqual([TEXT])
  await expectAccessible(page)
})

test('the answer is lost after saving: trying again saves nothing twice', async ({ page }) => {
  await openCase(page, 'writer', 'Writing: lost')
  await page.route('**/replies', async (route) => {
    await route.fetch() // the API saves it
    await route.abort()
  })
  await page.getByLabel('Reply to customer').check()
  await field(page).fill(TEXT)
  await page.getByRole('button', { name: 'Send to customer' }).click()
  await expect(page.getByRole('alert')).toContainText('We do not know whether it was saved.')
  await expect(field(page)).toHaveValue(TEXT)
  await expect(messages(page)).toHaveCount(1)
  await expectAccessible(page)
  await page.unroute('**/replies')
  await page.getByRole('button', { name: 'Send to customer' }).click()
  await expect(page.getByText('Sent to the customer.')).toBeVisible()
  await expect(field(page)).toHaveValue('')
  expect(await seenByCustomer(page)).toEqual([TEXT])
})

test('the case is closed meanwhile', async ({ page, browser }) => {
  await openCase(page, 'writer', 'Writing: closed')
  await field(page).fill('Only for us')
  await asManager(browser, page, 'Writing: closed', async (send) => {
    await send('POST', '/status', { status: 'resolved', resolution_summary: 'Done' })
    await send('POST', '/status', { status: 'closed' })
  })
  await page.getByRole('button', { name: 'Save for colleagues' }).click()
  await expect(page.getByRole('alert')).toHaveText('The case was closed meanwhile. Nothing was saved.')
  await expect(page.getByLabel('Your text, to copy')).toHaveValue('Only for us')
  await expect(page.getByRole('button', { name: /Save|Send/ })).toBeHidden()
  await expectAccessible(page)
})

test('the case is taken away meanwhile', async ({ page, browser }) => {
  await openCase(page, 'writer', 'Writing: moved')
  await field(page).fill('Only for us')
  await asManager(browser, page, 'Writing: moved', (send) =>
    send('PUT', '/assignment', { team_id: null, assigned_to_user_id: null }),
  )
  await page.getByRole('button', { name: 'Save for colleagues' }).click()
  await expect(page.getByRole('heading', { level: 1 })).toHaveText('You can no longer see this case')
  await expect(page.getByLabel('Your text, to copy')).toHaveValue('Only for us')
  await expect(page.getByText('Description')).toBeHidden()
  await expectAccessible(page)
})

test('writes with the keyboard alone', async ({ page }) => {
  await openCase(page, 'writer', 'Writing: keyboard')
  await expect(page.getByText('No messages yet.')).toBeVisible()
  await expect(page.getByRole('heading', { level: 1 })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(page.getByLabel('Internal note')).toBeFocused()
  await page.keyboard.press('ArrowUp')
  await expect(page.getByLabel('Reply to customer')).toBeChecked()
  await page.keyboard.press('Tab')
  await expect(field(page)).toBeFocused()
  await page.keyboard.type('Good news')
  await page.keyboard.press('Tab')
  const button = page.getByRole('button', { name: 'Send to customer' })
  await expect(button).toBeFocused()
  expect(await button.evaluate((element) => getComputedStyle(element).outlineStyle)).toBe('solid')
  await page.keyboard.press('Enter')
  await expect(page.getByText('Sent to the customer.')).toBeVisible()
  expect(await seenByCustomer(page)).toEqual(['Good news'])
})

test('every role: only those who may write get the field', async ({ page, browser }) => {
  await openCase(page, 'manager', 'Writing: marked')
  await expect(field(page)).toBeVisible()
  for (const name of ['auditor', 'admin']) {
    const other = await browser.newPage()
    await openCase(other, name, 'Writing: marked')
    await expect(other.getByText('No messages yet.')).toBeVisible()
    await expect(field(other)).toBeHidden()
    await other.close()
  }
})

for (const colorScheme of ['light', 'dark'] as const) {
  test(`writing fits a small screen: ${colorScheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme })
    await page.setViewportSize({ width: 320, height: 640 })
    await openCase(page, 'writer', `Writing: ${colorScheme}`)
    for (const option of ['Internal note', 'Reply to customer']) {
      await page.getByLabel(option).check()
      await field(page).fill('')
      await page.getByRole('button', { name: /Save|Send/ }).click()
      await expect(page.getByRole('alert')).toHaveText('Write something first.')
      await field(page).fill('x'.repeat(300))
      await expectNoSidewaysScrolling(page)
      await expectAccessible(page)
    }
  })
}
