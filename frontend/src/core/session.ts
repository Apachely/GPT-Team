import { defineStore } from 'pinia'
import { ref } from 'vue'
import { request, type Row } from './api'
export const useSession = defineStore('session', () => {
  const principal = ref<Row | null>(null)
  const brand = ref<Row>({ site_name: '运营平台', site_logo: '/static/brand/black-cat-logo.png' })
  const ready = ref(false)
  async function load() {
    const result = await request('/console-api/session', { anonymous: true })
    principal.value = result.principal
    ready.value = true
  }
  async function loadBrand() {
    brand.value = await request('/console-api/login-config', { anonymous: true })
    document.title = brand.value.site_name || '运营平台'
  }
  function clear() { principal.value = null; ready.value = false }
  return { principal, brand, ready, load, loadBrand, clear }
})
