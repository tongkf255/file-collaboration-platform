<script setup>
import { Card, Button, Tag, Alert } from 'ant-design-vue';
import { onMounted } from 'vue';
import { useList } from './api';
import ListStatus from './ListStatus.vue';
import { InspectionPanel as Activity } from '@vben/icons';
import { session } from './auth';
const modules = [
  { title: '运维工作台', icon: Activity, text: '了解应用状态，跟踪运维任务与备份记录。' },
];
const { items, total, page, loading, error, load } = useList('/spaces');
onMounted(load);
</script>
<template>
  <main class="fp-page">
    <Alert v-if="session.error" :message="session.error" type="error" show-icon role="alert" class="fp-alert" />
    <div class="fp-title"><div><span class="fp-eyebrow">WORKSPACE</span><h1>工作空间</h1></div><Tag color="success">已登录</Tag></div>
    <Card class="fp-welcome" :bordered="false"><span class="fp-eyebrow">欢迎回来</span><h2>你好，{{ session.user?.display_name }}。</h2><p>从这里开始，连接你的团队与工作。</p><p class="fp-muted">个人空间归你所有，团队空间按当前成员权限开放。</p><RouterLink to="/teams"><Button type="primary">查看我的团队 →</Button></RouterLink></Card>
    <div class="fp-title"><h2 class="fp-section">我的空间</h2><Button :disabled="loading" @click="load">刷新空间</Button></div>
    <ListStatus :loading="loading" :error="error" :total="total" :page="page" :empty="items.length === 0" @retry="load" @page="page = $event; load()"><div class="fp-modules"><Card v-for="space in items" :key="space.id"><Tag>{{ space.kind === 'PERSONAL' ? '个人空间' : '团队空间' }}</Tag><h3>{{ space.name }}</h3><p class="fp-muted">上传与版本记录、按权限下载及图片处理</p><RouterLink :to="`/spaces/${space.id}`"><Button>查看空间</Button></RouterLink></Card></div></ListStatus>
    <Card class="fp-alert" :bordered="false"><h2 class="fp-section">文件与后台任务</h2><p>进入空间上传文件、查看历史版本，并按当前权限下载。图片任务可生成缩略图或压缩图片，处理进度和结果在空间内查看。</p><p class="fp-muted">团队文件删除后保留七天，可在回收站恢复；个人文件删除后不可恢复。当前网站通过本机私有入口访问。</p><RouterLink to="/deleted-files">查看回收站 →</RouterLink></Card>
    <h2 class="fp-section">你的账号</h2><Card><div class="fp-account-strip"><div><strong>{{ session.user?.display_name }}</strong><p class="fp-muted">@{{ session.user?.username }}</p></div><RouterLink to="/account">查看账号详情 →</RouterLink></div></Card>
    <div class="fp-title"><h2 class="fp-section">接下来的工作空间</h2><span class="fp-muted">功能建设中</span></div>
    <div class="fp-modules"><Card v-for="item in modules" :key="item.title"><div class="fp-card-top"><component :is="item.icon" :size="24" /><Tag>待开放</Tag></div><h3>{{ item.title }}</h3><p class="fp-muted">{{ item.text }}</p><Button disabled>{{ item.title }} · 待开放</Button></Card></div>
    <footer class="fp-footer">文件协作平台<span>当前开放：文件、版本、回收站、图片任务及账号团队管理</span></footer>
  </main>
</template>


<style scoped>
.fp-modules h3 { overflow-wrap: anywhere; }
</style>
