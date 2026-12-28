import { expect, expectAccessible, PASSWORD, signIn, test } from './app.ts'

test('signs in with the keyboard alone, and out again', async ({ page, context }) => {
  await page.goto('/')
  await expect(page.getByLabel('Email')).toBeFocused()
  await page.keyboard.type('manager@example.com')
  await page.keyboard.press('Tab')
  await page.keyboard.type(PASSWORD)
  await page.keyboard.press('Tab')
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeFocused()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeFocused()
  await expect(page.getByText('Mara Manager')).toBeVisible()

  // The session is a cookie that scripts cannot read, and nothing is stored elsewhere.
  const cookies = await context.cookies()
  const names = cookies.map(({ name }) => name).sort()
  expect(names).toEqual(['serviqra_browser', 'serviqra_session'])
  for (const cookie of cookies) {
    expect(cookie).toMatchObject({ httpOnly: true, secure: true, sameSite: 'Strict' })
  }
  const stored = () => [document.cookie, localStorage.length, sessionStorage.length]
  expect(await page.evaluate(stored)).toEqual(['', 0, 0])
  expect(await page.evaluate(() => JSON.stringify(history.state))).not.toContain('manager')

  await page.reload()
  await expect(page.getByText('Mara Manager')).toBeVisible()
  await page.getByRole('button', { name: 'Sign out' }).press('Enter')
  await expect(page.getByLabel('Email')).toBeFocused()
  expect((await context.cookies()).map(({ name }) => name)).toEqual(['serviqra_browser'])

  await page.goBack()
  await expect(page.getByLabel('Email')).toBeVisible()
  await expect(page.getByText('Mara Manager')).toBeHidden()
})

test('the same answer for a wrong password and an unknown email', async ({ page }) => {
  await page.goto('/sign-in')
  for (const name of ['auditor', 'nobody']) {
    await signIn(page, name, 'not the password')
    await expect(page.getByRole('alert')).toHaveText('The email or password is not right.')
    await expect(page.getByLabel('Password')).toBeFocused()
    await expect(page.getByLabel('Password')).toHaveValue('')
  }
  await expectAccessible(page)
})

test('after five failed sign-ins one has to wait', async ({ page }) => {
  await page.goto('/sign-in')
  for (let n = 0; n < 5; n++) {
    await signIn(page, 'guessed', 'not the password')
    await expect(page.getByLabel('Password')).toHaveValue('')
    await expect(page.getByRole('alert')).toHaveText('The email or password is not right.')
  }
  await signIn(page, 'guessed', 'not the password')
  await expect(page.getByRole('alert')).toHaveText(
    'Too many failed sign-ins. Try again in a minute.',
  )
})

test('names the empty fields', async ({ page }) => {
  await page.goto('/sign-in')
  await expectAccessible(page)
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByLabel('Email')).toHaveAccessibleDescription('Enter your email')
  await expect(page.getByLabel('Password')).toHaveAccessibleDescription('Enter your password')
  await expectAccessible(page)
})

test('a customer is signed out again', async ({ page, context }) => {
  await page.goto('/sign-in')
  await signIn(page, 'customer')
  await expect(page.getByRole('status')).toHaveText('This app is for staff.')
  expect((await context.cookies()).map(({ name }) => name)).toEqual(['serviqra_browser'])
})

test('signing out counts in every tab', async ({ page, context }) => {
  await page.goto('/')
  await signIn(page, 'manager')
  const other = await context.newPage()
  await other.goto('/')
  await expect(other.getByText('Mara Manager')).toBeVisible()
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(other.getByLabel('Email')).toBeVisible()
  await expect(other.getByText('Mara Manager')).toBeHidden()
})

test('when the session ends, one signs in again on the same page', async ({ page, context }) => {
  await page.goto('/cases?status=open')
  await signIn(page, 'manager')
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeVisible()
  await context.clearCookies({ name: 'serviqra_session' })
  await page.reload()
  await signIn(page, 'manager')
  await expect(page.getByRole('heading', { name: 'Cases' })).toBeVisible()
  expect(new URL(page.url()).search).toBe('?status=open')
})

test('sends its security headers, and other sites cannot use the session', async ({ page }) => {
  const response = (await page.goto('/sign-in'))!
  const headers = response.headers()
  expect(headers['content-security-policy']).toContain("default-src 'none'; script-src 'self'")
  expect(headers['content-security-policy']).toContain("frame-ancestors 'none'")
  expect(headers).toMatchObject({
    'x-content-type-options': 'nosniff',
    'referrer-policy': 'no-referrer',
  })
  const answer = await page.request.post('/api/v1/auth/session', {
    headers: { Origin: 'https://evil.example' },
    data: { email: 'manager@example.com', password: PASSWORD },
  })
  expect(answer.status()).toBe(403)
  expect(answer.headers()).toMatchObject({
    'cache-control': 'no-store',
    'x-content-type-options': 'nosniff',
  })
})
