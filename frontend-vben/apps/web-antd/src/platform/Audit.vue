<script setup>
import { onMounted } from 'vue';
import { Button } from 'ant-design-vue';
import { useList } from './api';
import ListStatus from './ListStatus.vue';
const { items, total, page, loading, error, load } = useList('/audit-events');
const labels = { 'file.upload_create': '开始上传', 'file.version_publish': '发布文件版本', 'file.upload_conflict': '上传版本冲突', 'file.download': '下载文件', 'file.upload_cancel': '取消上传', 'file.upload_expire': '上传过期', 'file.object_cleanup': '清理未发布对象', 'user.delete': '删除用户', 'team.delete': '删除团队', 'user.create': '创建用户', 'user.status_change': '修改账号状态', 'team.create': '创建团队', 'team.member_add': '添加成员', 'team.member_role': '调整角色', 'team.member_remove': '移除成员', 'auth.password_change': '修改密码' };
function time(value) { return new Date(/[Z+]|\d-\d\d:\d\d$/.test(value) ? value : `${value}Z`).toLocaleString('zh-CN', { hour12: false }); }
onMounted(load);
</script>
<template><main class="fp-page"><div class="fp-title"><h1>操作审计</h1><Button :disabled="loading" @click="load">刷新记录</Button></div><p class="fp-muted">记录账号、团队、成员权限和文件的实际变更。直接显示操作者账号；需要定位具体请求时，可展开标识详情。</p><ListStatus :loading="loading" :error="error" :total="total" :page="page" :empty="items.length === 0" @retry="load" @page="page = $event; load()"><div class="fp-table-wrap"><table class="fp-table"><thead><tr><th>时间</th><th>操作</th><th>操作者账号</th><th>目标标识</th><th>结果</th><th>详情</th></tr></thead><tbody><tr v-for="item in items" :key="item.id"><td>{{ time(item.created_at) }}</td><td>{{ labels[item.action] || item.action }}</td><td>{{ item.actor_username }}</td><td class="fp-id">{{ item.target_id }}</td><td>{{ item.outcome === 'SUCCESS' ? '成功' : item.outcome }}</td><td><details><summary>查看标识</summary><dl><dt>操作者标识</dt><dd class="fp-id">{{ item.actor_id }}</dd><dt>请求标识</dt><dd class="fp-id">{{ item.request_id }}</dd></dl></details></td></tr></tbody></table></div></ListStatus></main></template>
