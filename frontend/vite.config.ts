import react from '@vitejs/plugin-react'
import { playwright } from '@vitest/browser-playwright'
import { defineConfig } from 'vitest/config'

const apiTarget = process.env.API_PROXY_TARGET ?? 'http://127.0.0.1:8000'

// Only for development. The API serves the built app itself (app/web.py). It accepts
// changes from this port, or from the address in its setting WEB_ORIGIN, so another port
// would not work. Better to stop than to take one silently.
const address = {
  port: Number(process.env.WEB_PORT ?? 5173),
  strictPort: true,
  // The same address for app and API, so the API needs no CORS configuration.
  proxy: { '/api': apiTarget, '/health': apiTarget },
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: address,
  // The security policy allows no pictures inside the code. No source maps in the image.
  build: { assetsInlineLimit: 0, sourcemap: false },
  test: {
    include: ['src/**/*.test.{ts,tsx}'],
    // In a real browser, the one that Playwright brings.
    browser: {
      enabled: true,
      headless: true,
      provider: playwright(),
      instances: [{ browser: 'chromium' }],
      screenshotFailures: false,
    },
    testTimeout: 5000,
    restoreMocks: true,
    unstubGlobals: true,
  },
})
