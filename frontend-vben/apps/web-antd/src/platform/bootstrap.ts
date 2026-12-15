import { createApp } from 'vue';
import { createPinia } from 'pinia';
import { setupI18n } from '@vben/locales';
import { addIcon } from '@vben/icons';
import '@vben/styles';
import '@vben/styles/antd';
import './platform.css';
import App from './App.vue';
import { router } from './router';
export async function bootstrap() {
  // Package the two layout icons locally instead of requesting Iconify at runtime.
  addIcon('ep:fold', { width: 24, height: 24, body: '<path d="M3 5h18M3 19h18M3 9h8M3 15h8m9-7-4 4 4 4" fill="none" stroke="currentColor" stroke-width="1.5"/>' });
  addIcon('ep:expand', { width: 24, height: 24, body: '<path d="M3 5h18M3 19h18M3 9h8M3 15h8m5-7 4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.5"/>' });
  const app = createApp(App);
  // UI stores remain in memory. Session credentials stay in HttpOnly cookies.
  app.use(createPinia());
  await setupI18n(app, { defaultLocale: 'zh-CN', loadMessages: async () => ({}) });
  app.use(router);
  await router.isReady();
  app.mount('#app');
}
