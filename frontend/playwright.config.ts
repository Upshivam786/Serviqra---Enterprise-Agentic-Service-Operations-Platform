import { defineConfig } from '@playwright/test'

const address = process.env.WEB_URL ?? 'http://localhost:8000'
const browserName = (process.env.BROWSER ?? 'chromium') as 'chromium' | 'firefox' | 'webkit'

/**
 * The app as the API serves it, with the sample data of e2e/sample_data.py. Never point
 * this at an API with real data. Each run needs fresh data of its own.
 */
export default defineConfig({
  testDir: 'e2e',
  forbidOnly: Boolean(process.env.CI),
  fullyParallel: true,
  workers: 4,
  timeout: 45_000,
  expect: { timeout: 7_000 },
  reporter: 'list',
  use: {
    baseURL: address,
    browserName,
    // Safari takes the cookie of a session only over HTTPS. The certificate is made for
    // the test, so nobody has signed it.
    ignoreHTTPSErrors: address.startsWith('https://localhost:'),
    // A trace or picture could hold a password or a session.
    trace: 'off',
    screenshot: 'off',
  },
})
