import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

const apiTarget = process.env.API_PROXY_TARGET ?? 'http://127.0.0.1:8000'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    // Same-origin in development, so the API needs no CORS configuration.
    proxy: {
      '/api': apiTarget,
      '/health': apiTarget,
    },
  },
})
