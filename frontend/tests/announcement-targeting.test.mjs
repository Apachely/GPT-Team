import test from 'node:test'
import assert from 'node:assert/strict'
import { announcementTargeting, announcementTargetSummary } from '../src/core/announcementTargeting.mjs'

test('selected empty audience cannot be published and remains empty in drafts', () => {
  assert.throws(() => announcementTargeting({ target_scope: 'selected', enabled: true }), /请选择/)
  assert.deepEqual(announcementTargeting({ target_scope: 'selected', enabled: false }), { target_scope: 'selected', target_level_ranks: [], target_account_ids: [], target_customer_types: [] })
  assert.match(announcementTargetSummary({ target_scope: 'selected' }), /无人可见/)
})
test('level zero and selected accounts remain independent OR targets', () => {
  assert.deepEqual(announcementTargeting({ target_scope: 'selected', enabled: true, target_level_ranks: [0, 1, 1], target_account_ids: [5, 5, 9] }), { target_scope: 'selected', target_level_ranks: [0, 1], target_account_ids: [5, 9], target_customer_types: [] })
  assert.match(announcementTargetSummary({ target_scope: 'selected', target_level_ranks: [0], target_account_ids: [5] }), /满足任一项/)
})
test('all audience clears stale targeting arrays', () => {
  assert.deepEqual(announcementTargeting({ target_scope: 'all', enabled: true, target_account_ids: [4], target_customer_types: ['distributor'] }), { target_scope: 'all', target_level_ranks: [], target_account_ids: [], target_customer_types: [] })
})
test('distributor type is an explicit recipient cohort and may be combined with user targets', () => {
  const values = { target_scope: 'selected', enabled: true, target_customer_types: ['distributor', 'distributor'], target_account_ids: [5] }
  assert.deepEqual(announcementTargeting(values), { target_scope: 'selected', target_customer_types: ['distributor'], target_level_ranks: [], target_account_ids: [5] })
  assert.match(announcementTargetSummary(values), /已授权分销.*1 位指定用户.*满足任一项/)
  assert.throws(() => announcementTargeting({ target_scope: 'selected', enabled: true, target_customer_types: ['invalid'] }), /请选择/)
})
