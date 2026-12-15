import { onScopeDispose, reactive, ref } from 'vue';
import { getSessionVersion, restoreSession, session } from './auth';

export const capabilities = reactive({ can_manage_users: false, can_manage_teams: false, can_read_audit: false, error: '' });
let contextVersion = 0;
export class BusinessError extends Error {
  constructor(status, message, code = '') { super(message); this.status = status; this.code = code; }
}
export async function api(path, { method = 'GET', body, idempotencyKey } = {}) {
  const version = getSessionVersion(), user = session.user?.id;
  function checkIdentity() {
    if (version !== getSessionVersion() || user !== session.user?.id) throw new BusinessError(0, '登录状态已变化，请刷新后重试。');
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const headers = {};
    if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
    if (method !== 'GET') {
      const csrfResponse = await fetch('/api/v1/auth/csrf', { credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
      if (!csrfResponse.ok) throw new BusinessError(csrfResponse.status, '安全校验未完成，请刷新后重试。');
      const csrf = await csrfResponse.json();
      checkIdentity();
      if (typeof csrf.csrf_token !== 'string') throw new Error('Invalid CSRF response');
      headers['X-CSRF-Token'] = csrf.csrf_token;
      headers['Content-Type'] = 'application/json';
    }
    const response = await fetch(`/api/v1${path}`, { method, headers, credentials: 'same-origin', cache: 'no-store', signal: controller.signal, ...(body === undefined ? {} : { body: JSON.stringify(body) }) });
    checkIdentity();
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      if (response.status === 401) await restoreSession({ background: true });
      const defaults = { 401: '登录已失效，请重新登录。', 403: '你没有执行此操作的权限。', 404: '内容不存在或你没有访问权限。', 409: '当前状态不允许此操作，请刷新列表后核对。', 422: '请检查填写内容。', 503: '服务暂不可用，请稍后重试。' };
      throw new BusinessError(response.status, typeof data.message === 'string' ? data.message : (defaults[response.status] || '操作未完成，请稍后重试。'), data.code);
    }
    const data = response.status === 204 ? null : await response.json();
    checkIdentity();
    return data;
  } catch (error) {
    if (error instanceof BusinessError) throw error;
    throw new BusinessError(0, method === 'GET' ? '连接中断，请重试。' : '未能确认操作结果，请刷新列表后核对，避免重复提交。');
  } finally { clearTimeout(timer); }
}

// Capture the actor once for the entire transfer, including its CSRF round trip.
export function identityGuard() {
  const version = getSessionVersion(), user = session.user?.id;
  return () => {
    if (version !== getSessionVersion() || user !== session.user?.id || !user) throw new BusinessError(0, '登录状态已变化，请刷新后重试。');
  };
}

export async function uploadContent(id, file, { signal, onProgress = () => {} } = {}) {
  const check = identityGuard();
  try {
    const response = await fetch('/api/v1/auth/csrf', { credentials: 'same-origin', cache: 'no-store', signal: signal || AbortSignal.timeout(10000) });
    if (!response.ok) throw new BusinessError(response.status, '安全校验未完成，请刷新后重试。');
    const csrf = await response.json(); check();
    if (typeof csrf.csrf_token !== 'string') throw new BusinessError(0, '安全校验未完成。');
    return await new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const abort = () => xhr.abort();
      const finish = (fn, value) => { signal?.removeEventListener('abort', abort); fn(value); };
      xhr.open('PUT', `/api/v1/uploads/${encodeURIComponent(id)}/content`);
      xhr.timeout = 300000;
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.setRequestHeader('X-CSRF-Token', csrf.csrf_token);
      xhr.upload.onprogress = event => { if (event.lengthComputable) onProgress(Math.round(event.loaded / event.total * 100)); };
      xhr.onload = () => {
        try {
          check();
          const data = JSON.parse(xhr.responseText || '{}');
          if (xhr.status < 200 || xhr.status >= 300) throw new BusinessError(xhr.status, data.message || '文件传输未完成，请核对上传状态。', data.code);
          finish(resolve, data);
        } catch (error) { finish(reject, error); }
      };
      xhr.onerror = xhr.ontimeout = () => finish(reject, new BusinessError(0, '连接中断，上传结果待核对。'));
      xhr.onabort = () => finish(reject, new BusinessError(0, '传输已停止，请取消上传或核对状态。'));
      signal?.addEventListener('abort', abort, { once: true });
      if (signal?.aborted) { finish(reject, new BusinessError(0, '传输已停止。')); return; }
      check(); xhr.send(file);
    });
  } catch (error) {
    if (error instanceof BusinessError) throw error;
    throw new BusinessError(0, '文件传输结果待核对，请重试核对状态。');
  }
}

export async function downloadVersion(fileId, versionId, name) {
  const check = identityGuard();
  const response = await fetch(`/api/v1/files/${encodeURIComponent(fileId)}/versions/${encodeURIComponent(versionId)}/content`, { credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(300000) });
  check();
  if (!response.ok) throw new BusinessError(response.status, '下载失败，文件可能已不可访问，请刷新后重试。');
  const blob = await response.blob(); check();
  const url = URL.createObjectURL(blob), link = document.createElement('a');
  link.href = url; link.download = name; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

export async function loadCapabilities() {
  const version = ++contextVersion;
  Object.assign(capabilities, { can_manage_users: false, can_manage_teams: false, can_read_audit: false, error: '' });
  if (!session.user || session.user.must_change_password) return;
  try {
    const data = await api('/iam/context');
    if (version === contextVersion) Object.assign(capabilities, {
      can_manage_users: data.can_manage_users === true, can_manage_teams: data.can_manage_teams === true, can_read_audit: data.can_read_audit === true,
    });
  } catch (error) { if (version === contextVersion) capabilities.error = error.message; }
}

export function useList(path) {
  const items = ref([]), total = ref(0), page = ref(1), loading = ref(false), error = ref('');
  let generation = 0;
  onScopeDispose(() => generation++);
  async function load() {
    const version = ++generation, user = session.user?.id;
    loading.value = true; error.value = ''; items.value = [];
    try {
      const data = await api(`${typeof path === 'function' ? path() : path}?limit=20&offset=${(page.value - 1) * 20}`);
      if (version !== generation || user !== session.user?.id) return;
      items.value = data.items; total.value = data.total;
    } catch (failure) { if (version === generation && user === session.user?.id) error.value = failure.message; }
    finally { if (version === generation) loading.value = false; }
  }
  return { items, total, page, loading, error, load };
}
