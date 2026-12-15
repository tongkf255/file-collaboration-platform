<script setup>
import { computed, onMounted, onUnmounted, watch } from 'vue';
import { ConfigProvider, Button, theme } from 'ant-design-vue';
import { useAntdDesignTokens } from '@vben/hooks';
import { usePreferences, updatePreferences } from '@vben/preferences';
import zhCN from 'ant-design-vue/es/locale/zh_CN';
import { useRoute, useRouter } from 'vue-router';
import { session, restoreSession } from './auth';
const route = useRoute(), router = useRouter();
const { tokens } = useAntdDesignTokens();
const { isDark } = usePreferences();
const tokenTheme = computed(() => ({ token: tokens, algorithm: isDark.value ? theme.darkAlgorithm : theme.defaultAlgorithm }));
function sync() {
  if (session.phase === 'anonymous' && route.path !== '/auth/login') router.replace('/auth/login');
  if (session.phase === 'authenticated') {
    if (session.user?.must_change_password && route.path !== '/account') router.replace('/account');
    else if (route.path.startsWith('/auth')) router.replace('/overview');
  }
  document.title = `${session.phase === 'authenticated' ? route.meta.title || '工作空间' : '登录'} · 文件协作平台`;
}
watch(() => [session.phase, session.user?.must_change_password, route.path], sync);
function focus() { if (document.visibilityState === 'visible') restoreSession({ background: true }); }
const mobileQuery = window.matchMedia('(max-width: 767px)');
function resize() {
  updatePreferences({ app: { isMobile: mobileQuery.matches }, sidebar: { collapsed: mobileQuery.matches } });
}
onMounted(() => { resize(); mobileQuery.addEventListener('change', resize); restoreSession(); document.addEventListener('visibilitychange', focus); });
onUnmounted(() => { mobileQuery.removeEventListener('change', resize); document.removeEventListener('visibilitychange', focus); });
</script>
<template>
  <ConfigProvider :locale="zhCN" :theme="tokenTheme">
    <div v-if="session.phase === 'loading' || session.phase === 'unavailable'" class="fp-wait">
      
      <h1>{{ session.phase === 'loading' ? '正在连接你的工作空间' : '暂时无法连接工作空间' }}</h1>
      <p role="status">{{ session.phase === 'loading' ? '正在确认登录状态，请稍候。' : session.error }}</p>
      <Button v-if="session.phase === 'unavailable'" type="primary" @click="restoreSession()">重新连接</Button>
    </div>
    <RouterView v-else :key="session.user?.id || 'anonymous'" />
  </ConfigProvider>
</template>
