import type { Page } from '@playwright/test'
import { expect, expectAccessible, signIn, test } from './app.ts'

const rows = (page: Page) => page.getByRole('table').getByRole('row')
const tab = (page: Page, name: string) =>
  page.getByRole('navigation', { name: 'Which cases' }).getByRole('link', { name, exact: true })

async function open(page: Page, name: string, path = '/cases') {
  await page.goto(path)
  await signIn(page, name)
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeVisible()
}

test('an agent sees their own cases and those of their team', async ({ page }) => {
  await open(page, 'agent')
  await expect(page.getByText('1 to 50 of 54')).toBeVisible()
  await expect(rows(page)).toHaveCount(51)
  await expectAccessible(page)

  await tab(page, 'Unassigned in my teams').click()
  await expect(page.getByText('1 to 1 of 1')).toBeVisible()
  await expect(page.getByText('Returns, waiting for anyone')).toBeVisible()

  await tab(page, 'All').click()
  await expect(page.getByText('1 to 50 of 55')).toBeVisible()
  await page.getByLabel('Status').selectOption('In progress')
  await expect(page.getByText('1 to 2 of 2')).toBeVisible()
  await page.goBack()
  await expect(page.getByText('1 to 50 of 55')).toBeVisible()
})

test('the text of a customer stays text', async ({ page }) => {
  await open(page, 'agent', '/cases?status=in_progress')
  await expect(page.getByText('<b>Kettle</b>')).toBeVisible()
  expect(await page.locator('table').locator('img, b').count()).toBe(0)
  await expect(page.locator('table').locator('a:not([href^="/cases/"])')).toHaveCount(0)
  expect(await page.title()).toBe('Cases · Serviqra')
})

for (const name of ['manager', 'auditor', 'admin']) {
  test(`${name}: every case, without tabs`, async ({ page }) => {
    await open(page, name)
    await expect(page.getByText('1 to 50 of 80')).toBeVisible()
    await expect(page.getByRole('navigation', { name: 'Which cases' })).toBeHidden()
    await page.getByRole('button', { name: 'Next' }).click()
    await expect(page.getByText('51 to 80 of 80')).toBeVisible()
    await expect(rows(page)).toHaveCount(31)
  })
}

test('an agent without cases reads so', async ({ page }) => {
  await open(page, 'newcomer')
  await expect(page.getByText('No case is assigned to you.')).toBeVisible()
  await expectAccessible(page)
  await tab(page, 'All').click()
  await expect(page.getByText('There are no cases.')).toBeVisible()
  await page.getByLabel('Status').selectOption('Closed')
  await expect(page.getByText('No case matches.')).toBeVisible()
  await expectAccessible(page)
})

test('works with the keyboard alone', async ({ page }) => {
  await open(page, 'agent')
  await expect(page.getByText('1 to 50 of 54')).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeFocused()
  const order = [
    tab(page, 'Mine'),
    tab(page, 'Unassigned in my teams'),
    tab(page, 'All'),
    page.getByLabel('Status'),
    page.getByRole('table').getByRole('link').first(),
  ]
  for (const target of order) {
    await page.keyboard.press('Tab')
    await expect(target).toBeFocused()
    expect(await target.evaluate((element) => getComputedStyle(element).outlineStyle)).toBe('solid')
  }
  await page.getByRole('table').getByRole('link').last().focus()
  await page.keyboard.press('Tab')
  await expect(page.getByRole('button', { name: 'Next' })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByText('51 to 54 of 54')).toBeVisible()
  await expect(page.getByRole('region', { name: 'List of cases, page 2' })).toBeFocused()

  await page.reload()
  await expect(page.getByText('51 to 54 of 54')).toBeVisible()
  await page.locator('body').press('Tab')
  const skip = page.getByRole('link', { name: 'Skip to the content' })
  await skip.focus()
  await expect(skip).toBeInViewport()
  await page.keyboard.press('Enter')
  await expect(page.locator('main')).toBeFocused()
})

test('loading and errors, with the real page', async ({ page }) => {
  await open(page, 'manager')
  await expect(page.getByText('1 to 50 of 80')).toBeVisible()
  let release = () => {}
  const wait = new Promise<void>((resolve) => (release = resolve))
  await page.route('**/api/v1/cases?*', async (route) => {
    await wait
    await route.fulfill({ status: 500, json: { detail: 'x', code: 'error' } })
  })
  await page.getByLabel('Status').selectOption('Open')
  await expect(page.getByText('Loading cases')).toBeAttached()
  await expectAccessible(page)
  release()
  await expect(page.getByRole('alert')).toHaveText('The cases could not be loaded.')
  await expectAccessible(page)
  await page.unroute('**/api/v1/cases?*')
  await page.getByRole('button', { name: 'Try again' }).click()
  await expect(page.getByRole('table')).toBeVisible()
})

for (const colorScheme of ['light', 'dark'] as const) {
  test(`fits a small screen: ${colorScheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme })
    await page.setViewportSize({ width: 320, height: 640 })
    await open(page, 'agent')
    await expect(page.getByText('1 to 50 of 54')).toBeVisible()
    const width = await page.evaluate(() => document.documentElement.scrollWidth)
    expect(width).toBeLessThanOrEqual(320)
    // Still a table for screen readers.
    await expect(rows(page)).toHaveCount(51)
    await expect(page.getByRole('columnheader', { name: 'Subject' })).toBeAttached()
    await expectAccessible(page)
  })
}
