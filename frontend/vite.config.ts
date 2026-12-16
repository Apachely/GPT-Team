import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  base: '/static/console/',
  build: {
    outDir: '../app/static/console',
    emptyOutDir: true,
    sourcemap: false,
    rolldownOptions: { output: { manualChunks(id) {
      if (id.includes('node_modules') && (id.includes('element-plus') || id.includes('@element-plus'))) return 'element-plus'
      if (id.includes('node_modules') && /[\\/](?:@vue|vue|vue-router|pinia)[\\/]/.test(id)) return 'vue-core'
    } } },
  },
  server: { proxy: Object.fromEntries(['/admin', '/agent', '/auth', '/console-api', '/static/brand'].map(path => [path, 'http://127.0.0.1:8015'])) },
})
