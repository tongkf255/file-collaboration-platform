<script setup>
import { ref, computed, onMounted, onUnmounted } from 'vue';
import { Button, Input, Alert } from 'ant-design-vue';
import { session, login } from './auth';
const username = ref(''), password = ref(''), visible = ref(false), formError = ref(''), now = ref(Date.now());
const remaining = computed(() => Math.max(0, Math.ceil((session.retryUntil - now.value) / 1000)));
let timer;
onMounted(() => { timer = setInterval(() => now.value = Date.now(), 1000); });
onUnmounted(() => clearInterval(timer));
async function submit() {
  if (session.busy || remaining.value) return;
  formError.value = '';
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$/.test(username.value.trim())) { formError.value = '账号需为 3–64 位字母、数字、点、下划线或连字符。'; return; }
  if (!password.value) { formError.value = '请输入密码。'; return; }
  await login(username.value.trim(), password.value);
  password.value = ''; visible.value = false;
}
</script>
<template>
  <main class="fp-login">
    <span class="fp-eyebrow">FILE WORKSPACE</span>
    <h1>欢迎回来</h1><p class="fp-muted">登录你的账号，继续团队中的工作。</p>
    <Alert v-if="session.notice" :message="session.notice" type="success" show-icon class="fp-alert" />
    <form @submit.prevent="submit" :aria-busy="session.busy">
      <label for="username">账号</label>
      <Input id="username" v-model:value="username" size="large" autocomplete="username" placeholder="请输入账号" :maxlength="64" :disabled="session.busy" required />
      <label for="password">密码</label>
      <div class="fp-password"><Input id="password" v-model:value="password" :type="visible ? 'text' : 'password'" size="large" autocomplete="current-password" placeholder="请输入密码" :maxlength="128" :disabled="session.busy" required /><button type="button" @click="visible = !visible" :aria-label="visible ? '隐藏密码' : '显示密码'">{{ visible ? '隐藏' : '显示' }}</button></div>
      <div class="fp-feedback" aria-live="polite"><p v-if="formError || session.error" role="alert">{{ formError || session.error }}</p><small v-if="session.requestId">请求编号：{{ session.requestId }}</small></div>
      <Button type="primary" html-type="submit" size="large" block :loading="session.busy" :disabled="session.busy || remaining > 0">{{ session.busy ? '正在登录…' : remaining ? `${remaining} 秒后可重试` : '登录工作空间' }}</Button>
    </form>
    <p class="fp-help">还没有账号或忘记密码？请联系平台管理员。</p>
    <div class="fp-login-foot">公共设备使用后请退出登录。<br />文件协作与运维功能将逐步开放。</div>
  </main>
</template>
