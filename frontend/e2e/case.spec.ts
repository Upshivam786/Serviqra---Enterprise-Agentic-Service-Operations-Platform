import { addressOf, expect, expectAccessible, expectNoSidewaysScrolling, openCase, signIn, test } from './app.ts'

const MARKUP = '<img src=x onerror="document.title=1"> <b>Kettle</b> https://example.com/kettle'

test('from the list to a case and back, with the filters', async ({ page }) => {
  await page.goto('/cases?view=all&status=in_progress')
  await signIn(page, 'writer')
  await page.getByRole('link', { name: 'Kettle leaks' }).click()
  await expect(page.getByRole('heading', { level: 1 })).toBeFocused()
  await expect(page.getByText('Assigned to')).toBeVisible()
  const messages = page.getByRole('region', { name: 'Messages and notes' }).getByRole('listitem')
  await expect(messages).toHaveCount(3)
  await expect(messages.nth(0)).toContainText('From the customer')
  await expect(messages.nth(0)).toContainText(`See ${MARKUP}`)
  await expect(messages.nth(1)).toContainText('Reply to customer')
  await expect(messages.nth(1)).toContainText('Wim Writer')
  await expect(messages.nth(2)).toContainText('Internal note')
  await expect(messages.nth(2)).toContainText('Mara Manager')
  expect(await page.locator('article').locator('img, b, script').count()).toBe(0)
  // Firefox would copy the list of a closed history as numbers without text.
  await expect(page.locator('.history li')).toHaveCount(0)
  await page.getByText('History', { exact: true }).click()
  await expect(page.getByText('changed the status from Open to In progress')).toBeVisible()
  const lines = page.getByRole('group').filter({ hasText: 'History' }).getByRole('listitem')
  await expect(lines.first()).toMatchAriaSnapshot(`
    - listitem:
      - paragraph:
        - text: /.+ opened the case/
  `)
  await expectAccessible(page)

  // Nothing of the case is where a browser would keep it.
  expect(await page.title()).toMatch(/^CASE-\d{6} · Serviqra$/)
  expect(page.url()).toMatch(/\/cases\/[0-9a-f-]{36}$/)
  const kept = () => JSON.stringify([{ ...localStorage }, { ...sessionStorage }, history.state])
  expect(await page.evaluate(kept)).not.toMatch(/kettle/i)

  await page.getByRole('link', { name: 'Back to the cases' }).click()
  await expect(page).toHaveURL(/\/cases\?view=all&status=in_progress$/)
})

for (const name of ['manager', 'auditor', 'admin']) {
  test(`${name}: reads the case, and cannot take one`, async ({ page }) => {
    await openCase(page, name, 'Kettle leaks')
    await expect(page.getByText('Known fault.')).toBeVisible()
    await expect(page.getByText('Not shown to you')).toBeHidden()
    await page.goto(await addressOf(page, 'Billing, waiting for anyone'))
    await expect(page.getByText('No messages yet.')).toBeVisible()
    await expect(page.getByRole('button', { name: 'Take this case' })).toBeHidden()
    await expectAccessible(page)
  })
}

test('an agent of another team cannot tell a hidden case from none', async ({ page, browser }) => {
  const other = await browser.newPage()
  await openCase(other, 'writer', 'Kettle leaks')
  const hidden = new URL(other.url()).pathname
  await other.close()
  await page.goto(hidden)
  await signIn(page, 'agent')
  await expect(page.getByText('This case does not exist')).toBeVisible()
  for (const address of [hidden, '/cases/00000000-0000-4000-8000-000000000000', '/cases/x']) {
    await page.goto(address)
    await expect(page.getByText('This case does not exist, or you may not see it.')).toBeVisible()
    await expect(page.getByRole('heading', { name: 'Case not found' })).toBeVisible()
  }
  await expectAccessible(page)
})

test('two agents take the same case at once: one gets it', async ({ page, browser }) => {
  const second = await browser.newPage()
  await openCase(page, 'writer', 'Repairs, for the fastest')
  await openCase(second, 'taker', 'Repairs, for the fastest')
  // Nobody of the queue knows yet who the customer is (D37).
  await expect(page.getByText('Not shown to you')).toBeVisible()
  await Promise.all(
    [page, second].map((one) => one.getByRole('button', { name: 'Take this case' }).click()),
  )
  const texts = await Promise.all(
    [page, second].map(async (one) => {
      const got = one.getByText('You have this case now.')
      const lost = one.getByText('It changed meanwhile. A colleague may have it now.')
      await expect(got.or(lost)).toBeVisible()
      if (await got.isVisible()) await expect(one.getByText('Not shown to you')).toBeHidden()
      return (await got.isVisible()) ? 'got it' : 'lost'
    }),
  )
  expect(texts.sort()).toEqual(['got it', 'lost'])
  await second.close()
})

test('takes a case with the keyboard alone', async ({ page }) => {
  await openCase(page, 'taker', 'Repairs, by keyboard')
  await expect(page.getByRole('heading', { level: 1 })).toBeFocused()
  await page.keyboard.press('Tab')
  const button = page.getByRole('button', { name: 'Take this case' })
  await expect(button).toBeFocused()
  expect(await button.evaluate((element) => getComputedStyle(element).outlineStyle)).toBe('solid')
  await page.keyboard.press('Enter')
  await expect(page.getByText('You have this case now.')).toBeFocused()
  await page.getByText('History', { exact: true }).focus()
  await page.keyboard.press('Enter')
  await expect(page.getByText('Tara Taker took the case')).toBeVisible()
  await expectAccessible(page)
})

test('loading and errors on the real page', async ({ page }) => {
  await openCase(page, 'writer', 'Kettle leaks')
  let release = () => {}
  const wait = new Promise<void>((resolve) => (release = resolve))
  await page.route('**/api/v1/cases/*', async (route) => {
    await wait
    await route.fulfill({ status: 500, json: { detail: 'x', code: 'error' } })
  })
  await page.reload()
  await expect(page.getByText('Loading the case')).toBeAttached()
  await expectAccessible(page)
  release()
  await expect(page.getByRole('alert')).toHaveText('The case could not be loaded.')
  await expectAccessible(page)
  await page.unroute('**/api/v1/cases/*')
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByText('Known fault.')).toBeVisible()
})

for (const colorScheme of ['light', 'dark'] as const) {
  test(`the case fits a small screen: ${colorScheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme })
    await page.setViewportSize({ width: 320, height: 640 })
    await openCase(page, 'writer', 'Kettle leaks')
    await expect(page.getByText('Known fault.')).toBeVisible()
    await page.getByText('History', { exact: true }).click()
    await expectNoSidewaysScrolling(page)
    await expectAccessible(page)
  })
}
