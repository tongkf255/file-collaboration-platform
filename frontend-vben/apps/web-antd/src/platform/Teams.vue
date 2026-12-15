<script setup>
import { onMounted, onScopeDispose, reactive, ref } from 'vue';
import { Alert, Button, Card, Input, Tag, Modal } from 'ant-design-vue';
import { api, capabilities, useList } from './api';
import ListStatus from './ListStatus.vue';
const { items, total, page, loading, error, load } = useList('/teams');
const form = reactive({ name: '', owner_username: '' }), busy = ref(false), failure = ref('');
const target = ref(null), confirmation = ref(''), owners = ref([]), ownerError = ref('');
let ownerVersion = 0, ownerTimer;
function searchOwners() {
  clearTimeout(ownerTimer); const version = ++ownerVersion; ownerError.value = '';
  ownerTimer = setTimeout(async () => {
    try { const data = await api(`/users?active_only=true&limit=50&search=${encodeURIComponent(form.owner_username)}`); if (version === ownerVersion) owners.value = data.items; }
    catch (e) { if (version === ownerVersion) ownerError.value = e.message; }
  }, 200);
}
onScopeDispose(() => { clearTimeout(ownerTimer); ownerVersion++; });
async function remove() {
  if (busy.value || !target.value || confirmation.value !== target.value.name) return;
  busy.value = true; failure.value = '';
  try { await api(`/teams/${target.value.id}`, { method: 'DELETE' }); target.value = null; confirmation.value = ''; page.value = 1; await load(); }
  catch (e) { failure.value = e.message; target.value = null; } finally { busy.value = false; }
}
async function create() {
  if (busy.value) return; busy.value = true; failure.value = '';
  try { await api('/teams', { method: 'POST', body: { ...form } }); form.name = ''; form.owner_username = ''; page.value = 1; await load(); }
  catch (e) { failure.value = e.message; } finally { busy.value = false; }
}
onMounted(load);
</script>
<template><main class="fp-page"><div class="fp-title"><h1>团队管理</h1><Button :disabled="loading || busy" @click="load">刷新列表</Button></div><p class="fp-muted">团队管理权限和团队空间访问权限分别校验；管理团队不会自动获得文件访问权。</p>
  <Alert v-if="failure" :message="failure" type="error" role="alert" class="fp-alert" /><Card v-if="capabilities.can_manage_teams" title="创建团队" class="fp-form-card"><form class="fp-form-grid" @submit.prevent="create"><div><label for="team-name">团队名称</label><Input id="team-name" v-model:value="form.name" required :maxlength="128" /></div><div><label for="owner-name">负责人账号</label><Input id="owner-name" v-model:value="form.owner_username" list="owner-options" placeholder="搜索并选择已启用的账号" autocomplete="off" required :maxlength="64" @focus="searchOwners" @input="searchOwners" /><datalist id="owner-options"><option v-for="owner in owners" :key="owner.id" :value="owner.username">{{ owner.display_name }}</option></datalist></div><Button html-type="submit" type="primary" :loading="busy" :disabled="busy">创建团队</Button></form><p v-if="ownerError" role="alert">{{ ownerError }}</p><p class="fp-muted">仅管理员可创建团队。请选择任意已启用用户（包括管理员）作为负责人；创建人不会自动加入，只有被指定为负责人时才会加入。候选最多显示 50 个，可输入账号缩小范围。</p></Card>
  <ListStatus :loading="loading" :error="error" :total="total" :page="page" :empty="items.length === 0" @retry="load" @page="page = $event; load()"><div class="fp-modules"><Card v-for="team in items" :key="team.id"><Tag>{{ team.can_manage_members ? '可管理成员' : '团队成员' }}</Tag><h3>{{ team.name }}</h3><div class="fp-actions"><RouterLink :to="`/teams/${team.id}`"><Button>查看成员</Button></RouterLink><Button v-if="capabilities.can_manage_teams" danger :disabled="busy" @click="target = team; confirmation = ''">删除团队</Button></div></Card></div></ListStatus>
  <Modal :open="!!target" title="删除团队" ok-text="确认删除团队" cancel-text="取消" :confirm-loading="busy" :ok-button-props="{ disabled: busy || confirmation !== target?.name, danger: true }" :cancel-button-props="{ disabled: busy }" :closable="!busy" :mask-closable="false" @cancel="target = null" @ok="remove"><p>团队及其空间将从业务列表移除，所有成员立即失去访问权，不能在界面恢复。历史审计和必要关联记录保留。</p><label for="delete-team-confirm">输入团队名称以确认：{{ target?.name }}</label><Input id="delete-team-confirm" v-model:value="confirmation" autocomplete="off" /></Modal>
</main></template>
