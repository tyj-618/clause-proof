import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const target = process.env.CP_TEST_PROXY === '1' ? 'http://127.0.0.1:8015' : 'http://127.0.0.1:8030'
export default defineConfig({
  plugins: [vue()],
  server: { host: '127.0.0.1', strictPort: true, proxy: { '/api': target, '/health': target } },
})
