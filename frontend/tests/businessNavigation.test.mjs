import test from 'node:test'
import assert from 'node:assert/strict'
import { businessDetail, detailQuery, withoutDetail, safeReturnTo } from '../src/core/businessNavigation.mjs'

test('all business detail URLs open the intended drawer', () => {
  for (const [url, type] of [['/admin/codes', 'code'], ['/admin/agents', 'agent'], ['/admin/card-products', 'product']]) {
    assert.deepEqual(businessDetail(url, { detail: '42' }), { type, id: 42 })
  }
  assert.deepEqual(businessDetail('/admin/codes', { order: '8' }), { type: 'order', id: 8 })
  assert.deepEqual(businessDetail('/agent/orders', { order: '8' }), { type: 'agent-order', id: 8 })
  assert.equal(businessDetail('/admin/codes', { detail: ['8','9'] }), null)
  assert.equal(businessDetail('/admin/codes', { detail: 'NaN' }), null)
})
test('opening and closing related details keeps source filters and pagination', () => {
  const source = { tab: 'orders', agent_id: '6', product_id: '2', page: '3', size: '50', q: 'ORD-8' }
  assert.deepEqual(withoutDetail(detailQuery(source, 'code', 42)), source)
  assert.deepEqual(businessDetail('/admin/agent-orders', detailQuery(source, 'code', 42)), { type: 'code', id: 42 })
})
test('return targets cannot navigate off-site or to authentication paths', () => {
  assert.equal(safeReturnTo('/agents?tab=agents&page=3&detail=6'), '/agents?tab=agents&page=3&detail=6')
  for (const value of ['//example.test', 'https://example.test', '/login', '/agents\\evil', ['/agents'], '/agents\n']) {
    assert.equal(safeReturnTo(value), null)
  }
})
