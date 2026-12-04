import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    // 用代理而不是让浏览器直连 8000：这样 dev 和生产的请求路径一致
    // （都是 /v1/...），前端代码里不需要判断环境，也不会踩 CORS。
    // 后端仍配了 CORS，用于兼容「用别的前端连这台后端」的场景。
    proxy: {
      '/v1': { target: 'http://127.0.0.1:8000', changeOrigin: true },
      '/healthz': { target: 'http://127.0.0.1:8000', changeOrigin: true },
      '/readyz': { target: 'http://127.0.0.1:8000', changeOrigin: true },
    },
  },
})
