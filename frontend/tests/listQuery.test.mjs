import test from 'node:test'
import assert from 'node:assert/strict'
import { listParameters, sortRows, bulkCodePayload } from '../src/core/listQuery.mjs'

test('order detail ID stays separate from database sort direction and all filters survive paging', () => {
  const resource = { serverPaging: true, searchKey: 'q', sorts: ['id'], filters: [{ key: 'status' }, { key: 'start_date' }, { key: 'team_id' }] }
  const query = { page: 2, q: '订单', status: 'paid', start_date: '2026-09-13', team_id: '30', sort: 'id', direction: 'asc', order: '355' }
  assert.deepEqual(listParameters(resource, query, 25), {
    page: 2, per_page: 25, q: '订单', status: 'paid', start_date: '2026-09-13', team_id: '30', sort: 'id', order: 'asc',
  })
})

test('whole client collection sorts before selecting a page, with stable IDs and nulls last', () => {
  const rows = Array.from({ length: 70 }, (_, i) => ({ id: i + 1, amount: i < 2 ? null : Math.floor(i / 2) }))
  const result = sortRows(rows, 'amount', 'desc').slice(0, 2)
  assert.deepEqual(result.map(r => r.id), [70, 69])
  assert.deepEqual(sortRows(rows, 'amount', 'asc').slice(-2).map(r => r.id), [1, 2])
  assert.equal(rows[0].id, 1)
})

test('bulk update preserves unselected per-card settings, including different warranty and timing rules', () => {
  const values = { has_warranty: false, valid_hours_after_use: 24, validity_start_mode: 'redeem', timing_buffer_minutes: 0, warranty_hours: 720,
    _apply_has_warranty: false, _apply_valid_hours_after_use: true, _apply_validity_start_mode: false }
  assert.deepEqual(bulkCodePayload(values), { valid_hours_after_use: 24 })
  assert.deepEqual(bulkCodePayload({ ...values, _apply_has_warranty: true }), { has_warranty: false, valid_hours_after_use: 24 })
  assert.deepEqual(bulkCodePayload({ has_warranty: false, valid_hours_after_use: 0 }), {})
})
