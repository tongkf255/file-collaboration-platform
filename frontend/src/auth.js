import { reactive } from 'vue'

export const session = reactive({ phase: 'loading', user: null, busy: false, error: '', requestId: '', retryUntil: 0, notice: '' })
let generation = 0
let restoring = false
const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel('file-platform-session') : null

class ApiError extends Error {
  constructor(status, id = '', retry = 0) { super('API request failed'); this.status = status; this.id = id; this.retry = retry }
}

async function request(path, options = {}) {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 10000)
  try {
    const response = await fetch(`/api/v1/auth/${path}`, { ...options, credentials: 'same-origin', cache: 'no-store', signal: controller.signal })
    const id = response.headers.get('X-Request-ID') || ''
    if (!response.ok) {
      const retry = Number(response.headers.get('Retry-After'))
      throw new ApiError(response.status, /^[\da-f-]{36}$/i.test(id) ? id : '', Number.isFinite(retry) ? Math.min(Math.max(retry, 1), 3600) : 60)
    }
    if (response.status === 204) return null
    return await response.json()
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError(0)
  } finally { clearTimeout(timeout) }
}

function clearError() { session.error = ''; session.requestId = '' }
function showError(error, logout = false) {
  const messages = { 0: '连接暂时中断，请检查网络后重试。', 401: '账号或密码不正确，请重新输入。', 403: '安全校验未通过，请刷新页面后重试。', 422: '请检查账号和密码的填写格式。', 429: '登录尝试过于频繁，请稍后再试。', 503: '服务暂时不可用，请稍后重试。' }
  session.error = logout ? '未能确认退出登录，请重试。' : (messages[error.status] || '请求未完成，请稍后重试。')
  session.requestId = error.id || ''
  if (error.status === 429) session.retryUntil = Date.now() + (error.retry || 60) * 1000
}

function readUser(data) {
  if (!data?.user || typeof data.user.id !== 'string' || typeof data.user.username !== 'string' || typeof data.user.display_name !== 'string') throw new ApiError(0)
  return data.user
}

export async function restoreSession({ background = false } = {}) {
  if (restoring || session.busy) return
  restoring = true
  const version = generation
  if (!background) { session.phase = 'loading'; clearError() }
  try {
    const user = readUser(await request('me'))
    if (version !== generation) return
    session.user = user; session.phase = 'authenticated'; clearError()
  } catch (error) {
    if (version !== generation) return
    if (error.status === 401) {
      if (session.user) session.notice = '登录状态已失效，请重新登录。'
      session.user = null; session.phase = 'anonymous'; clearError()
    } else {
      session.user = null; session.phase = 'unavailable'; showError(error)
    }
  } finally { restoring = false }
}

async function write(path, body) {
  // Obtain a fresh value for the current cookie, including after activity in another tab.
  const csrf = await request('csrf')
  if (typeof csrf?.csrf_token !== 'string') throw new ApiError(0)
  return request(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf.csrf_token }, body: JSON.stringify(body) })
}

export async function login(username, password) {
  if (session.busy || Date.now() < session.retryUntil) return false
  generation++; session.busy = true; session.notice = ''; clearError()
  try {
    const data = await write('login', { username, password })
    session.user = readUser(data); session.phase = 'authenticated'; session.retryUntil = 0
    channel?.postMessage('changed')
    return true
  } catch (error) { showError(error); return false }
  finally { session.busy = false }
}

export async function logout() {
  if (session.busy) return false
  generation++; session.busy = true; clearError()
  try {
    await write('logout', {})
    session.user = null; session.phase = 'anonymous'; session.notice = '你已安全退出。'
    channel?.postMessage('changed')
    return true
  } catch (error) { showError(error, true); return false }
  finally { session.busy = false }
}

channel?.addEventListener('message', () => restoreSession({ background: true }))
