import { test, expect } from '@playwright/test';
import fs from 'node:fs';
const account = () => JSON.parse(fs.readFileSync('.local/test-account.json', 'utf8'));
async function login(page, username = account().username, password = account().password) {
  await page.goto('/');
  await page.getByLabel('账号', { exact: true }).fill(username);
  await page.getByLabel('密码', { exact: true }).fill(password);
  await page.getByRole('button', { name: '登录工作空间' }).click();
  await expect(page.getByRole('button', { name: '退出登录', exact: true })).toBeVisible();
}
test.beforeEach(async ({ request }) => {
  expect((await request.post('/api/__test/control', { headers: { 'X-Test-Control': account().control }, data: { action: 'reset' } })).ok()).toBeTruthy();
});

test('workspace loads a real personal space and file empty state', async ({ page }) => {
  await login(page);
  await expect(page.getByRole('heading', { name: '我的空间', exact: true })).toBeVisible();
  await expect(page.getByText('个人空间', { exact: true }).first()).toBeVisible();
  await page.getByRole('button', { name: '查看空间' }).first().click();
  await expect(page.getByRole('heading', { name: '空间详情' })).toBeVisible();
  await expect(page.getByText('此空间还没有文件。')).toBeVisible();
});

test('explicit owner excludes creator, team and user deletion and readable audit', async ({ page }) => {
  await login(page);
  await page.getByRole('menuitem', { name: '用户管理', exact: true }).click();
  await page.getByLabel('新用户账号').fill('delete_owner');
  await page.getByLabel('显示名称', { exact: true }).fill('待删除负责人');
  await page.getByLabel('临时密码').fill('Temporary-owner-123!');
  await page.getByRole('button', { name: '创建用户', exact: true }).click();
  await expect(page.getByRole('cell', { name: 'delete_owner', exact: true })).toBeVisible();
  await page.getByRole('menuitem', { name: '团队管理', exact: true }).click();
  await expect(page.getByLabel('负责人账号')).toHaveValue('');
  await page.getByLabel('团队名称').fill('删除验收团队');
  await page.getByLabel('负责人账号').fill('delete_owner');
  await expect(page.locator('#owner-options option[value="delete_owner"]')).toHaveCount(1);
  await page.getByRole('button', { name: '创建团队', exact: true }).click();
  await page.getByRole('button', { name: '查看成员' }).click();
  await expect(page.getByRole('cell', { name: 'delete_owner', exact: true })).toBeVisible();
  await expect(page.getByRole('cell', { name: account().username, exact: true })).toHaveCount(0);
  await page.getByRole('link', { name: '返回团队列表' }).click();
  await page.getByRole('button', { name: '删除团队', exact: true }).click();
  await expect(page.getByRole('button', { name: '确认删除团队' })).toBeDisabled();
  await page.getByLabel('输入团队名称以确认：删除验收团队').fill('删除验收团队');
  await page.getByRole('button', { name: '确认删除团队' }).click();
  await expect(page.getByRole('heading', { name: '删除验收团队' })).toHaveCount(0);
  await expect(page.getByRole('dialog')).toBeHidden();
  await page.getByRole('menuitem', { name: '用户管理', exact: true }).click();
  await page.getByRole('row').filter({ hasText: 'delete_owner' }).getByRole('button', { name: '删除用户' }).click();
  await expect(page.getByRole('button', { name: '确认删除用户' })).toBeDisabled();
  await page.getByLabel('输入用户账号以确认：delete_owner').fill('delete_owner');
  await page.getByRole('button', { name: '确认删除用户' }).click();
  await expect(page.getByRole('cell', { name: 'delete_owner', exact: true })).toHaveCount(0);
  await page.getByRole('menuitem', { name: '操作审计', exact: true }).click();
  await expect(page.getByRole('columnheader', { name: '操作者账号' })).toBeVisible();
  await expect(page.getByRole('cell', { name: account().username, exact: true }).first()).toBeVisible();
  const latest = page.locator('tbody tr').first();
  await expect(latest.getByText('操作者标识', { exact: true })).toBeHidden();
  await latest.getByText('查看标识', { exact: true }).click();
  await expect(latest.getByText('操作者标识', { exact: true })).toBeVisible();
  await page.screenshot({ path: '.local/screenshots-vben/directory-audit.png', fullPage: true });
});

test('admin creates user and team, changes membership and reads persisted audit', async ({ page }) => {
  await login(page);
  await page.getByRole('menuitem', { name: '用户管理', exact: true }).click();
  await page.getByLabel('新用户账号').fill('member_a');
  await page.getByLabel('显示名称', { exact: true }).fill('测试成员甲');
  await page.getByLabel('临时密码').fill('Temporary-member-123!');
  await page.getByRole('button', { name: '创建用户', exact: true }).click();
  await expect(page.getByRole('cell', { name: 'member_a', exact: true })).toBeVisible();
  await expect(page.getByLabel('临时密码')).toHaveValue('');
  await page.screenshot({ path: '.local/screenshots-vben/m1-users.png', fullPage: true });
  await page.getByRole('menuitem', { name: '团队管理', exact: true }).click();
  await page.getByLabel('团队名称').fill('浏览器验收团队');
  await page.getByLabel('负责人账号').fill(account().username);
  await page.getByRole('button', { name: '创建团队', exact: true }).click();
  await page.getByRole('button', { name: '查看成员' }).first().click();
  await page.getByLabel('成员账号').fill('member_a');
  await page.getByRole('button', { name: '添加成员' }).click();
  const row = page.getByRole('row').filter({ hasText: 'member_a' });
  await expect(row).toBeVisible();
  await row.getByRole('button', { name: '调整角色' }).click();
  await page.getByLabel('新的成员角色').selectOption('team_collaborator');
  await page.getByRole('button', { name: '保存角色' }).click();
  await expect(row.getByRole('cell', { name: '协作成员', exact: true })).toBeVisible();
  await expect(page.getByRole('dialog')).toBeHidden();
  await page.screenshot({ path: '.local/screenshots-vben/m1-team.png', fullPage: true });
  const owner = page.getByRole('row').filter({ hasText: account().username });
  await owner.getByRole('button', { name: /移\s*除/ }).click();
  await page.getByRole('button', { name: '确认移除' }).click();
  await expect(page.getByRole('alert')).toBeVisible();
  await expect(owner).toBeVisible();
  await row.getByRole('button', { name: /移\s*除/ }).click();
  await page.getByRole('button', { name: '确认移除' }).click();
  await expect(row).toHaveCount(0);
  await page.getByRole('menuitem', { name: '用户管理', exact: true }).click();
  const memberRow = page.getByRole('row').filter({ hasText: 'member_a' });
  await memberRow.getByRole('button', { name: /停\s*用/ }).click();
  await page.getByRole('button', { name: '确认修改', exact: true }).click();
  await expect(memberRow.getByRole('cell', { name: '停用', exact: true })).toBeVisible();
  await memberRow.getByRole('button', { name: /启\s*用/ }).click();
  await page.getByRole('button', { name: '确认修改', exact: true }).click();
  await expect(memberRow.getByRole('cell', { name: '启用', exact: true })).toBeVisible();
  await page.getByRole('menuitem', { name: '操作审计', exact: true }).click();
  await expect(page.getByRole('heading', { name: '操作审计', exact: true })).toBeVisible();
  await expect(page.locator('tbody tr').first()).toBeVisible();
  await page.reload();
  await expect(page.locator('tbody tr').first()).toBeVisible();
  await page.screenshot({ path: '.local/screenshots-vben/m1-audit.png', fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator('[data-layout-region=sidebar]')).toBeHidden();
  await expect(page.getByRole('heading', { name: '操作审计', exact: true })).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.screenshot({ path: '.local/screenshots-vben/m1-audit-mobile.png', fullPage: true });
});

test('new member must change temporary password and has no administration menu', async ({ page }) => {
  await login(page);
  const result = await page.evaluate(async () => {
    const csrf = await (await fetch('/api/v1/auth/csrf')).json();
    return (await fetch('/api/v1/users', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.csrf_token }, body: JSON.stringify({ username: 'first_login', display_name: '首次登录成员', password: 'Temporary-member-123!' }) })).status;
  });
  expect(result).toBe(201);
  await page.getByRole('button', { name: '退出登录', exact: true }).click();
  await login(page, 'first_login', 'Temporary-member-123!');
  await expect(page.getByText('首次登录，请先修改临时密码。')).toBeVisible();
  await page.goto('/#/teams');
  await expect(page).toHaveURL(/#\/account$/);
  await expect(page.getByRole('heading', { name: '团队管理', exact: true })).toHaveCount(0);
  expect((await business(page, '/teams')).status).toBe(403);
  await page.getByLabel('当前密码').fill('Temporary-member-123!');
  await page.getByLabel('新密码', { exact: true }).fill('Changed-member-123!');
  await page.getByLabel('确认新密码').fill('Changed-member-123!');
  await page.getByRole('button', { name: '修改密码', exact: true }).click();
  await expect(page.getByRole('heading', { name: '欢迎回来', exact: true })).toBeVisible();
  await login(page, 'first_login', 'Changed-member-123!');
  await expect(page.getByRole('heading', { name: '我的空间', exact: true })).toBeVisible();
  await expect(page.getByRole('menuitem', { name: '用户管理', exact: true })).toHaveCount(0);
  await page.goto('/#/users');
  await expect(page.getByRole('alert')).toContainText('权限');
});

test('space loading failure is visible and retry restores data', async ({ page }) => {
  await page.route('**/api/v1/spaces?*', r => r.fulfill({ status: 503, json: { message: '服务暂不可用，请稍后重试' } }));
  await login(page);
  await expect(page.getByRole('alert')).toContainText('服务暂不可用');
  await page.unroute('**/api/v1/spaces?*');
  await page.getByRole('button', { name: /重\s*试/ }).click();
  await expect(page.getByText('个人空间', { exact: true }).first()).toBeVisible();
});

test('permission context failure exposes a retry and restores admin menu', async ({ page }) => {
  await page.route('**/api/v1/iam/context', r => r.fulfill({ status: 503, json: {} }));
  await login(page);
  await expect(page.getByRole('button', { name: '重新加载权限' })).toBeVisible();
  await expect(page.getByRole('menuitem', { name: '用户管理', exact: true })).toHaveCount(0);
  await page.unroute('**/api/v1/iam/context');
  await page.getByRole('button', { name: '重新加载权限' }).click();
  await expect(page.getByRole('menuitem', { name: '用户管理', exact: true })).toBeVisible();
});

test('team detail shows progress while metadata is pending', async ({ page }) => {
  await login(page);
  const team = (await business(page, '/teams', 'POST', { name: '加载验收团队', owner_username: account().username })).data;
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  await page.route(`**/api/v1/teams/${team.id}`, async route => { await gate; await route.continue(); });
  try {
    await page.goto(`/#/teams/${team.id}`);
    await expect(page.getByRole('status')).toContainText('正在加载');
  } finally { release(); }
  await expect(page.getByRole('cell', { name: account().username, exact: true })).toBeVisible();
});

async function business(page, path, method = 'GET', body) {
  return page.evaluate(async ({ path, method, body }) => {
    const headers = { 'Content-Type': 'application/json' };
    if (method !== 'GET') headers['X-CSRF-Token'] = (await (await fetch('/api/v1/auth/csrf')).json()).csrf_token;
    const response = await fetch(`/api/v1${path}`, { method, headers, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
    return { status: response.status, data: response.status === 204 ? null : await response.json() };
  }, { path, method, body });
}
const temporary = 'Temporary-member-123!', changed = 'Changed-member-123!';
async function createMember(page, username) {
  const result = await business(page, '/users', 'POST', { username, display_name: username, password: temporary });
  expect(result.status).toBe(201);
  return result.data;
}
async function activate(page, username) {
  expect((await business(page, '/auth/login', 'POST', { username, password: temporary })).status).toBe(200);
  expect((await business(page, '/auth/password', 'POST', { current_password: temporary, new_password: changed })).status).toBe(204);
  expect((await business(page, '/auth/login', 'POST', { username, password: changed })).status).toBe(200);
}

test('account replacement in another tab clears already rendered administration data', async ({ page }) => {
  await login(page);
  await createMember(page, 'replacement');
  await page.getByRole('menuitem', { name: '用户管理', exact: true }).click();
  await expect(page.getByRole('cell', { name: account().username, exact: true })).toBeVisible();
  await activate(page, 'replacement');
  await page.evaluate(() => { const c = new BroadcastChannel('file-platform-session'); c.postMessage('changed'); c.close(); });
  await expect(page.locator('.fp-user')).toContainText('replacement');
  await expect(page.getByRole('cell', { name: account().username, exact: true })).toHaveCount(0);
  await expect(page.getByRole('alert')).toContainText('权限');
});

test('two teams and personal spaces remain isolated and removal denies the next request', async ({ page, browser }) => {
  await login(page);
  const adminSpace = (await business(page, '/spaces')).data.items[0];
  const alice = await createMember(page, 'alice_owner'), bob = await createMember(page, 'bob_owner');
  const teamA = (await business(page, '/teams', 'POST', { name: '团队甲', owner_username: alice.username })).data;
  const teamB = (await business(page, '/teams', 'POST', { name: '团队乙', owner_username: bob.username })).data;
  expect((await business(page, '/spaces')).data.total).toBe(1);
  const memberContext = await browser.newContext({ ignoreHTTPSErrors: true });
  const member = await memberContext.newPage();
  try {
    await member.goto('https://127.0.0.1:4173/');
    await activate(member, alice.username);
    await member.goto('https://127.0.0.1:4173/#/overview');
    await member.reload();
    await expect(member.getByRole('heading', { name: '我的空间', exact: true })).toBeVisible();
    await expect(member.getByRole('heading', { name: '团队甲', exact: true })).toBeVisible();
    await expect(member.getByRole('heading', { name: '团队乙', exact: true })).toHaveCount(0);
    const spaces = (await business(member, '/spaces')).data.items;
    const teamSpace = spaces.find(s => s.team_id === teamA.id);
    expect((await business(page, `/spaces/${teamSpace.id}`)).status).toBe(403);
    await member.goto(`https://127.0.0.1:4173/#/spaces/${adminSpace.id}`);
    await expect(member.getByRole('alert')).toContainText('权限');
    await member.goto(`https://127.0.0.1:4173/#/teams/${teamB.id}`);
    await expect(member.getByRole('alert')).toContainText('权限');
    await member.goto(`https://127.0.0.1:4173/#/teams/${teamA.id}`);
    await expect(member.getByLabel('成员账号')).toBeVisible();
    expect((await business(member, `/teams/${teamA.id}/members`, 'POST', { username: bob.username, role_id: 'platform_admin' })).status).toBe(422);
    // Add a second owner before removing Alice, preserving the last-owner rule.
    expect((await business(page, `/teams/${teamA.id}/members`, 'POST', { username: bob.username, role_id: 'team_owner' })).status).toBe(201);
    expect((await business(page, `/teams/${teamA.id}/members/${alice.id}`, 'DELETE')).status).toBe(204);
    await member.goto(`https://127.0.0.1:4173/#/spaces/${teamSpace.id}`);
    await expect(member.getByRole('alert')).toContainText('权限');
    expect((await business(member, `/spaces/${teamSpace.id}`)).status).toBe(403);
  } finally { await memberContext.close(); }
});
