import { defineConfig } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import path from 'node:path'

const python = path.resolve(process.platform === 'win32' ? '../backend/.venv/Scripts/python.exe' : '../backend/.venv/bin/python')
if (!process.env.FP_TEST_READY) {
  execFileSync(python, ['scripts/prepare-local.py'])
  process.env.FP_TEST_READY = '1'
}
export default defineConfig({
  testDir: './tests', testMatch: '*.spec.js', workers: 1, retries: 0, timeout: 30000,
  reporter: 'list',
  use: { baseURL: 'https://127.0.0.1:4173', ignoreHTTPSErrors: true, channel: process.env.PLAYWRIGHT_CHANNEL || 'msedge', viewport: { width: 1440, height: 960 }, screenshot: 'only-on-failure', trace: 'off' },
  webServer: [
    { command: `"${python}" tests/serve_backend.py`, url: 'http://127.0.0.1:18080/livez', reuseExistingServer: false, timeout: 30000 },
    { command: 'npm run preview', url: 'https://127.0.0.1:4173', ignoreHTTPSErrors: true, reuseExistingServer: false,
      env: { LOCAL_TLS_CERT: '.local/localhost.crt', LOCAL_TLS_KEY: '.local/localhost.key', API_PROXY_TARGET: 'http://127.0.0.1:18080' } }
  ]
})
