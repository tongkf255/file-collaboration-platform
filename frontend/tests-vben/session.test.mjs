import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
const source = fs.readFileSync(new URL('../../frontend-vben/apps/web-antd/src/platform/auth.js', import.meta.url), 'utf8').replace("import { reactive } from 'vue'", 'const reactive = value => value').replaceAll('export ', '')
function setup() {
  let broadcast
  const pending = []
  const messages = []
  const context = vm.createContext({ AbortController, setTimeout, clearTimeout, Date,
    BroadcastChannel: class { addEventListener(_, handler) { broadcast = handler } postMessage(message) { messages.push(message) } },
    fetch: (url) => new Promise((resolve, reject) => pending.push({ url, resolve, reject })),
  })
  vm.runInContext(source + '\nglobalThis.auth = { session, restoreSession, login, logout, changePassword }', context)
  return { ...context.auth, broadcast: () => broadcast(), pending, messages }
}
async function reply(app, path, status, data = {}) {
  const call = app.pending.shift()
  assert.equal(call?.url, `/api/v1/auth/${path}`)
  if (status === 0) call.reject(new TypeError('Network unavailable'))
  else call.resolve({ ok: status >= 200 && status < 300, status, headers: { get: () => null }, json: async () => data })
  await new Promise(resolve => setImmediate(resolve))
}
const user = { id: 'old', username: 'old', display_name: 'Old' }
const signedIn = app => Object.assign(app.session, { phase: 'authenticated', user })

test('maintenance me shows maintenance without treating cookie as expired', async () => {
  const app = setup(); signedIn(app)
  const result = app.restoreSession()
  await reply(app, 'me', 503, { code: 'maintenance', message: 'untrusted server text' })
  await result
  assert.equal(app.session.phase, 'unavailable')
  assert.equal(app.session.error, '维护中，请稍后重试。')
  assert.equal(app.session.notice, '')
  assert.deepEqual(app.messages, [])
})
test('password change expires local session and notifies other tabs', async () => {
  const app = setup(); signedIn(app)
  const result = app.changePassword('current-password', 'changed-password')
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  await reply(app, 'password', 204)
  assert.equal(await result, true)
  assert.equal(app.session.user, null)
  assert.equal(app.session.phase, 'anonymous')
  assert.deepEqual(app.messages, ['changed'])
})
test('stale successful password change still notifies and rechecks identity', async () => {
  const app = setup(); signedIn(app)
  const result = app.changePassword('current-password', 'changed-password')
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  app.broadcast()
  await reply(app, 'password', 204)
  await reply(app, 'me', 401)
  assert.equal(await result, false)
  assert.equal(app.session.user, null)
  assert.deepEqual(app.messages, ['changed'])
})
for (const operation of ['login', 'logout']) test(`successful stale ${operation} still notifies other tabs`, async () => {
  const app = setup(); signedIn(app)
  const result = app[operation]('old', 'password')
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  app.broadcast()
  await reply(app, operation, operation === 'login' ? 200 : 204, { user })
  await reply(app, 'me', 401)
  assert.equal(await result, false)
  assert.deepEqual(app.messages, ['changed'])
})
test('broadcast invalidates in-flight me and schedules a final check', async () => {
  const app = setup()
  app.restoreSession()
  app.broadcast()
  await reply(app, 'me', 200, { user })
  assert.notEqual(app.session.phase, 'authenticated')
  await reply(app, 'me', 401)
  assert.equal(app.session.phase, 'anonymous')
})
test('broadcast during login prevents stale user write and revalidates when idle', async () => {
  const app = setup()
  const result = app.login('old', 'password')
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  app.broadcast()
  await reply(app, 'login', 200, { user })
  assert.notEqual(app.session.phase, 'authenticated')
  await reply(app, 'me', 401)
  assert.equal(await result, false)
  assert.equal(app.session.phase, 'anonymous')
})
test('broadcast during logout prevents stale anonymous write', async () => {
  const app = setup(); signedIn(app)
  const result = app.logout()
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  app.broadcast()
  await reply(app, 'logout', 204)
  assert.equal(app.session.phase, 'authenticated')
  await reply(app, 'me', 200, { user: { ...user, id: 'new' } })
  assert.equal(await result, false)
  assert.equal(app.session.user.id, 'new')
})
test('expired cookie logout clears local state only after me confirms 401', async () => {
  const app = setup(); signedIn(app)
  const result = app.logout()
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  await reply(app, 'logout', 403)
  await reply(app, 'me', 401)
  assert.equal(await result, true)
  assert.equal(app.session.phase, 'anonymous')
})
for (const status of [200, 403, 503, 0]) test(`logout 403 with me ${status} retains local state and error`, async () => {
  const app = setup(); signedIn(app)
  const result = app.logout()
  await reply(app, 'csrf', 200, { csrf_token: 'test' })
  await reply(app, 'logout', 403)
  await reply(app, 'me', status, { user })
  assert.equal(await result, false)
  assert.equal(app.session.phase, 'authenticated')
  assert.match(app.session.error, /未能确认退出/)
})
