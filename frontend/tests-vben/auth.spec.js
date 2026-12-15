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
  const storage = await page.evaluate(() => JSON.stringify({local: {...localStorage}, session: {...sessionStorage}}))
  expect(storage).not.toContain(account().password)
  expect(storage).not.toContain(cookie.value)
  expect(await page.evaluate(() => document.cookie)).toBe('')
  await page.reload()
  await expect(page.getByRole('heading', { name: '你好，前端验收员。' })).toBeVisible()
  await page.getByText('我的账号', { exact: true }).first().click()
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
  await page.screenshot({ path: '.local/screenshots-vben/login-desktop.png', fullPage: true, animations: 'disabled' })
  await login(page)
  await expect(page.getByRole('button', { name: /文件空间.*待开放/ })).toBeDisabled()
  await page.screenshot({ path: '.local/screenshots-vben/workspace-desktop.png', fullPage: true, animations: 'disabled' })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.locator('[data-layout-region=sidebar]')).toBeHidden()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy()
  await page.getByRole('link', { name: '查看账号详情 →' }).click()
  await expect(page.getByRole('heading', { name: '我的账号', exact: true })).toBeVisible()
  await page.screenshot({ path: '.local/screenshots-vben/account-mobile.png', fullPage: true, animations: 'disabled' })
  await page.getByRole('button', { name: '退出当前账号' }).click()
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy()
  await page.screenshot({ path: '.local/screenshots-vben/login-mobile.png', fullPage: true, animations: 'disabled' })
})

test('Vben theme, mobile menu, protected deep link and same-origin resources', async ({ page }) => {
  const external = [], errors = []
  page.on('request', r => { if (/^https?:/.test(r.url()) && !r.url().startsWith('https://127.0.0.1:4173/')) external.push(r.url()) })
  page.on('pageerror', e => errors.push(e.message))
  await page.goto('/#/account')
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
  await login(page)
  await page.getByRole('button', { name: 'dark', exact: true }).click()
  await expect(page.locator('html')).toHaveClass(/dark/)
  await page.screenshot({ path: '.local/screenshots-vben/workspace-dark.png', fullPage: true, animations: 'disabled' })
  await page.getByRole('button', { name: 'light', exact: true }).click()
  await page.setViewportSize({width:390,height:844})
  await expect(page.locator('[data-layout-region=sidebar]')).toBeHidden()
  await expect(page.getByRole('heading', { name: '工作空间', exact: true })).toBeInViewport()
  await page.screenshot({ path: '.local/screenshots-vben/workspace-mobile.png', fullPage:true, animations:'disabled' })
  expect(external).toEqual([])
  await expect(page.getByText('同帆', {exact:false})).toHaveCount(0)
  await expect(page.locator('img[src="/mark.svg"]')).toHaveCount(0)
  expect(errors).toEqual([])
})


test('expired browser cookie can exit without refreshing', async ({ page, context }) => {
  await login(page)
  await context.clearCookies({ name: '__Host-fp-session' })
  const rejected = page.waitForResponse(r => r.url().endsWith('/auth/logout'))
  await page.getByRole('button', { name: '退出登录' }).click()
  expect((await rejected).status()).toBe(403)
  await expect(page.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
})

test('cancelled native theme transition preserves theme without page errors', async ({ page }) => {
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  await login(page)
  await page.evaluate(() => {
    const start = document.startViewTransition.bind(document)
    document.startViewTransition = update => {
      const transition = start(update)
      // Deterministically reproduce a browser cancellation before ready resolves.
      transition.skipTransition()
      window.cancelledTransition = transition.finished
      return transition
    }
  })
  await page.getByRole('button', { name: 'dark', exact: true }).click()
  await page.setViewportSize({ width: 390, height: 844 })
  await page.evaluate(() => window.cancelledTransition)
  await expect(page.locator('html')).toHaveClass(/dark/)
  expect(errors).toEqual([])
})

test('logout broadcast rechecks an overlapping stale identity response', async ({ page, context }) => {
  await login(page)
  const second = await context.newPage()
  let release, captured
  const gate = new Promise(resolve => { release = resolve })
  const ready = new Promise(resolve => { captured = resolve })
  let calls = 0
  await second.route('**/api/v1/auth/me', async route => {
    calls++
    if (calls !== 1) return route.continue()
    const response = await route.fetch()
    captured()
    await gate
    await route.fulfill({ response })
  })
  await second.goto('/')
  await ready
  // Observe delivery rather than relying on a delay between the tabs.
  await second.evaluate(() => {
    const observer = new BroadcastChannel('file-platform-session')
    window.sessionBroadcast = new Promise(resolve => {
      observer.onmessage = () => { observer.close(); resolve() }
    })
  })
  await page.getByRole('button', { name: '退出登录' }).click()
  await second.evaluate(() => window.sessionBroadcast)
  release()
  await expect(second.getByRole('heading', { name: '欢迎回来' })).toBeVisible()
  expect(calls).toBe(2)
})
