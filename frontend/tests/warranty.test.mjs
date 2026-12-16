import test from 'node:test'
import assert from 'node:assert/strict'
import { warrantyDate, warrantyTiming, warrantyView, warrantySelection, warrantyConfirmationRows, operationFinal, warrantyCanCancel } from '../../app/static/js/warranty-state.mjs'
import { warrantyGenerationPayload, warrantyGenerationSummary, warrantyEditPayload, warrantyReviewTargets } from '../src/core/warranty.mjs'

const now = Date.parse('2026-09-11T12:00:00+08:00')
const card = (changes = {}) => ({ redemption_policy: 'multi_account', warranty_state: 'active', warranty_start_mode: 'creation', warranty_duration_hours: 720,
  warranty_started_at: '2026-09-01T12:00:00+08:00', warranty_deadline: '2026-10-01T12:00:00+08:00',
  max_redemptions: 5, used_redemptions: 0, reserved_redemptions: 0, max_bindings: 2, bindings: [], ...changes })
const bindings = [{ id: 1, email: 'a@example.com', status: 'joined' }, { id: 2, email: 'b@example.com', status: 'invited' }]

test('creation timing keeps the original deadline even before the first redemption', () => {
  const result = warrantyTiming(card({ activation_deadline: '2020-01-01T00:00:00+08:00' }), now)
  assert.equal(result.waiting, false); assert.equal(result.disabled, false)
  assert.equal(result.title, '创建即计时')
  assert.ok(result.lines.some(line => line.includes('20 天')))
  assert.ok(result.lines.some(line => line.includes('尚未兑换也持续计时')))
  assert.ok(!result.lines.some(line => line.includes('首次兑换截止')))
})
test('first-success timing distinguishes activation cutoff from the eventual usage deadline', () => {
  const unused = card({ warranty_start_mode: 'first_success', warranty_state: 'inactive', warranty_started_at: null, warranty_deadline: null, activation_deadline: '2026-09-12T12:00:00+08:00' })
  const result = warrantyTiming(unused, now)
  assert.equal(result.waiting, true); assert.ok(result.lines[1].startsWith('首次兑换截止'))
  assert.equal(warrantyTiming(unused, now + 86400000).disabled, true)
  assert.equal(warrantyTiming(card({ warranty_start_mode: 'first_success', used_redemptions: 1 }), now).waiting, false)
})
test('deadline equality and closing stop use regardless of remaining count', () => {
  assert.equal(warrantyTiming(card(), Date.parse('2026-10-01T12:00:00+08:00')).disabled, true)
  assert.equal(warrantyTiming(card({ warranty_state: 'closing' }), now).disabled, true)
  assert.equal(warrantyTiming(card({ warranty_state: 'destroyed' }), now).title, '已销毁')
  assert.match(warrantyView(card({ warranty_state: 'destroyed' }), now).quotaText, /额度已作废/)
  assert.match(warrantyDate('2026-09-11T12:00:00'), /12:00.*北京时间/)
})
test('pending invitations occupy slots while removed history does not', () => {
  const view = warrantyView(card({ bindings: [...bindings, { id: 3, email: 'past@example.com', status: 'removed' }] }), now)
  assert.equal(view.bindingCount, 2); assert.equal(view.full, true)
  assert.equal(view.remaining, 5)
})
test('ordinary add does not require or submit an old account; full replacement requires the selected binding', () => {
  assert.deepEqual(warrantySelection(card({ bindings: [bindings[0]] }), ' New@Example.com ', 999, now), { email: 'new@example.com', old_binding_id: null })
  assert.match(warrantySelection(card({ bindings }), 'new@example.com', null, now).error, /明确选择/)
  assert.match(warrantySelection(card({ bindings }), 'new@example.com', 99, now).error, /明确选择/)
  assert.deepEqual(warrantySelection(card({ bindings }), 'new@example.com', 1, now), { email: 'new@example.com', old_binding_id: 1 })
  assert.match(warrantySelection(card({ bindings }), ' A@example.com ', 2, now).error, /无需重复兑换/)
})
test('successful quota, reserved quota and unlimited quota have distinct meanings', () => {
  const reserved = warrantyView(card({ used_redemptions: 2, reserved_redemptions: 1 }), now)
  assert.equal(reserved.remaining, 2); assert.match(reserved.quotaText, /另有 1 次处理中/); assert.equal(reserved.busy, true)
  const exhausted = warrantyView(card({ used_redemptions: 5, bindings }), now)
  assert.match(exhausted.disabledReason, /已有账号可使用至原到期/)
  const unlimited = warrantyView(card({ max_redemptions: null, used_redemptions: 100, bindings }), now)
  assert.equal(unlimited.remaining, null); assert.equal(unlimited.full, true); assert.equal(unlimited.disabledReason, '')
})
test('unknown operations remain locked; definite failure is final and permits the remaining slot', () => {
  assert.equal(operationFinal('review'), false)
  assert.equal(operationFinal('failed'), true)
  assert.equal(warrantyView(card({ active_operation: { status: 'review' } }), now).busy, true)
  assert.equal(warrantyView(card({ active_operation: { status: 'failed' }, bindings: [bindings[1]] }), now).busy, false)
})
test('one confirmation shows old/new and explains protected membership before submission', () => {
  const result = warrantyConfirmationRows({ subject: { action: 'replace', old_email: 'a@example.com', email: 'c@example.com', shared_old: true, remote_removal: false, remaining_after: null }, warranty: card() })
  assert.deepEqual(result[0], ['解除本卡绑定', 'a@example.com'])
  assert.deepEqual(result[1], ['加入账号', 'c@example.com'])
  assert.ok(result.some(row => String(row[1]).includes('其他有效授权保留')))
  assert.ok(result.some(row => row[0] === '成功后可用次数' && row[1] === '不限次数'))
})
test('generation normalizes explicit limits and strips first-use deadlines from creation mode', () => {
  const fields = { redemption_policy: 'multi_account', seat_type: 'premium', duration_value: 30, duration_unit: 'days', warranty_start_mode: 'creation', activation_deadline: '2026-12-01T12:00:00', max_bindings: 2, max_redemptions: 5, redemption_limit_mode: 'limited', count: 10, delivery_mode: 'json', product_id: 9, expires_days: 4 }
  const result = warrantyGenerationPayload(fields)
  assert.equal(result.warranty_duration_hours, 720); assert.equal(result.max_redemptions, 5); assert.equal(result.count, 10)
  assert.equal(result.delivery_mode, 'invite'); assert.equal(result.activation_deadline, undefined); assert.equal(result.product_id, undefined); assert.equal(result.expires_days, undefined)
  assert.equal(result.redemption_limit_mode, undefined)
  assert.equal(warrantyGenerationPayload({ ...fields, redemption_limit_mode: 'unlimited' }).max_redemptions, null)
  assert.throws(() => warrantyGenerationPayload({ ...fields, max_redemptions: 0 }), /次数/)
  assert.throws(() => warrantyGenerationPayload({ ...fields, warranty_start_mode: 'first_success', activation_deadline: null }), /首次兑换截止/)
  assert.match(warrantyGenerationSummary(fields), /尚未兑换也持续计时/)
})
test('ordinary generation stays ordinary; edit explicitly preserves unlimited instead of converting it to zero', () => {
  assert.deepEqual(warrantyGenerationPayload({ redemption_policy: 'standard', has_warranty: true, warranty_hours: 48 }), { redemption_policy: 'standard', has_warranty: true, warranty_hours: 48 })
  assert.deepEqual(warrantyEditPayload({ redemption_limit_mode: 'unlimited', max_bindings: 2, warranty_deadline: '2026-12-01T12:00:00' }), { max_redemptions: null, max_bindings: 2, warranty_deadline: '2026-12-01T12:00:00' })
})
test('manual review only targets uncertain requests belonging to their original operation', () => {
  const targets = warrantyReviewTargets({ operations: [
    { operation_id: 'invite-task', status: 'review', invite_phase: 'uncertain', email: 'new@example.com', team_id: 1 },
    { operation_id: 'close-task', status: 'review', invite_phase: 'none' },
    { operation_id: 'done-task', status: 'completed', invite_phase: 'uncertain' },
  ], cleanup_items: [
    { id: 2, operation_id: 'close-task', remove_phase: 'uncertain', email: 'old@example.com' },
    { id: 3, operation_id: 'another-task', remove_phase: 'uncertain', email: 'other@example.com' },
    { id: 4, operation_id: 'close-task', remove_phase: 'confirmed', email: 'done@example.com' },
  ] })
  assert.equal(targets.length, 2)
  assert.deepEqual(targets.map(item => [item.operation_id, item.target, item.binding_id]), [['invite-task', 'invite', undefined], ['close-task', 'remove', 2]])
})
test('queue cancellation requires explicit server permission and never applies to started or closing operations', () => {
  const queued = { status: 'queued', kind: 'replace', operation_token: 'scoped-token', can_cancel: true }
  assert.equal(warrantyCanCancel(queued), true)
  assert.equal(warrantyCanCancel({ ...queued, can_cancel: false }), false)
  assert.equal(warrantyCanCancel({ ...queued, can_cancel: 'true' }), false)
  assert.equal(warrantyCanCancel({ ...queued, operation_token: '' }), false)
  assert.equal(warrantyCanCancel({ ...queued, kind: 'close' }), false)
  for (const status of ['running', 'review', 'completed', 'cancelled', 'failed']) assert.equal(warrantyCanCancel({ ...queued, status }), false)
  assert.equal(warrantyCanCancel(undefined), false)
})
