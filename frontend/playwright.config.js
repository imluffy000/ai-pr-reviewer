// Browser tests for the main flow, against the real production build.
//
// The API is not running: every request to API_URL is answered by the mock in
// e2e/mockApi.js. That keeps these tests free of GitHub, a database and model
// spend, and makes failure states (an interrupted stream, a paused deployment)
// reproducible on demand.
import { defineConfig, devices } from '@playwright/test'

const PORT = 4173
export const API_URL = 'http://127.0.0.1:8765'

export default defineConfig({
  testDir: './e2e',
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['github'], ['list']] : 'list',
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: `npm run build && npm run preview -- --host 127.0.0.1 --port ${PORT} --strictPort`,
    url: `http://127.0.0.1:${PORT}`,
    reuseExistingServer: !process.env.CI,
    timeout: 180000,
    env: { VITE_API_URL: API_URL },
  },
})
