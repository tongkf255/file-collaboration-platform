<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { useRoute } from 'vue-router';
import { Card, Button, Alert, Spin, Tag, Progress, Modal, Pagination } from 'ant-design-vue';
import { api, uploadContent, downloadVersion, identityGuard } from './api';
import ImageJobs from './ImageJobs.vue';
const imageJobs = ref(null);
function imageEligible(file) { return /\.(jpe?g|png|webp)$/i.test(file.name) && file.size <= 20 * 1048576; }
const route = useRoute(), space = ref(null), listing = ref(null), error = ref(''), loading = ref(false), page = ref(1);
const selected = ref(null), input = ref(null), target = ref(null), busy = ref(false), progress = ref(0), stage = ref(''), uploadError = ref(''), success = ref('');
const attempt = ref(null), versions = ref(null), versionFile = ref(null), versionLoading = ref(false), versionError = ref(''), downloading = ref(false);
const versionPage = ref(1), versionTotal = ref(0);
let generation = 0, viewVersion = 0;
const controller = ref(null);
function operationGuard() { const identity = identityGuard(), version = viewVersion; return () => { identity(); if (version !== viewVersion) throw new Error('页面已切换，请返回原空间核对上传结果。'); }; }
const limit = computed(() => Math.min(listing.value?.max_file_bytes || 104857600, 104857600));
function bytes(n) { return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MiB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KiB` : `${n} B`; }
function time(value) { return new Date(/[Z+]|\d-\d\d:\d\d$/.test(value) ? value : `${value}Z`).toLocaleString('zh-CN', { hour12: false }); }
async function load() {
  const token = ++generation; loading.value = true; error.value = '';
  try {
    const id = encodeURIComponent(String(route.params.id));
    const [info, files] = await Promise.all([api(`/spaces/${id}`), api(`/spaces/${id}/files?limit=20&offset=${(page.value - 1) * 20}`)]);
    if (token !== generation) return; space.value = info; listing.value = files;
  } catch (e) { if (token === generation) { error.value = e.message; listing.value = null; } }
  finally { if (token === generation) loading.value = false; }
}
function choose(event) { selected.value = event.target.files?.[0] || null; uploadError.value = ''; success.value = ''; }
function reset() { selected.value = null; target.value = null; attempt.value = null; progress.value = 0; stage.value = ''; if (input.value) input.value.value = ''; }
function update(file) { reset(); target.value = { ...file }; success.value = ''; input.value?.click(); }
async function publish(current, check) {
  if (current.state === 'COMPLETED') return current;
  if (current.state === 'CREATED') {
    if (!selected.value) throw new Error('请取消此次上传后重新选择文件。');
    stage.value = '正在传输'; controller.value = new AbortController();
    await uploadContent(current.id, selected.value, { signal: controller.value.signal, onProgress: value => progress.value = value }); check();
  } else if (!['UPLOADING', 'VERIFYING'].includes(current.state)) {
    throw new Error('此次上传已结束或过期。请取消记录后重新选择文件。');
  }
  // The server alone can decide whether a previous transfer's lease has ended
  // and verify its stored object. Never retransmit uncertain UPLOADING bytes.
  stage.value = '正在校验并发布'; check();
  return api(`/uploads/${encodeURIComponent(current.id)}/complete`, { method: 'POST', body: {} });
}
async function submit() {
  if (busy.value || !selected.value && !attempt.value) return;
  const check = operationGuard(); busy.value = true; uploadError.value = ''; success.value = '';
  try {
    if (!attempt.value) {
      if (selected.value.size > limit.value) throw new Error(`单个文件不能超过 ${bytes(limit.value)}。`);
      stage.value = '正在计算文件校验值';
      const hash = await crypto.subtle.digest('SHA-256', await selected.value.arrayBuffer()); check();
      const payload = { name: target.value?.name || selected.value.name, size: selected.value.size, sha256: Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join(''), ...(target.value ? { file_id: target.value.id, base_revision: target.value.revision } : {}) };
      attempt.value = { key: crypto.randomUUID(), payload, id: null };
    }
    const record = attempt.value; check();
    // An uncertain create repeats the same key and payload, never creates another attempt.
    const current = record.id ? await api(`/uploads/${encodeURIComponent(record.id)}`) : await api(`/spaces/${encodeURIComponent(String(route.params.id))}/uploads`, { method: 'POST', body: record.payload, idempotencyKey: record.key });
    check(); record.id = current.id;
    const result = await publish(current, check); check();
    if (result.state !== 'COMPLETED') throw new Error('尚未确认发布成功，请核对状态。');
    reset(); success.value = '文件已上传并通过校验。'; await load();
  } catch (e) {
    uploadError.value = ['revision_conflict', 'name_conflict'].includes(e.code)
      ? `${e.message} 请刷新文件列表核对最新版本；不会覆盖其他人的更新。`
      : e.code === 'upload_busy' ? `${e.message} 请稍后再次核对状态。` : e.message;
  }
  finally { busy.value = false; controller.value = null; }
}
async function cancel() {
  controller.value?.abort(); if (busy.value) { stage.value = '正在停止传输'; return; }
  busy.value = true; uploadError.value = '';
  try {
    const record = attempt.value;
    if (record) {
      // Recover a lost create response using its original key before cancellation.
      if (!record.id) record.id = (await api(`/spaces/${encodeURIComponent(String(route.params.id))}/uploads`, { method: 'POST', body: record.payload, idempotencyKey: record.key })).id;
      await api(`/uploads/${encodeURIComponent(record.id)}`, { method: 'DELETE' });
    }
    reset(); success.value = '上传已取消。'; await load();
  } catch (e) { uploadError.value = e.message; }
  finally { busy.value = false; }
}
async function showVersions(file, requestedPage = 1) {
  const check = operationGuard(); versionPage.value = requestedPage;
  versionFile.value = file; versions.value = null; versionError.value = ''; versionLoading.value = true;
  try { const result = await api(`/files/${encodeURIComponent(file.id)}/versions?limit=20&offset=${(requestedPage - 1) * 20}`); check(); if (versionFile.value?.id !== file.id || versionPage.value !== requestedPage) return; versions.value = result.items; versionTotal.value = result.total; }
  catch (e) { versionError.value = e.message; }
  finally { versionLoading.value = false; }
}
function removeFile(file) {
  Modal.confirm({ title: `删除“${file.name}”？`,
    content: space.value.kind === 'TEAM' ? '文件及全部历史版本将隐藏并保留7天。管理员、团队负责人和删除者可在保护期内撤回；期间继续占用容量。' : '个人文件及全部历史版本将永久删除，不可撤回。确认后立即停止访问，底层清理完成后释放容量。',
    okText: '确认删除', cancelText: '取消', okButtonProps: { danger: true },
    async onOk() {
      try { await api(`/files/${encodeURIComponent(file.id)}`, { method: 'DELETE' });
        success.value = space.value.kind === 'TEAM' ? '文件已移入团队回收站，保护期7天。' : '文件已删除，不可撤回；底层清理完成后释放容量。';
        await load();
      } catch (e) { error.value = e.message; throw e; }
    },
  });
}
async function download(file, version) {
  if (downloading.value) return; downloading.value = true; error.value = '';
  try { await downloadVersion(file.id, version, file.name); }
  catch (e) { error.value = e.message || '下载未完成，请稍后重试。'; }
  finally { downloading.value = false; }
}
watch(() => route.params.id, () => { viewVersion++; controller.value?.abort(); reset(); versionFile.value = null; versions.value = null; space.value = null; listing.value = null; page.value = 1; void load(); }, { immediate: true });
onBeforeUnmount(() => { viewVersion++; generation++; controller.value?.abort(); });
</script>
<template>
  <main class="fp-page">
    <div class="fp-title"><h1>空间详情</h1><RouterLink to="/overview">返回工作空间</RouterLink></div>
    <Alert v-if="error" class="fp-alert" :message="error" type="error" role="alert"><template #description><Button @click="load">刷新文件列表</Button></template></Alert>
    <Spin v-if="loading && !space" />
    <template v-if="space">
      <Card><Tag>{{ space.kind === 'PERSONAL' ? '个人空间' : '团队空间' }}</Tag><h2 class="fp-section">{{ space.name }}</h2>
        <p class="fp-muted">{{ space.kind === 'PERSONAL' ? '此空间仅属于你。' : '团队空间由团队所有，访问权限随成员关系生效。' }}</p>
        <template v-if="listing"><div class="file-quota"><span>已用 <strong>{{ bytes(listing.quota.used_bytes) }}</strong></span><span>上传预占 {{ bytes(listing.quota.reserved_bytes) }}</span><span>总容量 {{ bytes(listing.quota.limit_bytes) }}</span></div><Progress :percent="Math.min(100, Math.round((listing.quota.used_bytes + listing.quota.reserved_bytes) / listing.quota.limit_bytes * 100))" /><p class="fp-muted">历史版本计入容量。单文件上限 {{ bytes(limit) }}。目录、分享和预览待开放。</p></template>
      </Card>
      <Card v-if="listing?.can_upload" class="fp-form-card" title="上传文件">
        <p v-if="target" class="fp-muted">更新版本：{{ target.name }}（基于修订 {{ target.revision }}）</p>
        <label for="space-file">选择文件</label><input id="space-file" ref="input" type="file" :disabled="busy || !!attempt" @change="choose" />
        <p v-if="selected" class="fp-muted">{{ selected.name }} · {{ bytes(selected.size) }}</p>
        <p v-if="stage" role="status" class="fp-muted">{{ stage }}{{ busy ? '…' : '' }}</p><Progress v-if="attempt" :percent="progress" :status="uploadError ? 'exception' : 'normal'" />
        <Alert v-if="uploadError" class="fp-alert" type="error" :message="uploadError" role="alert" />
        <div class="fp-actions"><Button type="primary" :loading="busy" :disabled="!selected && !attempt" @click="submit">{{ attempt ? '核对状态并重试' : target ? '上传新版本' : '开始上传' }}</Button><Button v-if="selected || attempt" :disabled="busy && !controller" @click="cancel">{{ busy ? '停止传输' : '取消上传' }}</Button></div>
      </Card>
      <p v-else-if="listing" class="fp-muted">你可以查看文件信息；可用操作由当前空间权限决定。</p>
      <Alert v-if="success" class="fp-alert" type="success" :message="success" role="status" />
      <div class="fp-title"><h2 class="fp-section">文件</h2><Button :loading="loading" @click="load">刷新文件列表</Button></div>
      <div v-if="listing?.items.length" class="fp-table-wrap"><table class="fp-table"><thead><tr><th>名称</th><th>大小</th><th>修订</th><th>创建时间</th><th>操作</th></tr></thead><tbody><tr v-for="file in listing.items" :key="file.id"><td>{{ file.name }}</td><td>{{ bytes(file.size) }}</td><td>{{ file.revision }}</td><td>{{ time(file.created_at) }}</td><td><div class="fp-actions"><Button v-if="listing?.can_download" :disabled="downloading" @click="download(file, file.current_version_id)">下载</Button><Button @click="showVersions(file)">版本记录</Button><Button v-if="listing.can_update" :disabled="busy || !!attempt" @click="update(file)">更新版本</Button><Button v-if="listing.can_upload && listing.can_download && imageEligible(file)" @click="imageJobs?.create(file, 'THUMBNAIL')">生成缩略图</Button><Button v-if="listing.can_upload && listing.can_download && imageEligible(file)" @click="imageJobs?.create(file, 'COMPRESS')">压缩图片</Button><Button v-if="listing.can_delete" danger :disabled="busy || !!attempt" @click="removeFile(file)">删除</Button></div></td></tr></tbody></table></div>
      <div v-else-if="listing" class="fp-list-state">此空间还没有文件。</div>
      <Pagination v-if="listing?.total > 20" class="fp-pagination" :current="page" :total="listing.total" :page-size="20" :show-size-changer="false" @change="page = $event; load()" />
      <ImageJobs v-if="listing" :key="space.id" ref="imageJobs" :space-id="space.id" :can-upload="listing.can_upload && listing.can_download" :can-download="listing.can_download" @changed="load" />
    </template>
    <Modal :open="!!versionFile" title="版本记录" :footer="null" width="760px" @cancel="versionFile = null"><p class="fp-muted">{{ versionFile?.name }} · 下载固定版本，避免更新过程中内容变化。</p><Spin v-if="versionLoading" /><Alert v-if="versionError" type="error" :message="versionError" /><div v-if="versions" class="fp-table-wrap"><table class="fp-table"><thead><tr><th>版本</th><th>大小</th><th>时间</th><th>操作</th></tr></thead><tbody><tr v-for="version in versions" :key="version.id"><td>{{ version.version_no }}</td><td>{{ bytes(version.size) }}</td><td>{{ time(version.created_at) }}</td><td><Button v-if="listing?.can_download" :disabled="downloading" @click="download(versionFile, version.id)">下载此版本</Button><details><summary>SHA-256 校验值</summary><code class="file-hash">{{ version.sha256 }}</code></details></td></tr></tbody></table></div><Pagination v-if="versionTotal > 20" :current="versionPage" :total="versionTotal" :page-size="20" :show-size-changer="false" @change="showVersions(versionFile, $event)" /></Modal>
  </main>
</template>
<style scoped>
.file-quota{display:flex;flex-wrap:wrap;gap:24px;margin-top:22px}.file-hash{display:block;white-space:normal;overflow-wrap:anywhere;max-width:240px}input[type=file]{display:block;margin:12px 0 20px;max-width:100%}label{font-weight:500}.fp-actions{flex-wrap:wrap}
input[type=file]::file-selector-button{margin-right:12px;padding:6px 16px;border:1px solid #d9d9d9;border-radius:6px;background:#fafafa;color:#1f2937;font:inherit;cursor:pointer;transition:border-color .2s,color .2s,background .2s}
input[type=file]:not(:disabled)::file-selector-button:hover{border-color:#1677ff;background:#eff6ff;color:#1677ff}
input[type=file]:focus-visible{outline:2px solid #1677ff;outline-offset:4px;border-radius:6px}
input[type=file]:disabled::file-selector-button{background:#f5f5f5;border-color:#d9d9d9;color:#999;cursor:not-allowed}
</style>
