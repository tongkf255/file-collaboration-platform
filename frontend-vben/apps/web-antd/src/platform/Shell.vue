<script setup>
import { watch, watchEffect } from 'vue';
import { useRoute } from 'vue-router';
import { preferences, updatePreferences } from '@vben/preferences';
import { BasicLayout } from '@vben/layouts';
import { useAccessStore } from '@vben/stores';
import { LayoutGrid as LayoutDashboard, UserRoundPen as UserRound } from '@vben/icons';
import { Alert, Button } from 'ant-design-vue';
import { session, logout } from './auth';
import { capabilities, loadCapabilities } from './api';
const access = useAccessStore();
const route = useRoute();
watch(() => session.user, loadCapabilities, { immediate: true });
watch(() => [preferences.app.isMobile, route.path], () => {
  if (preferences.app.isMobile) updatePreferences({ sidebar: { collapsed: true } });
}, { immediate: true });
watchEffect(() => access.setAccessMenus(session.user ? [
  ...(!session.user.must_change_password ? [{ name: '工作空间', path: '/overview', icon: LayoutDashboard }, { name: '团队管理', path: '/teams', icon: LayoutDashboard }, { name: '团队回收站', path: '/deleted-files', icon: LayoutDashboard }] : []),
  ...(capabilities.can_manage_users ? [{ name: '用户管理', path: '/users', icon: UserRound }] : []),
  ...(capabilities.can_read_audit ? [{ name: '操作审计', path: '/audit', icon: LayoutDashboard }] : []),
  { name: '我的账号', path: '/account', icon: UserRound },
] : []));
</script>
<template>
  <BasicLayout v-if="session.phase === 'authenticated'" @logout="logout">
    <template #user-dropdown><div class="fp-user"><span>{{ session.user.display_name }}</span><Button size="small" :disabled="session.busy" @click="logout">退出登录</Button></div></template>
    <template #extra><Alert v-if="capabilities.error" :message="capabilities.error" type="warning" role="alert" class="fp-context-alert"><template #description><Button @click="loadCapabilities">重新加载权限</Button></template></Alert></template>
  </BasicLayout>
</template>

