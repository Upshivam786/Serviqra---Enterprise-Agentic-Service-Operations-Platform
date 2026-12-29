/** The real workflow with the fake model. A draft can wait a few seconds for its worker. */
import type { Page } from '@playwright/test'
import {
  expect,
  expectAccessible,
  expectNoSidewaysScrolling,
  openCase,
  seenByCustomer,
  signIn,
  test,
} from './app.ts'

const FACT = 'Unused items may be returned within 30 days after delivery.'
const panel = (page: Page) => page.getByRole('region', { name: 'AI draft' })

async function ask(page: Page) {
  await panel(page).getByRole('button', { name: 'Ask for a draft' }).click()
  await expect(panel(page)).toContainText('Made by fake', { timeout: 15_000 })
}

test('ask, wait, read, and decide about each part, all with the keyboard', async ({ page }) => {
  await openCase(page, 'drafter', 'Draft: read')
  await expect(panel(page)).toContainText('No draft yet.')
  await expectAccessible(page)
  await panel(page).getByRole('button', { name: 'Ask for a draft' }).focus()
  await page.keyboard.press('Enter')
  await expect(panel(page).getByRole('status').first()).toHaveText('The draft is ready.', {
    timeout: 15_000,
  })
  await expect(panel(page)).toContainText('Summary (only for staff)')
  await expect(panel(page)).toContainText(/Expires in 6 days/)
  await expect(panel(page).getByRole('region', { name: 'Reply' }).getByRole('listitem')).toHaveText([
    'Thank you for your message.',
    `${FACT} Source (1)`,
  ])
  await expect(panel(page).getByRole('region', { name: 'Sources' })).toContainText('Return window')
  await expectAccessible(page)

  await panel(page).getByRole('combobox', { name: 'Priority' }).focus()
  await page.keyboard.press('h') // High
  await page.keyboard.press('Tab')
  await expect(panel(page).getByRole('button', { name: 'Accept category' })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByText('Category and priority are set.')).toBeFocused()
  await expect(page.locator('.facts')).toContainText('High')

  await panel(page).getByRole('button', { name: 'Reject the reply' }).focus()
  await page.keyboard.press('Enter')
  await expect(panel(page).getByLabel(/^Why/)).toBeFocused()
  await expectAccessible(page)
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await expect(page.getByRole('alert')).toHaveText('Choose a reason')
  await expect(panel(page).getByLabel(/^Why/)).toBeFocused()
  await expectAccessible(page)
  await page.keyboard.press('w') // Wrong facts
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await expect(panel(page)).toContainText('Rejected (wrong facts) by Dora Drafter')
  await expect(panel(page).getByRole('button', { name: 'Ask for a new draft' })).toBeVisible()
  await expectAccessible(page)
  expect(await seenByCustomer(page)).toEqual([])

  // After a reload everything is still there.
  await page.reload()
  await expect(panel(page)).toContainText('Rejected (wrong facts) by Dora Drafter')
})

test('others read a draft without any button to decide, and a customer finds none', async ({
  page,
  browser,
}) => {
  await openCase(page, 'drafter', 'Draft: handover')
  await ask(page)
  await expect(panel(page)).toContainText('Please answer it yourself.')
  await expect(panel(page).getByRole('region', { name: 'Reply' })).toHaveCount(0)
  await expectAccessible(page)
  const address = new URL(page.url()).pathname
  for (const name of ['manager', 'admin', 'auditor']) {
    const context = await browser.newContext()
    const other = await context.newPage()
    await openCase(other, name, 'Draft: handover')
    await expect(panel(other)).toContainText('Made by fake')
    await expect(panel(other).getByRole('button')).toHaveText(['Refresh'])
    await expectAccessible(other)
    // Hidden buttons protect nothing: the API refuses it too.
    const response = await other.request.post(`/api/v1${address}/drafts`, {
      headers: { Origin: new URL(page.url()).origin },
    })
    expect(response.status()).toBe(403)
    await context.close()
  }
  const stranger = await browser.newPage()
  await stranger.goto(address)
  await signIn(stranger, 'colleague')
  await expect(stranger.getByRole('heading', { name: 'Case not found' })).toBeVisible()
  expect((await stranger.request.get(`/api/v1${address}/drafts`)).status()).toBe(404)
  await stranger.close()
})

test('hidden instructions and markup in a source and in the case are only text', async ({ page }) => {
  await openCase(page, 'drafter', 'Draft: hidden')
  await ask(page)
  await expect(panel(page)).toContainText('<b>vinegar</b> monthly <script>alert(1)</script>')
  expect(await panel(page).locator('b, script, a, img').count()).toBe(0)
  await expect(panel(page).getByRole('button', { name: /^Accept/ })).toHaveCount(1)
  expect(await seenByCustomer(page)).toEqual([])
  const stored = await page.evaluate(() => [localStorage.length, sessionStorage.length])
  expect(stored).toEqual([0, 0])
})

for (const colorScheme of ['light', 'dark'] as const) {
  test.describe(() => {
    test.use({ viewport: { width: 320, height: 640 }, colorScheme })
    test(`a draft fits a small screen: ${colorScheme}`, async ({ page }) => {
      await openCase(page, 'drafter', `Draft: ${colorScheme}`)
      await ask(page)
      await panel(page).getByRole('button', { name: 'Reject the reply' }).click()
      await expectNoSidewaysScrolling(page)
      await expectAccessible(page)
      const messages = await page.getByRole('region', { name: 'Messages and notes' }).boundingBox()
      expect((await panel(page).boundingBox())!.y).toBeGreaterThan(messages!.y)
    })
  })
}
