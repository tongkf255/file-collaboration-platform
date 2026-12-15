<script setup>
import { onBeforeUnmount, onMounted, ref } from 'vue';
import { Alert, Button, Card, Modal, Pagination, Tag } from 'ant-design-vue';
import { api, downloadVersion, identityGuard } from './api';
const props = defineProps({ spaceId: { type: String, required: true }, canUpload: Boolean, canDownload: Boolean });
const emit = defineEmits(['changed']);
const items = ref([]), total = ref(0), page = ref(1), loading = ref(false), busy = ref(false), error = ref(''), draft = ref(null), pending = ref(null);
const states = { QUEUED: ['排队中', 'blue'], RUNNING: ['处理中', 'processing'], SUCCEEDED: ['已完成', 'success'], FAILED: ['失败', 'error'], CANCELLED: ['已取消', 'default'] };
let alive = true, generation = 0, timer;
const actor = identityGuard();
function check() { actor(); if (!alive) throw new Error('页面已切换。'); }
function current() { try { check(); return true; } catch { return false; } }
async function load() {
  if (!current()) return;
  clearTimeout(timer); const version = ++generation; loading.value = true;
  try {
    const result = await api(`/spaces/${encodeURIComponent(props.spaceId)}/jobs?limit=20&offset=${(page.value - 1) * 20}`);
    check(); if (version !== generation) return;
    const changed = items.value.some(old => result.items.some(job => job.id === old.id && job.state !== old.state));
    items.value = result.items; total.value = result.total;
    if (changed) emit('changed');
    if (result.items.some(job => ['QUEUED', 'RUNNING'].includes(job.state))) timer = setTimeout(load, 3000);
  } catch (e) { if (current() && version === generation) error.value = e.message; }
  finally { if (current() && version === generation) loading.value = false; }
}
function create(file, kind) {
  if (!current() || !props.canUpload || busy.value || pending.value) return;
  draft.value = { name: file.name, version: file.revision, version_id: file.current_version_id, kind };
}
async function submit() {
  if (!current() || busy.value) return;
  if (!pending.value) {
    if (!draft.value || !props.canUpload) return;
    pending.value = { key: crypto.randomUUID(), payload: { version_id: draft.value.version_id, kind: draft.value.kind } };
  }
  const record = pending.value; draft.value = null; busy.value = true; error.value = '';
  try {
    check(); await api(`/spaces/${encodeURIComponent(props.spaceId)}/jobs`, { method: 'POST', body: record.payload, idempotencyKey: record.key }); check();
    pending.value = null; page.value = 1; await load(); check(); emit('changed');
  } catch (e) {
    if (current()) { error.value = e.message; if (e.status >= 400 && e.status < 500) pending.value = null; }
  } finally { if (current()) busy.value = false; }
}
async function act(job, action) {
  if (!current() || busy.value || pending.value) return;
  busy.value = true; error.value = '';
  try { check(); await api(`/jobs/${encodeURIComponent(job.id)}/${action}`, { method: 'POST', body: {} }); check(); await load(); check(); emit('changed'); }
  catch (e) { if (current()) { error.value = e.message; await load(); } }
  finally { if (current()) busy.value = false; }
}
async function download(job) {
  if (!current() || busy.value) return;
  busy.value = true; error.value = '';
  try {
    if (!job.result_version_id) throw new Error('结果已不可访问，请刷新任务列表。');
    await downloadVersion(job.result_file_id, job.result_version_id, `${job.kind === 'THUMBNAIL' ? '缩略图' : '压缩图片'}-${job.id}.jpg`); check();
  } catch (e) { if (current()) error.value = e.message; }
  finally { if (current()) busy.value = false; }
}
defineExpose({ create });
onMounted(load);
onBeforeUnmount(() => { alive = false; generation++; clearTimeout(timer); });
</script>
<template>
  <section aria-label="图片任务">
    <Card class="fp-form-card">
      <div class="fp-title"><h2 class="fp-section">图片任务</h2><Button :loading="loading" @click="error = ''; load()">刷新任务</Button></div>
      <p class="fp-muted">支持 JPEG、PNG、WebP 静态图片，最大 20 MiB、2000 万像素；实际格式与限制由服务器校验。结果保存为独立文件，原文件不变。</p>
      <Alert v-if="error" class="fp-alert" type="error" :message="error" role="alert" />
      <Alert v-if="pending" class="fp-alert" type="warning" message="任务创建结果待核对，请使用原请求核对，避免重复创建。" />
      <Button v-if="pending" :loading="busy" @click="submit">核对任务创建结果</Button>
      <div v-if="items.length" class="fp-table-wrap"><table class="fp-table"><thead><tr><th>输入文件</th><th>处理方式</th><th>状态</th><th>发起人</th><th>操作</th></tr></thead><tbody>
        <tr v-for="job in items" :key="job.id"><td>{{ job.input_name }}<p class="fp-muted">版本 {{ job.input_version_no }}</p></td><td>{{ job.kind === 'THUMBNAIL' ? '缩略图' : '压缩图片' }}</td><td><Tag :color="states[job.state]?.[1]">{{ states[job.state]?.[0] || job.state }}</Tag><p v-if="job.error_message" class="fp-muted">{{ job.error_message }}</p></td><td>{{ job.created_by }}</td><td><div class="fp-actions">
          <Button v-if="props.canDownload && job.state === 'SUCCEEDED' && job.result_file_id" :disabled="busy" @click="download(job)">下载结果</Button>
          <Button v-if="job.can_cancel" :disabled="busy || !!pending" @click="act(job, 'cancel')">取消任务</Button>
          <Button v-if="job.can_retry" :disabled="busy || !!pending" @click="act(job, 'retry')">重试任务</Button>
        </div></td></tr>
      </tbody></table></div>
      <p v-else-if="!loading" class="fp-muted">暂无图片任务。</p>
      <Pagination v-if="total > 20" :current="page" :total="total" :page-size="20" :show-size-changer="false" @change="page = $event; load()" />
    </Card>
    <Modal :open="!!draft" title="创建图片任务" ok-text="确认创建任务" cancel-text="取消" @ok="submit" @cancel="draft = null">
      <p>{{ draft?.name }} · 当前修订 {{ draft?.version }}（处理此刻选定的文件版本）</p>
      <p>结果转换为 JPEG，移除元数据，透明背景合成为白色。原文件保持不变。</p>
      <p>{{ draft?.kind === 'THUMBNAIL' ? '缩略图最长边 512 像素，预占最多 2 MiB 容量。' : '压缩图片最长边 1920 像素，预占最多 10 MiB 容量。' }}不放大原图；成功后按实际结果大小计入配额，失败或取消释放预占。</p>
    </Modal>
  </section>
</template>
