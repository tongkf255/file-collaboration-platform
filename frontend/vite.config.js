import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import fs from 'node:fs'

// Loopback-only development. Do not rewrite Origin or weaken the backend's cookie policy.
const tls = process.env.LOCAL_TLS_CERT && process.env.LOCAL_TLS_KEY
  ? { cert: fs.readFileSync(process.env.LOCAL_TLS_CERT), key: fs.readFileSync(process.env.LOCAL_TLS_KEY) } : undefined
const proxy = process.env.API_PROXY_TARGET ? { '/api': { target: process.env.API_PROXY_TARGET, changeOrigin: false } } : undefined
export default defineConfig({
  plugins: [vue()],
  server: { host: '127.0.0.1', port: 5173, strictPort: true, https: tls, proxy },
  preview: { host: '127.0.0.1', port: 4173, strictPort: true, https: tls, proxy },
})
