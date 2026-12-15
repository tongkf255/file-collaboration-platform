import { test, expect } from '@playwright/test';
import fs from 'node:fs';
const account = () => JSON.parse(fs.readFileSync('.local/test-account.json', 'utf8'));
async function enter(page) {
  await page.goto('/'); await page.getByLabel('账号', { exact: true }).fill(account().username);
  await page.getByLabel('密码', { exact: true }).fill(account().password);
  await page.getByRole('button', { name: '登录工作空间' }).click();
  await page.getByRole('button', { name: '查看空间' }).first().click();
  await expect(page.getByText('此空间还没有文件。')).toBeVisible();
}
const file = (name, content) => ({ name, mimeType: 'text/plain', buffer: Buffer.from(content) });

test('personal file deletion confirms permanent removal', async ({ page }) => {
  await enter(page);
  await page.getByLabel('选择文件').setInputFiles(file('remove-personal.txt', 'personal'));
  await page.getByRole('button', { name: '开始上传', exact: true }).click();
  const row = page.getByRole('row').filter({ hasText: 'remove-personal.txt' });
  await expect(row).toBeVisible();
  await row.getByRole('button', { name: /^删\s*除$/ }).click();
  await expect(page.getByText('个人文件及全部历史版本将永久删除，不可撤回。确认后立即停止访问，底层清理完成后释放容量。')).toBeVisible();
  await page.getByRole('button', { name: '确认删除' }).click();
  await expect(row).toHaveCount(0);
  await page.getByRole('menuitem', { name: '团队回收站', exact: true }).click();
  await expect(page.getByText('暂无可查看的团队删除记录。')).toBeVisible();
});

test('team recycle bin shows actor and countdown, downloads and restores', async ({ page }) => {
  await enter(page);
  await page.getByRole('menuitem', { name: '团队管理', exact: true }).click();
  await page.getByLabel('团队名称').fill('文件删除验收');
  await page.getByLabel('负责人账号').fill(account().username);
  await page.getByRole('button', { name: '创建团队', exact: true }).click();
  await expect(page.getByRole('heading', { name: '文件删除验收', exact: true })).toBeVisible();
  await page.getByRole('menuitem', { name: '工作空间', exact: true }).click();
  const card = page.locator('.ant-card').filter({ hasText: '文件删除验收' });
  await card.getByRole('button', { name: '查看空间' }).click();
  const url = page.url();
  await page.getByLabel('选择文件').setInputFiles(file('team-deleted.txt', 'protected'));
  await page.getByRole('button', { name: '开始上传', exact: true }).click();
  const row = page.getByRole('row').filter({ hasText: 'team-deleted.txt' });
  await row.getByRole('button', { name: /^删\s*除$/ }).click();
  await page.getByRole('button', { name: '确认删除' }).click();
  await expect(row).toHaveCount(0);
  await page.getByRole('menuitem', { name: '团队回收站', exact: true }).click();
  const deleted = page.getByRole('row').filter({ hasText: 'team-deleted.txt' });
  await expect(deleted).toContainText(account().username);
  await expect(deleted).toContainText('天');
  const event = page.waitForEvent('download');
  await deleted.getByRole('button', { name: '下载核对' }).click();
  expect(fs.readFileSync(await (await event).path(), 'utf8')).toBe('protected');
  await page.screenshot({ path: '.local/screenshots-vben/team-recycle-bin.png', fullPage: true });
  await deleted.getByRole('button', { name: '撤回删除' }).click();
  await page.getByRole('dialog').getByRole('button', { name: '撤回删除' }).click();
  await expect(deleted).toHaveCount(0);
  await page.goto(url);
  await expect(page.getByRole('cell', { name: 'team-deleted.txt', exact: true })).toBeVisible();
});
test.beforeEach(async ({ request }) => {
  expect((await request.post('/api/__test/control', { headers: { 'X-Test-Control': account().control }, data: { action: 'reset' } })).ok()).toBeTruthy();
});
test('real upload, quota, fixed version download and new version preserve old bytes', async ({ page }) => {
  await enter(page);await page.getByLabel('选择文件').setInputFiles(file('验收.txt','original'));
  await page.getByRole('button',{name:'开始上传',exact:true}).click();
  await expect(page.getByText('文件已上传并通过校验。')).toBeVisible();
  await expect(page.getByLabel('选择文件')).toHaveValue('');
  const row=page.getByRole('row').filter({hasText:'验收.txt'});
  const downloadEvent=page.waitForEvent('download');await row.getByRole('button',{name:/^下\s*载$/}).click();
  const downloaded=await downloadEvent;expect(fs.readFileSync(await downloaded.path(),'utf8')).toBe('original');
  await row.getByRole('button',{name:'更新版本',exact:true}).click();
  await page.getByLabel('选择文件').setInputFiles(file('renamed.txt','updated'));
  await page.getByRole('button',{name:'上传新版本',exact:true}).click();
  await expect(row.getByRole('cell',{name:'2',exact:true})).toBeVisible();
  await page.screenshot({path:'.local/screenshots-vben/m2-space.png',fullPage:true});
  await row.getByRole('button',{name:'版本记录',exact:true}).click();
  const modal=page.getByRole('dialog');await expect(modal.getByRole('button',{name:'下载此版本'})).toHaveCount(2);
  const old=modal.getByRole('row').filter({has:page.getByRole('cell',{name:'1',exact:true})});
  const oldEvent=page.waitForEvent('download');await old.getByRole('button',{name:'下载此版本'}).click();
  expect(fs.readFileSync(await (await oldEvent).path(),'utf8')).toBe('original');
  await page.screenshot({path:'.local/screenshots-vben/m2-versions.png',fullPage:true});
});

for (const boundary of ['create', 'content']) {
  test(`lost ${boundary} response retries the original upload`, async ({ page }) => {
    await enter(page); let lose = true; const keys = [];
    page.on('request', request => { if (request.method() === 'POST' && /\/spaces\/[^/]+\/uploads$/.test(request.url())) keys.push(request.headers()['idempotency-key']); });
    await page.route(boundary === 'create' ? '**/spaces/*/uploads' : '**/uploads/*/content', async route => {
      const response = await route.fetch();
      if (lose) { lose = false; await route.abort('failed'); } else await route.fulfill({ response });
    });
    await page.getByLabel('选择文件').setInputFiles(file('uncertain.txt', 'uncertain'));
    await page.getByRole('button', { name: '开始上传', exact: true }).click();
    await expect(page.getByRole('button', { name: '核对状态并重试', exact: true })).toBeEnabled();
    await page.getByRole('button', { name: '核对状态并重试', exact: true }).click();
    await expect(page.getByText('文件已上传并通过校验。')).toBeVisible();
    expect(new Set(keys).size).toBe(1);
    await page.getByRole('button', { name: '版本记录', exact: true }).click();
    await expect(page.getByRole('dialog').getByRole('button', { name: '下载此版本' })).toHaveCount(1);
  });
}
test('lost completion response reconciles the same upload without duplicate versions',async({page})=>{
  await enter(page);let creates=0,lose=true;
  page.on('request',request=>{if(request.method()==='POST'&&/\/spaces\/[^/]+\/uploads$/.test(request.url()))creates++;});
  await page.route('**/uploads/*/complete',async route=>{const response=await route.fetch();if(lose){lose=false;await route.abort('failed');}else await route.fulfill({response});});
  await page.getByLabel('选择文件').setInputFiles(file('recover.txt','recover'));
  await page.getByRole('button',{name:'开始上传',exact:true}).click();
  await expect(page.getByRole('button',{name:'核对状态并重试',exact:true})).toBeEnabled();
  await page.getByRole('button',{name:'核对状态并重试',exact:true}).click();
  await expect(page.getByText('文件已上传并通过校验。')).toBeVisible();expect(creates).toBe(1);
  await page.getByRole('button',{name:'版本记录',exact:true}).click();
  await expect(page.getByRole('dialog').getByRole('button',{name:'下载此版本'})).toHaveCount(1);
});
test('cancel releases a staged reservation and resets selection',async({page})=>{
  await enter(page);await page.route('**/uploads/*/content',route=>route.abort('failed'));
  await page.getByLabel('选择文件').setInputFiles(file('cancel.txt','temporary'));
  await page.getByRole('button',{name:'开始上传',exact:true}).click();
  await expect(page.getByRole('button',{name:'核对状态并重试',exact:true})).toBeEnabled();
  await page.getByRole('button',{name:'取消上传',exact:true}).click();
  await expect(page.getByText('上传已取消。')).toBeVisible();await expect(page.getByLabel('选择文件')).toHaveValue('');
  await expect(page.getByText('上传预占 0 B')).toBeVisible();
});

for (const refusal of [
  { status: 409, code: 'upload_busy', message: '对象正在处理' },
  { status: 429, code: 'upload_capacity', message: '上传繁忙，请稍后重试' },
  { status: 503, code: 'service_unavailable', message: '服务暂不可用，请稍后重试' },
]) {
  test(`UPLOADING recovery preserves original attempt after ${refusal.status}`, async ({ page }) => {
    await enter(page); let creates = 0, puts = 0, completions = 0;
    page.on('request', request => {
      if (request.method() === 'POST' && /\/spaces\/[^/]+\/uploads$/.test(request.url())) creates++;
      if (request.method() === 'PUT' && /\/uploads\/[^/]+\/content$/.test(request.url())) puts++;
    });
    // Store real bytes but lose the acknowledgement. Model the observable
    // recovery state; backend fault tests exercise the actual WRITING lease.
    await page.route('**/uploads/*/content', async route => { await route.fetch(); await route.abort('failed'); });
    await page.route(/\/api\/v1\/uploads\/[^/]+$/, async route => {
      const response = await route.fetch();
      const body = await response.json();
      await route.fulfill({ response, json: { ...body, state: 'UPLOADING' } });
    });
    await page.route('**/uploads/*/complete', async route => {
      completions++;
      if (completions === 1) await route.fulfill({ status: refusal.status, json: { code: refusal.code, message: refusal.message, request_id: 'recovery-test', details: [] } });
      else await route.fulfill({ response: await route.fetch() });
    });
    await page.getByLabel('选择文件').setInputFiles(file('recovery-state.txt', 'retained bytes'));
    await page.getByRole('button', { name: '开始上传', exact: true }).click();
    const retry = page.getByRole('button', { name: '核对状态并重试', exact: true });
    await expect(retry).toBeEnabled(); await retry.click();
    await expect(page.getByRole('alert').filter({ hasText: refusal.message })).toBeVisible();
    await expect(page.getByText(/不会覆盖其他人的更新/)).toHaveCount(0);
    await expect(retry).toBeEnabled(); await retry.click();
    await expect(page.getByText('文件已上传并通过校验。')).toBeVisible();
    expect({ creates, puts, completions }).toEqual({ creates: 1, puts: 1, completions: 2 });
    await page.getByRole('button', { name: '版本记录', exact: true }).click();
    await expect(page.getByRole('dialog').getByRole('button', { name: '下载此版本' })).toHaveCount(1);
  });
}
