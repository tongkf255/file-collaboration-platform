<script setup>
import { onMounted, reactive, ref } from 'vue';
import { Alert, Button, Card, Input, Modal, Tag } from 'ant-design-vue';
import { api, capabilities, useList } from './api';
import { session } from './auth';
import ListStatus from './ListStatus.vue';
const { items, total, page, loading, error, load } = useList('/users');
const form = reactive({ username: '', display_name: '', password: '' }), busy = ref(false), failure = ref(''), notice = ref(''), target = ref(null);
const deletion = ref(null), confirmation = ref('');
async function remove() {
  if (busy.value || !deletion.value || confirmation.value !== deletion.value.username) return;
  busy.value = true; failure.value = ''; notice.value = '';
  try { await api(`/users/${deletion.value.id}`, { method: 'DELETE' }); deletion.value = null; confirmation.value = ''; notice.value = '账号已删除，原登录会话和成员权限已失效；历史审计保留。'; page.value = 1; await load(); }
  catch (e) { failure.value = e.message; deletion.value = null; } finally { busy.value = false; }
}
async function create() {
  if (busy.value) return;
  busy.value = true; failure.value = ''; notice.value = '';
  try { await api('/users', { method: 'POST', body: { ...form } }); form.username = ''; form.display_name = ''; notice.value = '账号已创建，请通过私下渠道交付临时密码；首次登录必须修改。'; page.value = 1; await load(); }
  catch (e) { failure.value = e.message; }
  finally { form.password = ''; busy.value = false; }
}
async function changeStatus() {
  if (busy.value || !target.value) return;
  busy.value = true; failure.value = ''; notice.value = '';
  try { await api(`/users/${target.value.id}`, { method: 'PATCH', body: { status: target.value.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE' } }); target.value = null; notice.value = '账号状态已更新。'; await load(); }
  catch (e) { failure.value = e.message; target.value = null; }
  finally { busy.value = false; }
}
onMounted(load);
</script>
<template><main class="fp-page"><div class="fp-title"><h1>用户管理</h1><Button :disabled="loading || busy" @click="load">刷新列表</Button></div>
  <Alert v-if="failure" :message="failure" type="error" role="alert" class="fp-alert" /><Alert v-if="notice" :message="notice" type="success" role="status" class="fp-alert" />
  <Card v-if="capabilities.can_manage_users" title="创建用户" class="fp-form-card"><form class="fp-form-grid" @submit.prevent="create"><div><label for="new-username">新用户账号</label><Input id="new-username" v-model:value="form.username" required pattern="[A-Za-z0-9][A-Za-z0-9_.-]{2,63}" :maxlength="64" autocomplete="off" /></div><div><label for="new-name">显示名称</label><Input id="new-name" v-model:value="form.display_name" required :maxlength="128" /></div><div><label for="new-password">临时密码</label><Input id="new-password" v-model:value="form.password" type="password" required :minlength="12" :maxlength="128" autocomplete="new-password" /></div><Button html-type="submit" type="primary" :loading="busy" :disabled="busy">创建用户</Button></form><p class="fp-muted">账号为 3–64 位字母、数字、点、下划线或连字符；密码为 12–128 位。新用户需先改密。</p></Card>
  <ListStatus :loading="loading" :error="error" :total="total" :page="page" :empty="items.length === 0" @retry="load" @page="page = $event; load()"><div class="fp-table-wrap"><table class="fp-table"><thead><tr><th>账号</th><th>显示名称</th><th>状态</th><th>首次改密</th><th>操作</th></tr></thead><tbody><tr v-for="user in items" :key="user.id"><td>{{ user.username }}</td><td>{{ user.display_name }}</td><td><Tag :color="user.status === 'ACTIVE' ? 'success' : 'default'">{{ user.status === 'ACTIVE' ? '启用' : '停用' }}</Tag></td><td>{{ user.must_change_password ? '待完成' : '已完成' }}</td><td><Button v-if="capabilities.can_manage_users" size="small" :disabled="busy || user.id === session.user?.id" @click="target = user">{{ user.status === 'ACTIVE' ? '停用' : '启用' }}</Button> <Button v-if="capabilities.can_manage_users" size="small" danger :disabled="busy || user.id === session.user?.id" @click="deletion = user; confirmation = ''">删除用户</Button></td></tr></tbody></table></div></ListStatus>
  <Modal :open="!!target" title="确认修改账号状态" ok-text="确认修改" cancel-text="取消" :confirm-loading="busy" :closable="!busy" :mask-closable="false" :cancel-button-props="{ disabled: busy }" @cancel="target = null" @ok="changeStatus"><p>账号：{{ target?.username }}。停用将立即阻止后续请求；启用后需重新登录。</p></Modal>
  <Modal :open="!!deletion" title="删除用户" ok-text="确认删除用户" cancel-text="取消" :confirm-loading="busy" :ok-button-props="{ disabled: busy || confirmation !== deletion?.username, danger: true }" :cancel-button-props="{ disabled: busy }" :closable="!busy" :mask-closable="false" @cancel="deletion = null" @ok="remove"><p>账号将从用户列表移除，不能再登录或重新启用，原账号名保留不再分配。历史审计及必要关联记录保留。若其为团队唯一负责人，请先移交或删除团队。</p><label for="delete-user-confirm">输入用户账号以确认：{{ deletion?.username }}</label><Input id="delete-user-confirm" v-model:value="confirmation" autocomplete="off" /></Modal>
</main></template>
