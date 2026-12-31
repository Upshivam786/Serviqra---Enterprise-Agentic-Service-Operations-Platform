import AxeBuilder from '@axe-core/playwright'
import { expect, test as base, type Browser, type Page } from '@playwright/test'

export const PASSWORD = process.env.E2E_PASSWORD ?? ''
export { expect }

/** Every test also fails if the page breaks its security policy or throws an error. */
export const test = base.extend<{ noErrors: void }>({
  noErrors: [
    async ({ page }, use) => {
      const errors: string[] = []
      page.on('pageerror', (error) => errors.push(error.message))
      page.on('console', (message) => {
        // The browser itself notes every refused request here. The tests check those.
        if (message.type() === 'error' && !message.text().startsWith('Failed to load resource')) {
          errors.push(message.text())
        }
      })
      await use()
      expect(errors).toEqual([])
    },
    { auto: true },
  ],
})

export async function signIn(page: Page, name: string, password = PASSWORD) {
  await page.getByLabel('Email').fill(`${name}@example.com`)
  await page.getByLabel('Password').fill(password)
  await page.getByRole('button', { name: 'Sign in' }).click()
}

async function check(page: Page, how: string) {
  const { violations } = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'])
    .analyze()
  const found = violations.map(({ id, nodes }) => [id, nodes.map(({ html }) => html)])
  expect(found, how).toEqual([])
}

/**
 * The state that the page is in: as it is, at 200% zoom, and 320 pixels wide in the other
 * colours. A browser at 200% zoom has half as many pixels in each direction.
 */
export async function expectAccessible(page: Page) {
  const size = page.viewportSize()!
  const isDark = await page.evaluate(() => matchMedia('(prefers-color-scheme: dark)').matches)
  await check(page, 'as it is')
  await page.setViewportSize({ width: 640, height: 360 })
  await expectNoSidewaysScrolling(page)
  await check(page, '200% zoom')
  await page.emulateMedia({ colorScheme: isDark ? 'light' : 'dark' })
  await page.setViewportSize({ width: 320, height: 640 })
  await expectNoSidewaysScrolling(page)
  await check(page, '320 pixels, other colours')
  await page.emulateMedia({ colorScheme: isDark ? 'dark' : 'light' })
  await page.setViewportSize(size)
}

/** The address of a case. The person who is signed in must see it. */
export async function addressOf(page: Page, subject: string): Promise<string> {
  const response = await page.request.get('/api/v1/cases?limit=100')
  const { items } = (await response.json()) as { items: { id: string; subject: string }[] }
  return `/cases/${items.find((one) => one.subject === subject)!.id}`
}

/** Signs in on the list, and opens a case by its address. */
export async function openCase(page: Page, name: string, subject: string) {
  await page.goto('/cases')
  await signIn(page, name)
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeVisible()
  await page.goto(await addressOf(page, subject))
  await expect(page.getByRole('heading', { level: 1 })).toContainText(subject)
}

export async function expectNoSidewaysScrolling(page: Page) {
  const width = await page.evaluate(() => document.documentElement.scrollWidth)
  expect(width).toBeLessThanOrEqual(page.viewportSize()!.width)
}

const idOf = (page: Page) => new URL(page.url()).pathname.split('/').pop()!

async function asCustomer(page: Page) {
  const data = { email: 'customer@example.com', password: PASSWORD }
  const login = await page.request.post('/api/v1/auth/login', { data })
  const { access_token: token } = (await login.json()) as { access_token: string }
  return { url: `/api/v1/cases/${idOf(page)}`, headers: { Authorization: `Bearer ${token}` } }
}

/** What the customer gets, asked as the customer. */
export async function seenByCustomer(page: Page): Promise<string[]> {
  const { url, headers } = await asCustomer(page)
  const text = await (await page.request.get(`${url}/notes`, { headers })).text()
  expect(text).not.toContain('Only for us')
  return (JSON.parse(text) as { items: { body: string }[] }).items.map(({ body }) => body)
}

/** The status and the summaries of solutions that the customer reads. */
export async function caseOfCustomer(page: Page): Promise<{ status: string; summaries: string[] }> {
  const { url, headers } = await asCustomer(page)
  const { case: shown, events } = (await (await page.request.get(url, { headers })).json()) as {
    case: { status: string }
    events: { resolution_summary: string | null }[]
  }
  const summaries = events.map((one) => one.resolution_summary).filter((one) => one !== null)
  return { status: shown.status, summaries }
}

export async function writeAsCustomer(page: Page, body: string) {
  const { url, headers } = await asCustomer(page)
  const response = await page.request.post(`${url}/replies`, { headers, data: { body } })
  expect(response.status()).toBe(201)
}

/** A manager changes the case in another browser. */
export async function asManager(browser: Browser, page: Page, subject: string, change: (send: Send) => Promise<void>) {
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
