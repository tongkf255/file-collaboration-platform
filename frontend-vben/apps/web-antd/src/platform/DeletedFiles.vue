<script setup>
import { ref, onMounted, onBeforeUnmount } from 'vue';
import { Alert, Button, Card, Modal, Pagination } from 'ant-design-vue';
import { api, downloadVersion } from './api';
const items = ref([]), total = ref(0), page = ref(1), error = ref(''), loading = ref(false), busy = ref(false), now = ref(Date.now());
const stamp = value => new Date(/[Z+]|\d-\d\d:\d\d$/.test(value) ? value : `${value}Z`).getTime();
const time = value => new Date(stamp(value)).toLocaleString('zh-CN', { hour12: false });
function remaining(file) {
  const seconds = Math.max(0, Math.ceil((file.deadline - now.value) / 1000));
  const minutes = Math.ceil(seconds / 60);
  return minutes ? `${Math.floor(minutes / 1440)}天 ${Math.floor(minutes % 1440 / 60)}小时 ${minutes % 60}分钟` : '保护期已结束，等待清理';
}
const restorable = file => file.can_restore && file.deadline > now.value;
async function load() {
  loading.value = true; error.value = '';
  try { const result = await api(`/deleted-files?limit=20&offset=${(page.value - 1) * 20}`);
    now.value = Date.now(); items.value = result.items.map(file => ({ ...file, deadline: now.value + file.remaining_seconds * 1000 })); total.value = result.total;
  } catch (e) { error.value = e.message; }
  finally { loading.value = false; }
}
function restore(file) {
  Modal.confirm({ title: `撤回“${file.name}”的删除？`, content: '文件及全部历史版本将恢复到原团队空间。', okText: '撤回删除', cancelText: '取消',
    async onOk() { busy.value = true;
      try { await api(`/files/${encodeURIComponent(file.id)}/restore`, { method: 'POST' }); await load(); }
      catch (e) { error.value = e.message; throw e; }
      finally { busy.value = false; }
    },
  });
}
async function download(file) {
  busy.value = true; error.value = '';
  try { await downloadVersion(file.id, file.current_version_id, file.name); }
  catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
let timer;
onMounted(() => { void load(); timer = setInterval(() => { now.value = Date.now(); }, 1000); });
onBeforeUnmount(() => clearInterval(timer));
</script>
<template>
  <main class="fp-page">
    <div class="fp-title"><h1>团队回收站</h1><Button :loading="loading" @click="load">刷新</Button></div>
    <Card><p>团队文件删除后保留7天，期间仍占用空间容量。管理员和团队负责人可查看本权限范围内的记录；删除者可查看自己删除的文件。</p><p class="fp-muted">保护期内可下载核对内容或撤回删除，撤回会恢复全部历史版本。到期后不可撤回，系统自动清理。个人文件永久删除，不进入此列表。</p></Card>
    <Alert v-if="error" class="fp-alert" type="error" :message="error" role="alert" />
    <div v-if="items.length" class="fp-table-wrap"><table class="fp-table"><thead><tr><th>文件</th><th>团队空间</th><th>删除账号</th><th>删除时间</th><th>剩余保护期</th><th>操作</th></tr></thead><tbody><tr v-for="file in items" :key="file.id"><td>{{ file.name }}</td><td>{{ file.space_name }}</td><td>{{ file.deleted_by }}</td><td>{{ time(file.deleted_at) }}</td><td :title="`截止时间：${time(file.purge_after)}`">{{ remaining(file) }}</td><td><div class="fp-actions"><Button :disabled="busy || !restorable(file)" @click="download(file)">下载核对</Button><Button :disabled="busy || !restorable(file)" @click="restore(file)">撤回删除</Button></div></td></tr></tbody></table></div>
    <p v-else-if="!loading" class="fp-list-state">暂无可查看的团队删除记录。</p>
    <Pagination v-if="total > 20" :current="page" :total="total" :page-size="20" :show-size-changer="false" @change="page = $event; load()" />
  </main>
</template>
