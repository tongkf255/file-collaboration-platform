import fs from 'node:fs';
import { defineConfig } from '@vben/vite-config';
const https = process.env.LOCAL_TLS_CERT && process.env.LOCAL_TLS_KEY ? { cert: fs.readFileSync(process.env.LOCAL_TLS_CERT), key: fs.readFileSync(process.env.LOCAL_TLS_KEY) } : undefined;
const proxy = process.env.API_PROXY_TARGET ? { '/api': { target: process.env.API_PROXY_TARGET, changeOrigin: false } } : undefined;
export default defineConfig(() => ({
  application: { nitroMock: false, pwa: false, injectAppLoading: false, extraAppConfig: false, archiver: false, devtools: false },
  vite: { server: { host: '127.0.0.1', port: 5173, strictPort: true, https, proxy }, preview: { host: '127.0.0.1', port: 4173, strictPort: true, https, proxy } },
}));
