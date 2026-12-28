import { defineConfig } from '@playwright/test'

const port = process.env.WEB_PORT ?? '5173'

/**
 * The built app with its security headers, and a real API with the sample data of
 * e2e/sample_data.py. Never point this at an API with real data.
 */
export default defineConfig({
  testDir: 'e2e',
  forbidOnly: Boolean(process.env.CI),
  fullyParallel: true,
  workers: 4,
  timeout: 20_000,
  expect: { timeout: 5_000 },
  reporter: 'list',
  use: {
    baseURL: `http://localhost:${port}`,
    browserName: 'chromium',
    // A trace or picture could hold a password or a session.
    trace: 'off',
    screenshot: 'off',
  },
  webServer: {
    command: 'npm run preview',
    url: `http://localhost:${port}`,
    reuseExistingServer: false,
  },
})
