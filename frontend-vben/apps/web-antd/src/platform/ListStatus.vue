<script setup>
import { Alert, Button, Empty, Pagination, Spin } from 'ant-design-vue';
defineProps({ loading: Boolean, error: String, total: Number, page: Number, empty: Boolean });
defineEmits(['retry', 'page']);
</script>
<template>
  <div v-if="loading" class="fp-list-state" role="status"><Spin /><span>正在加载…</span></div>
  <Alert v-else-if="error" :message="error" type="error" show-icon role="alert" class="fp-alert"><template #description><Button size="small" @click="$emit('retry')">重试</Button></template></Alert>
  <template v-else><Empty v-if="empty" description="暂无记录" /><slot v-else /><Pagination v-if="total > 20" class="fp-pagination" :current="page" :total="total" :page-size="20" :show-size-changer="false" @change="$emit('page', $event)" /></template>
</template>
