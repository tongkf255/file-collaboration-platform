import { defineOverridesPreferences } from '@vben/preferences';
export const overridesPreferences = defineOverridesPreferences({
  app: { authPageLayout: 'panel-center', name: '文件协作平台', defaultHomePath: '/overview', defaultAvatar: '', enableCheckUpdates: false, enablePreferences: false, enableRefreshToken: false },
  logo: { enable: false, source: '' },
  copyright: { enable: false, icp: '', companyName: '文件协作平台', companySiteLink: '' },
  theme: { mode: 'light', colorPrimary: 'hsl(153 42% 32%)', semiDarkSidebar: false },
  tabbar: { enable: false, keepAlive: false, persist: false },
  transition: { enable: false, loading: false, progress: false },
  widget: { globalSearch: false, languageToggle: false, timezone: false, lockScreen: false, notification: false, refresh: false, fullscreen: false, themeToggle: true, logoutButtonPosition: 'none' },
  shortcutKeys: { enable: false },
  sidebar: { width: 224, draggable: false },
  breadcrumb: { showIcon: false },
});
