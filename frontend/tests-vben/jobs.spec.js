import { test, expect } from '@playwright/test';
import fs from 'node:fs';
const account = () => JSON.parse(fs.readFileSync('.local/test-account.json', 'utf8'));
async function control(request, action, extra = {}) {
  const response = await request.post('/api/__test/control', { headers: { 'X-Test-Control': account().control }, data: { action, ...extra } });
  expect(response.ok()).toBeTruthy(); return response.json();
}
async function enter(page, name = 'image.png', valid = true) {
  await page.goto('/'); await page.getByLabel('账号', { exact: true }).fill(account().username);
  await page.getByLabel('密码', { exact: true }).fill(account().password);
  await page.getByRole('button', { name: '登录工作空间' }).click();
  await page.getByRole('button', { name: '查看空间' }).first().click();
  const buffer = valid ? Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=', 'base64') : Buffer.from('not an image');
  await page.getByLabel('选择文件').setInputFiles({ name, mimeType: 'image/png', buffer });
  await page.getByRole('button', { name: '开始上传', exact: true }).click();
  await expect(page.getByText('文件已上传并通过校验。')).toBeVisible();
}
async function create(page) {
  await page.getByRole('button', { name: '生成缩略图', exact: true }).first().click();
  await expect(page.getByRole('dialog')).toContainText('白色');
  await page.getByRole('dialog').getByRole('button', { name: '确认创建任务' }).click();
}
test.beforeEach(async ({ request }) => { await control(request, 'reset'); });
test('real image job publishes downloadable JPEG and keeps source', async ({ page, request }) => {
  await enter(page); await create(page);
  const jobs = page.getByRole('region', { name: '图片任务' });
  await expect(jobs).toContainText('排队中');
  await control(request, 'process_jobs');
  await expect(jobs).toContainText('已完成');
  const event = page.waitForEvent('download'); await jobs.getByRole('button', { name: '下载结果' }).click();
  const data = fs.readFileSync(await (await event).path()); expect(data.subarray(0, 2).toString('hex')).toBe('ffd8');
  await expect(page.getByRole('cell', { name: 'image.png', exact: true })).toHaveCount(1);
  await page.screenshot({ path: '.local/screenshots-vben/m3-jobs.png', fullPage: true });
});
test('invalid image fails with real reason, explicit retry can be cancelled', async ({ page, request }) => {
  await enter(page, 'invalid.png', false); await create(page);
  const jobs = page.getByRole('region', { name: '图片任务' });
  await expect(jobs).toContainText('排队中');
  await control(request, 'process_jobs');
  await expect(jobs).toContainText('图片损坏');
  await jobs.getByRole('button', { name: '重试任务' }).click();
  await expect(jobs).toContainText('排队中');
  await jobs.getByRole('button', { name: '取消任务' }).click();
  await expect(jobs).toContainText('已取消');
});
test('uncertain create reuses its idempotency key', async ({ page }) => {
  await enter(page); let lose = true; const keys = [];
  await page.route('**/spaces/*/jobs', async route => {
    if (route.request().method() !== 'POST') return route.continue();
    keys.push(route.request().headers()['idempotency-key']); const response = await route.fetch();
    if (lose) { lose = false; await route.abort('failed'); } else await route.fulfill({ response });
  });
  await create(page);
  await page.getByRole('button', { name: '核对任务创建结果' }).click();
  const jobs = page.getByRole('region', { name: '图片任务' });
  await expect(jobs.locator('tbody tr')).toHaveCount(1); expect(keys).toHaveLength(2); expect(new Set(keys).size).toBe(1);
});
test('read-only space hides image creation actions while preserving downloads', async ({ page, request }) => {
  await enter(page); await control(request, 'readonly_space'); await page.reload();
  await expect(page.getByText('你可以查看和下载文件，当前没有上传权限。')).toBeVisible();
  await expect(page.getByRole('button', { name: '生成缩略图', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: '压缩图片', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /^下\s*载$/ })).toBeEnabled();
});

test('server error after create keeps original key for reconciliation', async ({ page }) => {
  await enter(page); let lose = true; const keys = [];
  await page.route('**/spaces/*/jobs', async route => {
    if (route.request().method() !== 'POST') return route.continue();
    keys.push(route.request().headers()['idempotency-key']); const response = await route.fetch();
    if (lose) { lose = false; await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: { message: '暂时不可用' } }) }); }
    else await route.fulfill({ response });
  });
  await create(page);
  await page.getByRole('button', { name: '核对任务创建结果' }).click();
  await expect(page.getByRole('region', { name: '图片任务' }).locator('tbody tr')).toHaveCount(1);
  expect(keys).toHaveLength(2); expect(new Set(keys).size).toBe(1);
});
test('active task polling stops after leaving its space', async ({ page }) => {
  await enter(page); await create(page);
  await expect(page.getByRole('region', { name: '图片任务' })).toContainText('排队中');
  await page.getByRole('link', { name: '返回工作空间' }).click();
  await expect(page.getByRole('heading', { name: '我的空间', exact: true })).toBeVisible();
  let polls = 0; page.on('request', request => { if (request.method() === 'GET' && /\/jobs\?/.test(request.url())) polls++; });
  await page.waitForTimeout(3500); expect(polls).toBe(0);
});
test('cross-tab logout closes image confirmation without creating a task', async ({ page, context }) => {
  await enter(page); await page.getByRole('button', { name: '生成缩略图', exact: true }).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  let creates = 0; page.on('request', request => { if (request.method() === 'POST' && /\/jobs$/.test(request.url())) creates++; });
  const other = await context.newPage(); await other.goto('/');
  await other.getByRole('button', { name: '退出登录', exact: true }).click();
  await expect(page.getByRole('button', { name: '登录工作空间', exact: true })).toBeVisible();
  await expect(page.getByRole('dialog')).toHaveCount(0); expect(creates).toBe(0);
});
