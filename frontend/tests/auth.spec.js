import { test, expect } from '@playwright/test'
import fs from 'node:fs'
const account = () => JSON.parse(fs.readFileSync('.local/test-account.json', 'utf8'))
async function control(request, action) {
  const response = await request.post('/api/__test/control', { headers: { 'X-Test-Control': account().control }, data: { action } })
  expect(response.ok()).toBeTruthy()
}
async function login(page) {
  await page.goto('/')
  await page.getByLabel('账号', { exact: true }).fill(account().username)
  await page.getByLabel('密码', { exact: true }).fill(account().password)
  await page.getByRole('button', { name: '登录工作空间' }).click()
  await expect(page.getByRole('heading', { name: '你好，前端验收员。' })).toBeVisible()
}
test.beforeEach(async ({ request }) => control(request, 'reset'))

test('real login, secure cookies, refresh, account navigation and server logout', async ({ page, context }) => {
  await login(page)
  const cookies = await context.cookies()
  const cookie = cookies.find(c => c.name === '__Host-fp-session')
  expect(cookie).toMatchObject({ secure: true, httpOnly: true, sameSite: 'Strict' })
  expect(await page.evaluate(() => ({ local: localStorage.length, session: sessionStorage.length, cookies: document.cookie }))).toEqual({ local: 0, session: 0, cookies: '' })
  await page.reload()
  await expect(page.getByRole('heading', { name: '你好，前端验收员。' })).toBeVisible()
  await page.getByRole('link', { name: '我的账号', exact: true }).click()
  await expect(page.locator('dd').filter({ hasText: 'ui_tester' })).toBeVisible()
  await page.getByRole('button', { name: '退出当前账号' }).click()
  await expect(page.getByText('你已安全退出。')).toBeVisible()
  const response = await page.request.get('/api/v1/auth/me', { headers: { Cookie: `${cookie.name}=${cookie.value}` } })
  expect(response.status()).toBe(401)
  await page.goBack()
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
})

test('invalid credentials and password visibility', async ({ page }) => {
  await page.goto('/')
  await page.getByLabel('账号', { exact: true }).fill(account().username)
  await page.getByLabel('密码', { exact: true }).fill('wrong-password')
  await page.getByRole('button', { name: '显示密码' }).click()
  await expect(page.getByLabel('密码', { exact: true })).toHaveAttribute('type', 'text')
  await page.getByRole('button', { name: '登录工作空间' }).click()
  await expect(page.getByRole('alert')).toContainText('账号或密码不正确')
  await expect(page.getByLabel('密码', { exact: true })).toHaveValue('')
  await expect(page.getByLabel('密码', { exact: true })).toHaveAttribute('type', 'password')
})

test('duplicate submit is disabled while request is pending', async ({ page }) => {
  let calls = 0
  await page.route('**/api/v1/auth/login', async route => { calls++; await new Promise(r => setTimeout(r, 800)); await route.continue() })
  await page.goto('/')
  await page.getByLabel('账号', { exact: true }).fill(account().username)
  await page.getByLabel('密码', { exact: true }).fill(account().password)
  await page.getByRole('button', { name: '登录工作空间' }).click()
  await expect(page.getByRole('button', { name: '正在登录…' })).toBeDisabled()
  await expect(page.getByRole('heading', { name: '你好，前端验收员。' })).toBeVisible()
  expect(calls).toBe(1)
})

test('rate limit displays a bounded retry countdown', async ({ page }) => {
  await page.route('**/api/v1/auth/login', route => route.fulfill({ status: 429, headers: { 'Retry-After': '2' }, json: {} }))
  await page.goto('/')
  await page.getByLabel('账号', { exact: true }).fill(account().username)
  await page.getByLabel('密码', { exact: true }).fill('wrong-password')
  await page.getByRole('button', { name: '登录工作空间' }).click()
  await expect(page.getByRole('alert')).toContainText('登录尝试过于频繁')
  await expect(page.getByRole('button', { name: /秒后可重试/ })).toBeDisabled()
  await expect(page.getByRole('button', { name: '登录工作空间' })).toBeEnabled({ timeout: 5000 })
})

test('startup outage has retry and recovers', async ({ page }) => {
  await page.route('**/api/v1/auth/me', route => route.abort())
  await page.goto('/')
  await expect(page.getByRole('heading', { name: '暂时无法连接工作空间' })).toBeVisible()
  await page.unroute('**/api/v1/auth/me')
  await page.getByRole('button', { name: '重新连接' }).click()
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
})

test('logout failure does not pretend the session was revoked', async ({ page }) => {
  await login(page)
  await page.route('**/api/v1/auth/logout', route => route.fulfill({ status: 503, json: {} }))
  await page.getByRole('button', { name: '退出登录' }).click()
  await expect(page.getByRole('alert')).toContainText('未能确认退出')
  await expect(page.getByRole('heading', { name: '你好，前端验收员。' })).toBeVisible()
  await page.unroute('**/api/v1/auth/logout')
  await page.getByRole('button', { name: '退出登录' }).click()
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
})

test('disabled account loses access on next restoration', async ({ page, request }) => {
  await login(page)
  await control(request, 'disable')
  await page.reload()
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
  expect((await page.request.get('/api/v1/auth/me')).status()).toBe(401)
})

test('logout propagates across tabs', async ({ page, context }) => {
  await login(page)
  const second = await context.newPage()
  await second.goto('/')
  await expect(second.getByRole('heading', { name: '你好，前端验收员。' })).toBeVisible()
  await page.getByRole('button', { name: '退出登录' }).click()
  await expect(second.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
})

test('missing CSRF header is rejected by the actual backend', async ({ page }) => {
  await login(page)
  const status = await page.evaluate(async () => (await fetch('/api/v1/auth/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })).status)
  expect(status).toBe(403)
  expect((await page.request.get('/api/v1/auth/me')).status()).toBe(200)
})

test('desktop and mobile layouts have no overflow or fake active modules', async ({ page }) => {
  fs.mkdirSync('.local/screenshots', { recursive: true })
  await page.goto('/')
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
  await page.screenshot({ path: '.local/screenshots/login-desktop.png', fullPage: true })
  await login(page)
  await expect(page.getByRole('button', { name: /文件空间\s*待开放/ })).toBeDisabled()
  await page.screenshot({ path: '.local/screenshots/workspace-desktop.png', fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy()
  await page.getByRole('button', { name: '切换导航' }).click()
  await page.getByRole('link', { name: '我的账号', exact: true }).click()
  await expect(page.getByRole('heading', { name: '我的账号', exact: true })).toBeVisible()
  await page.screenshot({ path: '.local/screenshots/account-mobile.png', fullPage: true })
  await page.getByRole('button', { name: '退出当前账号' }).click()
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy()
  await page.screenshot({ path: '.local/screenshots/login-mobile.png', fullPage: true })
})
