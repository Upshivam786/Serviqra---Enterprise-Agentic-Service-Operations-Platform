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
  writeAsCustomer,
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
  await expect(panel(page)).toContainText(/Expires in 7 days/)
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

const field = (page: Page) => panel(page).getByLabel('Your reply')
const send = (page: Page) => panel(page).getByRole('button', { name: 'Send to customer' })
const EDITED = [
  'Thank you for your message.',
  'Unused items may be returned within 60 days after delivery.',
  'You also get a <b>voucher</b>.',
].join('\n')

async function editAndPreview(page: Page, text = EDITED) {
  await panel(page).getByRole('button', { name: 'Edit and preview' }).click()
  await field(page).fill(text)
  await panel(page).getByRole('button', { name: 'Preview' }).click()
  await expect(panel(page)).toContainText('The preview is ready.')
}

test('ask, edit, see both warnings, confirm, send: the customer gets exactly that text', async ({
  page,
}) => {
  await openCase(page, 'sender', 'Send: full')
  await ask(page)
  await editAndPreview(page)
  await expect(
    panel(page).getByRole('heading', { name: '2 sentences have no source' }),
  ).toBeFocused()
  const [changed, added] = [0, 1].map((n) =>
    panel(page).getByRole('region', { name: '2 sentences have no source' }).getByRole('listitem').nth(n),
  )
  await expect(changed).toContainText('changed, lost its source')
  await expect(changed).toContainText(FACT)
  await expect(changed).toContainText('Return window')
  await expect(added).toContainText('new, no source')
  await expectAccessible(page)
  await expect(send(page)).toHaveAttribute('aria-disabled', 'true')

  // A change after the tick: old preview, no tick, nothing to send.
  await panel(page).getByRole('checkbox').check()
  await field(page).press('End')
  await field(page).pressSequentially('!')
  await expect(panel(page).getByRole('checkbox')).not.toBeChecked()
  await expect(send(page)).toHaveAttribute('aria-disabled', 'true')
  await expectAccessible(page)
  await field(page).fill(EDITED)
  await panel(page).getByRole('button', { name: 'Preview again' }).click()
  await expect(panel(page)).toContainText('The preview is ready.')
  const promised = await panel(page)
    .getByRole('region', { name: 'What the customer will get' })
    .locator('.written')
    .textContent()
  await panel(page).getByRole('checkbox').check()
  expect(await seenByCustomer(page)).toEqual([])
  await send(page).dblclick()
  await expect(page.getByText('Sent to the customer.')).toBeFocused()
  await expect(panel(page)).toContainText('Accepted with changes by Sven Sender')
  expect(promised).toBe(EDITED)
  expect(await seenByCustomer(page)).toEqual([EDITED])
  await expect(page.getByRole('region', { name: 'Messages and notes' })).toContainText('<b>voucher</b>')
  await expectAccessible(page)
})

test('the customer writes while the agent is editing: nothing is sent', async ({ page }) => {
  await openCase(page, 'sender', 'Send: answered')
  await ask(page)
  await editAndPreview(page)
  await panel(page).getByRole('checkbox').check()
  await writeAsCustomer(page, 'I found the answer myself.')
  await send(page).click()
  await expect(panel(page)).toContainText('There is a new message on the case.')
  await expect(page.getByRole('region', { name: 'Messages and notes' })).toContainText(
    'I found the answer myself.',
  )
  await expect(panel(page).getByLabel('Your changed reply, to copy')).toHaveValue(EDITED)
  await expect(panel(page).getByRole('button', { name: 'Ask for a new draft' })).toBeVisible()
  await expectAccessible(page)
  expect(await seenByCustomer(page)).toEqual(['I found the answer myself.'])
})

test('the answer to sending is lost: the page finds out that it was sent', async ({ page }) => {
  await openCase(page, 'sender', 'Send: lost')
  await ask(page)
  await editAndPreview(page, `Thank you for your message.\n${FACT}`)
  await expect(panel(page).getByRole('checkbox')).toHaveCount(0)
  await page.route('**/reply/accept', async (route) => {
    await route.fetch() // the API sends it
    await route.abort()
  })
  const promised = await panel(page).locator('.sides .written').textContent()
  expect(promised).toContain(`${FACT}\n\nSources: Return window`)
  await send(page).click()
  await expect(page.getByText('Sent to the customer.')).toBeVisible()
  expect(await seenByCustomer(page)).toEqual([promised])
})

test('edit, confirm and send with the keyboard alone', async ({ page }) => {
  await openCase(page, 'sender', 'Send: keyboard')
  await ask(page)
  await panel(page).getByRole('button', { name: 'Edit and preview' }).focus()
  await page.keyboard.press('Enter')
  await expect(field(page)).toBeFocused()
  await page.keyboard.press('Control+End')
  await page.keyboard.type(' Have a nice day.')
  await page.keyboard.press('Tab')
  await page.keyboard.press('Enter')
  await expect(panel(page).getByRole('heading', { name: /no source$/ })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(panel(page).getByRole('checkbox')).toBeFocused()
  await page.keyboard.press('Space')
  await page.keyboard.press('Tab')
  await expect(panel(page).getByRole('button', { name: 'Back to the draft' })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(send(page)).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByText('Sent to the customer.')).toBeFocused()
  const [sent] = await seenByCustomer(page)
  expect(sent).toContain('Have a nice day.')
})

for (const colorScheme of ['light', 'dark'] as const) {
  test.describe(() => {
    test.use({ viewport: { width: 320, height: 640 }, colorScheme })
    test(`editing and the warnings fit a small screen: ${colorScheme}`, async ({ page }) => {
      await openCase(page, 'sender', `Send: ${colorScheme}`)
      await ask(page)
      await editAndPreview(page)
      await expectNoSidewaysScrolling(page)
      await expectAccessible(page)
      await panel(page).getByRole('checkbox').check()
      await expect(send(page)).toHaveAttribute('aria-disabled', 'false')
      await expectAccessible(page)
    })
  })
}
