import { defineConfig } from '@playwright/test'
if (process.env.CP_R05_E2E !== '1')
  throw Error('请先在测试库启动隔离服务，见 docs/cp-r05-review-workbench.md')
export default defineConfig({
  testDir: 'e2e',
  workers: 1,
  timeout: 30000,
  reporter: 'list',
  use: {
    baseURL: 'http://127.0.0.1:5175',
    viewport: { width: 1440, height: 900 },
    locale: 'zh-CN',
    reducedMotion: 'reduce',
  },
  webServer: {
    command: 'npm run dev -- --port 5175',
    env: { CP_TEST_PROXY: '1' },
    url: 'http://127.0.0.1:5175',
    reuseExistingServer: false,
  },
})
