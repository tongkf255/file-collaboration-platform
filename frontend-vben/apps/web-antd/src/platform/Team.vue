<script setup>
import { onMounted, reactive, ref } from 'vue';
import { useRoute } from 'vue-router';
import { Alert, Button, Card, Input, Modal } from 'ant-design-vue';
import { api, useList } from './api';
import ListStatus from './ListStatus.vue';
const route = useRoute(), team = ref(null), failure = ref(''), busy = ref(false), target = ref(null), detailsLoading = ref(false);
const endpoint = `/teams/${encodeURIComponent(String(route.params.id))}`;
const { items, total, page, loading, error, load } = useList(`${endpoint}/members`);
const form = reactive({ username: '', role_id: 'team_reader' });
const roles = [{ value: 'team_reader', label: '只读成员' }, { value: 'team_collaborator', label: '协作成员' }, { value: 'team_owner', label: '团队负责人' }];
async function refresh() {
  team.value = null; failure.value = ''; detailsLoading.value = true;
  try { team.value = await api(endpoint); await load(); } catch (e) { failure.value = e.message; }
  finally { detailsLoading.value = false; }
}
async function add() {
  if (busy.value) return; busy.value = true; failure.value = '';
  try { await api(`${endpoint}/members`, { method: 'POST', body: { ...form } }); form.username = ''; page.value = 1; await refresh(); }
  catch (e) { failure.value = e.message; } finally { busy.value = false; }
}
async function updateMember() {
  if (busy.value || !target.value) return; busy.value = true; failure.value = '';
  const chosen = target.value;
  try { await api(`${endpoint}/members/${chosen.user_id}`, { method: chosen.remove ? 'DELETE' : 'PATCH', ...(chosen.remove ? {} : { body: { role_id: chosen.role_id } }) }); target.value = null; await refresh(); }
  catch (e) { failure.value = e.message; target.value = null; } finally { busy.value = false; }
}
onMounted(refresh);
</script>
<template><main class="fp-page"><div class="fp-title"><div><h1>团队成员</h1><p>{{ team?.name }}</p></div><RouterLink to="/teams">返回团队列表</RouterLink></div>
  <div v-if="detailsLoading && !team" class="fp-list-state" role="status">正在加载团队…</div>
  <Alert v-if="failure" :message="failure" type="error" role="alert" class="fp-alert"><template #description><Button :disabled="busy" @click="refresh">重试</Button></template></Alert>
  <Card v-if="team?.can_manage_members" title="添加成员" class="fp-form-card"><form class="fp-form-grid" @submit.prevent="add"><div><label for="member-name">成员账号</label><Input id="member-name" v-model:value="form.username" required :maxlength="64" /></div><div><label for="member-role">成员角色</label><select id="member-role" v-model="form.role_id" class="fp-select"><option v-for="role in roles" :key="role.value" :value="role.value">{{ role.label }}</option></select></div><Button html-type="submit" type="primary" :loading="busy" :disabled="busy">添加成员</Button></form><p class="fp-muted">团队至少保留一位有效负责人。移除成员后，新请求立即失去团队访问权。</p></Card>
  <ListStatus v-if="team" :loading="loading" :error="error" :total="total" :page="page" :empty="items.length === 0" @retry="refresh" @page="page = $event; load()"><div class="fp-table-wrap"><table class="fp-table"><thead><tr><th>账号</th><th>显示名称</th><th>角色</th><th>操作</th></tr></thead><tbody><tr v-for="member in items" :key="member.user_id"><td>{{ member.username }}</td><td>{{ member.display_name }}</td><td>{{ roles.find(r => r.value === member.role_id)?.label || member.role_id }}</td><td><div v-if="team.can_manage_members" class="fp-actions"><Button size="small" :disabled="busy" @click="target = { ...member, remove: false }">调整角色</Button><Button size="small" danger :disabled="busy" @click="target = { ...member, remove: true }">移除</Button></div><span v-else class="fp-muted">—</span></td></tr></tbody></table></div></ListStatus>
  <Modal :open="!!target" :title="target?.remove ? '移除团队成员' : '调整成员角色'" :ok-text="target?.remove ? '确认移除' : '保存角色'" cancel-text="取消" :confirm-loading="busy" :closable="!busy" :mask-closable="false" :cancel-button-props="{ disabled: busy }" @cancel="target = null" @ok="updateMember"><p>{{ target?.username }}</p><p v-if="target?.remove">确认移除该成员？团队所有的文件仍保留在团队。</p><template v-else-if="target"><label for="edit-role">新的成员角色</label><select id="edit-role" v-model="target.role_id" class="fp-select"><option v-for="role in roles" :key="role.value" :value="role.value">{{ role.label }}</option></select></template></Modal>
</main></template>
