import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'
import { commerceBreakdown, commercePeriodQuery, commerceRangeLabel } from '../src/core/agentCommerceDisplay.mjs'
import { money } from '../src/core/format.mjs'

function fixture() {
  const source = readFileSync(new URL('../src/views/AgentCommerce.vue', import.meta.url), 'utf8')
    .split('<script setup lang="ts">')[1].split('</script>')[0].replace(/^import .+$/gm, '')
  const pending = []
  const ui = runInNewContext(ts.transpile(source, { target: ts.ScriptTarget.ES2022 }) +
    '\n({loadAll,loadSales,changePeriod,period,customRange,stats,sales,salesPage,salesStatus,loading,salesLoading,error,appliedQuery})', {
    ref: value => ({ value }), computed: get => ({ get value() { return get() } }),
    useRouter: () => ({ push() {} }), onMounted() {}, onBeforeUnmount() {},
    request: (path, options) => new Promise((resolve, reject) => pending.push({ path, options, resolve, reject })),
    commerceBreakdown, commercePeriodQuery, commerceRangeLabel, money, AbortController, URLSearchParams,
  })
  return { ui, pending }
}
test('late period responses cannot replace a more recent selected range', async () => {
  const { ui, pending } = fixture()
  const first = ui.loadAll()
  ui.period.value = 'today'
  const second = ui.loadAll()
  assert.equal(pending[0].options.signal.aborted, true)
  pending[2].resolve({ sales_amount_minor: 200 })
  pending[3].resolve({ items: [{ order_id: 2 }], total: 1 })
  await second
  pending[0].resolve({ sales_amount_minor: 100 })
  pending[1].resolve({ items: [{ order_id: 1 }], total: 1 })
  await first
  assert.equal(ui.stats.value.sales_amount_minor, 200)
  assert.equal(ui.sales.value[0].order_id, 2)
  assert.equal(ui.loading.value, false)
})
test('late pagination cannot override a changed period and incomplete ranges clear old data', async () => {
  const { ui, pending } = fixture()
  const initial = ui.loadAll()
  pending[0].resolve({ sales_amount_minor: 100 })
  pending[1].resolve({ items: [{ order_id: 1 }], total: 30 })
  await initial
  const page = ui.loadSales(2)
  ui.period.value = 'custom'
  ui.customRange.value = null
  ui.changePeriod()
  assert.equal(pending[2].options.signal.aborted, true)
  pending[2].resolve({ items: [{ order_id: 99 }], total: 30 })
  await page
  assert.equal(ui.stats.value, null)
  assert.equal(ui.sales.value.length, 0)
  assert.equal(ui.appliedQuery.value, '')
})
test('load errors cannot present old sales as a successful zero result', async () => {
  const { ui, pending } = fixture()
  const loading = ui.loadAll()
  pending[0].reject(new Error('network unavailable'))
  pending[1].resolve({ items: [], total: 0 })
  await loading
  assert.equal(ui.error.value, 'network unavailable')
  assert.equal(ui.stats.value, null)
  assert.equal(ui.appliedQuery.value, '')
})
