import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { listParameters } from '../src/core/listQuery.mjs'

test('member and distributor orders advertise card lookup on the shared resource', () => {
  const source = readFileSync(new URL('../src/core/agentResources.ts', import.meta.url), 'utf8')
  const orders = source.split('export const agentOrders: Resource = {')[1].split('export const agentFunds:')[0]
  assert.ok(orders.includes("searchPlaceholder: '订单号 / 卡密 / 商品 / 客户'"))
  assert.ok(orders.includes("url: '/agent/orders'"))
  assert.match(orders, /serverPaging: true/)
})

test('card query and order scope survive pagination and status filters', () => {
  const resource = { serverPaging: true, filters: [{ key: 'scope' }, { key: 'status' }] }
  const query = { q: 'CARD%_EXAMPLE', scope: 'customers', status: 'paid', page: 2 }
  const result = listParameters(resource, query, 20)
  assert.equal(result.q, query.q)
  assert.equal(result.scope, 'customers')
  assert.equal(result.status, 'paid')
  assert.equal(result.page, 2)
})
