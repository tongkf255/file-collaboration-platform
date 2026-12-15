<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { session, login, logout, restoreSession } from './auth'
import Icon from './Icon.vue'

const username = ref(''), password = ref(''), visible = ref(false), mobileMenu = ref(false)
const page = ref(location.hash === '#account' ? 'account' : 'overview')
const now = ref(Date.now()), formError = ref(''), heading = ref(null)
const remaining = computed(() => Math.max(0, Math.ceil((session.retryUntil - now.value) / 1000)))
const initial = computed(() => session.user?.display_name?.trim()?.slice(0, 1) || '我')
const sectionTitle = computed(() => page.value === 'account' ? '我的账号' : '工作空间')
let clock
function navigate(next) { page.value = next; location.hash = next; mobileMenu.value = false }
function hashChanged() { page.value = location.hash === '#account' ? 'account' : 'overview' }
async function submit() {
  if (session.busy || remaining.value) return
  formError.value = ''
  if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$/.test(username.value.trim())) { formError.value = '账号需为 3–64 位字母、数字、点、下划线或连字符。'; return }
  if (!password.value) { formError.value = '请输入密码。'; return }
  const ok = await login(username.value.trim(), password.value)
  password.value = ''; visible.value = false
  if (ok) navigate('overview')
}
async function signOut() { if (await logout()) { password.value = ''; location.hash = 'login'; mobileMenu.value = false } }
function focusChanged() { if (document.visibilityState === 'visible') restoreSession({ background: true }) }
watch(() => session.phase, (phase) => { document.title = `${phase === 'authenticated' ? '工作空间' : '登录'} · 同帆`; formError.value = '' })
onMounted(() => { restoreSession(); clock = setInterval(() => now.value = Date.now(), 1000); addEventListener('hashchange', hashChanged); document.addEventListener('visibilitychange', focusChanged) })
onUnmounted(() => { clearInterval(clock); removeEventListener('hashchange', hashChanged); document.removeEventListener('visibilitychange', focusChanged) })
</script>

<template>
  <a class="skip" href="#main">跳到主要内容</a>
  <div v-if="session.phase === 'loading' || session.phase === 'unavailable'" class="waiting">
    <img src="/mark.svg" width="48" height="48" alt="" />
    <h1>{{ session.phase === 'loading' ? '正在连接你的工作空间' : '暂时无法连接工作空间' }}</h1>
    <p role="status">{{ session.phase === 'loading' ? '正在确认登录状态，请稍候。' : session.error }}</p>
    <button v-if="session.phase === 'unavailable'" class="primary" @click="restoreSession()">重新连接 <Icon name="arrow" /></button>
    <span v-else class="spinner" aria-label="加载中"></span>
  </div>

  <div v-else-if="session.phase === 'anonymous'" class="login-layout">
    <section class="story" aria-label="同帆文件协作平台">
      <a class="brand light" href="#login"><img src="/mark.svg" alt="" /><span>同帆<span class="brand-en">TONGFAN WORKSPACE</span></span></a>
      <div class="story-copy"><span class="eyebrow">一个团队，一处空间</span><h1>让协作有序，<br />让每一份文件<br /><span>各有所属。</span></h1><p>从一个共同的工作空间开始。<br />连接团队、文件与日常工作。</p></div>
      <div class="sail-art" aria-hidden="true"><div class="orbit o1"></div><div class="orbit o2"></div><div class="sail s1"></div><div class="sail s2"></div><div class="water w1"></div><div class="water w2"></div></div>
      <div class="story-foot"><span>FILE COLLABORATION</span><span>同行 · 同享 · 同帆</span></div>
    </section>
    <main id="main" class="login-main">
      <div class="login-top"><span>同帆工作空间</span><span class="pill">首期 · 账号登录</span></div>
      <div class="login-card">
        <span class="eyebrow muted">WELCOME BACK</span><h2>欢迎回来</h2><p class="subtitle">登录你的账号，继续团队中的工作。</p>
        <div v-if="session.notice" class="notice" role="status"><Icon name="check" :size="17" />{{ session.notice }}</div>
        <form @submit.prevent="submit" :aria-busy="session.busy">
          <label for="username">账号</label><div class="input-wrap"><Icon name="user" /><input id="username" v-model="username" name="username" autocomplete="username" placeholder="请输入账号" maxlength="64" required :disabled="session.busy" :aria-invalid="!!(formError || session.error)" aria-describedby="login-error" /></div>
          <label for="password">密码</label><div class="input-wrap"><Icon name="lock" /><input id="password" v-model="password" name="password" :type="visible ? 'text' : 'password'" autocomplete="current-password" placeholder="请输入密码" maxlength="128" required :disabled="session.busy" aria-describedby="login-error" /><button type="button" class="icon-button" :aria-label="visible ? '隐藏密码' : '显示密码'" :aria-pressed="visible" @click="visible = !visible"><Icon name="eye" :size="18" /></button></div>
          <div id="login-error" class="form-feedback" aria-live="polite"><p v-if="formError || session.error" role="alert">{{ formError || session.error }}</p><small v-if="session.requestId">请求编号：{{ session.requestId }}</small></div>
          <button class="primary login-submit" type="submit" :disabled="session.busy || remaining > 0"><span class="spinner small" v-if="session.busy"></span>{{ session.busy ? '正在登录…' : remaining ? `${remaining} 秒后可重试` : '登录工作空间' }}<Icon v-if="!session.busy && !remaining" name="arrow" /></button>
        </form>
        <p class="account-help">还没有账号或忘记密码？请联系平台管理员。</p>
        <div class="login-safety"><Icon name="shield" :size="19" /><span>请使用分配给你的账号。公共设备使用后请退出登录。</span></div>
      </div>
      <footer class="login-foot"><span>同帆 · 企业文件协作平台</span><span>文件协作与运维功能将逐步开放</span></footer>
    </main>
  </div>

  <div v-else class="workspace">
    <aside class="sidebar" :class="{ expanded: mobileMenu }">
      <a href="#overview" class="brand" @click="navigate('overview')"><img src="/mark.svg" alt="" /><span>同帆<span class="brand-en">TEAM WORKSPACE</span></span></a>
      <span class="nav-label">工作空间</span>
      <nav aria-label="主导航">
        <a href="#overview" :class="{ active: page === 'overview' }" :aria-current="page === 'overview' ? 'page' : undefined" @click="navigate('overview')"><Icon name="grid" />空间概览</a>
        <button disabled><Icon name="folder" />文件空间<span>待开放</span></button>
        <button disabled><Icon name="users" />团队协作<span>待开放</span></button>
        <button disabled><Icon name="activity" />运维工作台<span>待开放</span></button>
        <span class="nav-label personal-label">个人</span>
        <a href="#account" :class="{ active: page === 'account' }" :aria-current="page === 'account' ? 'page' : undefined" @click="navigate('account')"><Icon name="user" />我的账号</a>
      </nav>
      <div class="sidebar-bottom"><div class="mini-mark"><Icon name="shield" /></div><p>你的工作，有序展开。</p><small>同帆工作空间 · 首期</small></div>
    </aside>
    <div class="workspace-body">
      <header class="topbar"><div><button class="icon-button mobile-toggle" aria-label="切换导航" :aria-expanded="mobileMenu" @click="mobileMenu = !mobileMenu"><Icon name="menu" /></button><span class="breadcrumb">工作空间 <span>/</span> {{ page === 'account' ? '我的账号' : '空间概览' }}</span></div><div class="top-account"><span class="avatar small-avatar">{{ initial }}</span><span class="top-name">{{ session.user.display_name }}</span><button class="quiet" @click="signOut" :disabled="session.busy"><Icon name="exit" :size="17" />{{ session.busy ? '正在退出…' : '退出登录' }}</button></div></header>
      <main id="main" class="content">
        <div v-if="session.error" class="error-banner" role="alert">{{ session.error }}<small v-if="session.requestId">请求编号：{{ session.requestId }}</small></div>
        <div class="page-title"><div><span class="eyebrow muted">{{ page === 'account' ? 'MY ACCOUNT' : 'WORKSPACE OVERVIEW' }}</span><h1 ref="heading">{{ sectionTitle }}</h1></div><span class="pill status"><span></span>已登录</span></div>
        <template v-if="page === 'overview'">
          <section class="welcome-panel"><div class="welcome-copy"><span class="eyebrow">欢迎加入同帆</span><h2>你好，{{ session.user.display_name }}。</h2><p>从这里开始，连接你的团队与工作。<br />你可以先查看账号信息，更多协作功能正在准备中。</p><button class="dark-button" @click="navigate('account')">查看我的账号<Icon name="arrow" :size="18" /></button></div><div class="welcome-art" aria-hidden="true"><div class="arch"></div><div class="paper back"></div><div class="paper front"><i></i><i></i><i></i><span><Icon name="check" :size="24" /></span></div><div class="art-dot"></div></div></section>
          <div class="section-heading"><h2>你的账号</h2><a href="#account" @click="navigate('account')">查看详情 <Icon name="arrow" :size="16" /></a></div>
          <section class="identity-card"><span class="avatar">{{ initial }}</span><div class="identity-name"><h3>{{ session.user.display_name }}</h3><p>@{{ session.user.username }}</p></div><div class="identity-fact"><span>登录方式</span><strong>账号与密码</strong></div><div class="identity-fact"><span>当前会话</span><strong class="valid"><Icon name="check" :size="16" />已验证</strong></div></section>
          <div class="section-heading"><h2>接下来的工作空间</h2><span>功能建设中</span></div>
          <div class="feature-grid"><article v-for="feature in [{ icon: 'folder', title: '文件空间', text: '集中整理工作文件，让上传、查找与分享更加有序。' }, { icon: 'users', title: '团队协作', text: '组织团队成员，明确协作范围与文件访问权限。' }, { icon: 'activity', title: '运维工作台', text: '了解应用运行状态，跟踪运维任务与备份记录。' }]" :key="feature.title" class="feature-card"><div class="feature-top"><span class="feature-icon"><Icon :name="feature.icon" :size="23" /></span><span class="soon">待开放</span></div><h3>{{ feature.title }}</h3><p>{{ feature.text }}</p></article></div>
        </template>
        <template v-else>
          <section class="account-panel"><div class="account-heading"><span class="avatar">{{ initial }}</span><div><h2>{{ session.user.display_name }}</h2><p>当前登录账号</p></div></div><dl><div><dt>登录账号</dt><dd>{{ session.user.username }}</dd></div><div><dt>显示名称</dt><dd>{{ session.user.display_name }}</dd></div><div><dt>用户标识</dt><dd class="identifier">{{ session.user.id }}</dd></div><div><dt>登录方式</dt><dd>账号与密码</dd></div></dl><p class="account-note"><Icon name="shield" :size="18" />需要修改账号信息或密码时，请联系平台管理员。</p></section>
          <section class="signout-panel"><div><h2>结束本次登录</h2><p>退出后，需要重新输入账号和密码才能访问工作空间。</p></div><button class="outline" @click="signOut" :disabled="session.busy"><Icon name="exit" :size="18" />{{ session.busy ? '正在退出…' : '退出当前账号' }}</button></section>
        </template>
        <footer class="workspace-footer"><span>同帆 · 让协作有序</span><span>当前开放：账号登录与身份信息</span></footer>
      </main>
    </div>
  </div>
</template>
