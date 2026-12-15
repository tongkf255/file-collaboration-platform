import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source = fs.readFileSync(new URL('../../frontend-vben/apps/web-antd/src/platform/api.js', import.meta.url), 'utf8').replace(/^import .*$/gm, '').replaceAll('export ', '');
function setup() {
  const pending = [];
  const context = vm.createContext({ AbortController, setTimeout, clearTimeout,
    reactive: value => value, ref: value => ({ value }), onScopeDispose() {},
    session: { user: { id: 'admin' } }, epoch: 1, restoreSession: async () => {},
    fetch: url => new Promise(resolve => pending.push({ url, resolve })),
  });
  vm.runInContext('const getSessionVersion = () => epoch;\n' + source + '\nglobalThis.apiTools = { api, capabilities, loadCapabilities };', context);
  return { ...context.apiTools, context, pending };
}
async function reply(app, data) {
  app.pending.shift().resolve({ ok: true, status: 200, json: async () => data });
  await new Promise(resolve => setImmediate(resolve));
}
test('business write stops when identity changes during CSRF fetch', async () => {
  const app = setup();
  const result = app.api('/teams', { method: 'POST', body: { name: 'sensitive' } }).catch(e => e);
  app.context.epoch++;
  await reply(app, { csrf_token: 'new-cookie-token' });
  assert.equal(app.pending.length, 0, 'must not submit an old form with the new identity');
  assert.match((await result).message, /登录状态/);
});
test('permission response from the previous session is discarded', async () => {
  const app = setup();
  const result = app.loadCapabilities();
  app.context.epoch++;
  await reply(app, { can_manage_users: true, can_manage_teams: true, can_read_audit: true });
  await result;
  assert.equal(app.capabilities.can_manage_users, false);
});
