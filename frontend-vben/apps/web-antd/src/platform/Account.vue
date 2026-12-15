<script setup>
import { Card, Button, Tag, Alert, Input } from 'ant-design-vue';
import { reactive, ref } from 'vue';
import { session, logout, changePassword } from './auth';
const passwords = reactive({ current: '', next: '', confirm: '' }), error = ref('');
async function submit() {
  error.value = '';
  if (passwords.next !== passwords.confirm) { error.value = '两次新密码不一致。'; return; }
  if (passwords.next === passwords.current) { error.value = '新密码不能与当前密码相同。'; return; }
  await changePassword(passwords.current, passwords.next);
  passwords.current = ''; passwords.next = ''; passwords.confirm = '';
}
</script>
<template>
  <main class="fp-page">
    <Alert v-if="session.error" :message="session.error" type="error" show-icon role="alert" class="fp-alert" />
    <div class="fp-title"><div><span class="fp-eyebrow">MY ACCOUNT</span><h1>我的账号</h1></div><Tag color="success">已登录</Tag></div>
    <Card title="账号信息"><dl class="fp-details"><div><dt>登录账号</dt><dd>{{ session.user?.username }}</dd></div><div><dt>显示名称</dt><dd>{{ session.user?.display_name }}</dd></div><div><dt>用户标识</dt><dd>{{ session.user?.id }}</dd></div><div><dt>登录方式</dt><dd>账号与密码</dd></div></dl></Card>
    <Card title="修改密码" class="fp-logout"><Alert v-if="session.user?.must_change_password" message="首次登录，请先修改临时密码。" type="warning" show-icon class="fp-alert" /><Alert v-if="error" :message="error" type="error" role="alert" class="fp-alert" /><form class="fp-form-grid" @submit.prevent="submit"><div><label for="current-password">当前密码</label><Input id="current-password" v-model:value="passwords.current" type="password" autocomplete="current-password" required :maxlength="128" /></div><div><label for="next-password">新密码</label><Input id="next-password" v-model:value="passwords.next" type="password" autocomplete="new-password" required :minlength="12" :maxlength="128" /></div><div><label for="confirm-password">确认新密码</label><Input id="confirm-password" v-model:value="passwords.confirm" type="password" autocomplete="new-password" required :minlength="12" :maxlength="128" /></div><Button html-type="submit" type="primary" :loading="session.busy" :disabled="session.busy">修改密码</Button></form><p class="fp-muted">密码为 12–128 位。修改成功后，所有设备需重新登录。</p></Card>
    <Card title="结束本次登录" class="fp-logout"><p class="fp-muted">退出后，需要重新输入账号和密码才能访问工作空间。</p><Button :disabled="session.busy" @click="logout">退出当前账号</Button></Card>
  </main>
</template>
