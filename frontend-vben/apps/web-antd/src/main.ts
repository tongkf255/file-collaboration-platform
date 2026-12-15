import { initPreferences } from '@vben/preferences';
import { overridesPreferences } from './platform/preferences';
async function start() {
  await initPreferences({ namespace: 'file-platform-vben-v2', overrides: overridesPreferences });
  const { bootstrap } = await import('./platform/bootstrap');
  await bootstrap();
}
start();
