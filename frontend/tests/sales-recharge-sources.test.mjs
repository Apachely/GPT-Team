import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const source = readFileSync(new URL('../src/views/SalesStats.vue', import.meta.url), 'utf8')

test('online recharge has its own metric, summary, daily detail and table column', () => {
  assert.match(source, /\{ key: 'online_recharge_amount', label: '在线充值' \}/)
  assert.match(source, /money\(summary\.online_recharge_amount\)/)
  assert.match(source, /money\(selectedDay\.online_recharge_amount\)/)
  assert.match(source, /prop="online_recharge_amount" label="在线充值"/)
  assert.match(source, /money\(row\.online_recharge_amount\)/)
  assert.match(source, /summary\.online_recharge_count/)
  assert.match(source, /money\(summary\.cdk_recharge_amount\)/)
})

test('unknown historical sources are visible without pretending they are CDK', () => {
  assert.match(source, /v-if="summary\.other_recharge_count"/)
  assert.match(source, /money\(summary\.other_recharge_amount\)/)
  assert.match(source, /prop="other_recharge_amount" label="其他充值"/)
})
