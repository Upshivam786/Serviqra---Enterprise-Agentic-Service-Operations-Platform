/** The app as the API serves it: addresses, files, headers, and requests of other sites. */
import type { Page } from '@playwright/test'
import { addressOf, expect, expectAccessible, openCase, PASSWORD, seenByCustomer, signIn, test } from './app.ts'

test('every page can be reloaded, and an unknown one says so', async ({ page }) => {
  await openCase(page, 'writer', 'Kettle leaks')
  expect((await page.reload())!.status()).toBe(200)
  await expect(page.getByText('Known fault.')).toBeVisible()
  for (const path of ['/', '/cases?view=all&status=open', '/sign-in']) {
    expect((await page.goto(path))!.status()).toBe(200)
    await expect(page.getByRole('heading', { name: 'Cases' })).toBeVisible()
  }
  expect((await page.goto('/nowhere'))!.status()).toBe(404)
  await expect(page.getByRole('heading', { name: 'This page does not exist' })).toBeVisible()
  await expectAccessible(page)
  await page.getByRole('link', { name: 'Go to the cases' }).click()
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeVisible()
})

test('an unknown address of the API is JSON', async ({ page }) => {
  for (const path of ['/api', '/api/v1/nowhere', '/assets/nothing.js']) {
    const answer = await page.request.get(path)
    expect(answer.status()).toBe(404)
    expect(await answer.json()).toEqual({ detail: 'Not Found' })
    expect(answer.headers()['cache-control']).toBe('no-store')
  }
})

test('the page and its files: headers, how long they are kept, and no source maps', async ({ page }) => {
  const files: string[] = []
  page.on('response', (answer) => {
    if (new URL(answer.url()).pathname.startsWith('/assets/')) files.push(answer.url())
  })
  const html = (await page.goto('/sign-in'))!
  await expect(page.getByLabel('Email')).toBeVisible()
  expect(html.headers()['cache-control']).toBe('no-store')
  expect(files.length).toBeGreaterThanOrEqual(2)
  for (const url of files) {
    const file = await page.request.get(url)
    expect(file.headers()['cache-control']).toBe('public, max-age=31536000, immutable')
    expect(file.headers()['content-security-policy']).toContain("default-src 'none'")
    expect(await file.text()).not.toContain('sourceMappingURL')
    expect((await page.request.get(`${url}.map`)).status()).toBe(404)
  }
})

/** A page at another address, which this test makes up. */
async function openOtherSite(page: Page, address: string) {
  await page.route(`${address}/**`, (route) =>
    route.fulfill({ contentType: 'text/html', body: '<title>Another site</title>' }),
  )
  await page.goto(`${address}/`)
}

test('another site cannot use the session, not even one on this computer', async ({ page, baseURL }) => {
  await openCase(page, 'writer', 'Kettle leaks')
  const target = `${baseURL}/api/v1${await addressOf(page, 'Kettle leaks')}/replies`
  const before = await seenByCustomer(page)
  const { protocol } = new URL(baseURL!)
  // For the browser, another port of `localhost` is the same site: it sends the cookie.
  for (const address of [`${protocol}//localhost:47001`, `${protocol}//other.example`]) {
    const other = await page.context().newPage()
    await openOtherSite(other, address)
    const answered = other.waitForResponse(target).catch(() => null)
    const result = await other.evaluate(async (url) => {
      const body = JSON.stringify({ body: 'Sent by another site' })
      try {
        await fetch(url, { method: 'POST', mode: 'no-cors', credentials: 'include', body })
        return 'sent'
      } catch {
        return 'blocked by the browser'
      }
    }, target)
    if (result === 'sent') expect([401, 403]).toContain((await answered)!.status())
    // Nor can it read anything, or show the app inside itself.
    const read = (url: string) => fetch(url, { credentials: 'include' }).then(() => 'read', () => 'refused')
    expect(await other.evaluate(read, `${baseURL}/api/v1/auth/me`)).toBe('refused')
    await other.close()
  }
  await page.reload()
  await expect(page.getByText('Known fault.')).toBeVisible()
  expect(await seenByCustomer(page)).toEqual(before)
})

test('signing out clears everything, also for the back button', async ({ page, context }) => {
  await openCase(page, 'writer', 'Kettle leaks')
  await expect(page.getByText('Known fault.')).toBeVisible()
  const address = page.url()
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByLabel('Email')).toBeVisible()
  await page.goBack()
  await expect(page.getByLabel('Email')).toBeVisible()
  await expect(page.getByText('Known fault.')).toHaveCount(0)
  await page.goto(address)
  await expect(page.getByLabel('Email')).toBeVisible()
  expect((await page.request.get('/api/v1/auth/me')).status()).toBe(401)
  expect((await context.cookies()).map(({ name }) => name)).toEqual(['serviqra_browser'])
  // Somebody else on the same computer starts with nothing of the person before.
  await signIn(page, 'agent', PASSWORD)
  await expect(page.getByRole('heading', { name: 'Case not found' })).toBeVisible()
  await expect(page.getByText('Known fault.')).toHaveCount(0)
})
