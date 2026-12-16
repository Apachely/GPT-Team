import { onBeforeUnmount, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { Row } from './api'

export function useListing(fetcher: (query: Row, signal: AbortSignal) => Promise<Row>) {
  const route = useRoute()
  const router = useRouter()
  const data = ref<Row>({})
  const loading = ref(false)
  const error = ref('')
  let controller: AbortController | undefined
  let sequence = 0
  async function load(quiet = false) {
    controller?.abort()
    controller = new AbortController()
    const current = ++sequence
    if (!quiet) loading.value = true
    try {
      const result = await fetcher({ ...route.query }, controller.signal)
      if (current === sequence) { data.value = result; error.value = '' }
    } catch (e: any) { if (current === sequence && e.name !== 'AbortError') error.value = e.message }
    finally { if (current === sequence) loading.value = false }
  }
  function query(values: Row) {
    const next: Row = { ...route.query, ...values }
    Object.keys(next).forEach(key => { if (next[key] === '' || next[key] == null) delete next[key] })
    void router.replace({ query: next })
  }
  const refresh = () => { void load() }
  watch(() => route.query, refresh, { immediate: true })
  window.addEventListener('console:refresh', refresh)
  onBeforeUnmount(() => { sequence++; controller?.abort(); window.removeEventListener('console:refresh', refresh) })
  return { data, loading, error, load, query }
}
