import base from './playwright.config.js'
import { defineConfig } from '@playwright/test'
import path from 'node:path'
export default defineConfig({
  ...base,
  testDir: './tests-vben',
  outputDir: './test-results-vben',
  webServer: [base.webServer[0], {
    command: 'corepack pnpm exec vite preview', cwd: path.resolve('../frontend-vben/apps/web-antd'),
    url: 'https://127.0.0.1:4173', ignoreHTTPSErrors: true, reuseExistingServer: false, timeout: 60000,
    env: { LOCAL_TLS_CERT: path.resolve('.local/localhost.crt'), LOCAL_TLS_KEY: path.resolve('.local/localhost.key'), API_PROXY_TARGET: 'http://127.0.0.1:18080' }
  }],
})

