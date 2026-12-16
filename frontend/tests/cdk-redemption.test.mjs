import assert from 'node:assert/strict'
import test from 'node:test'
import { cdkRedemptionView } from '../src/core/cdkRedemption.mjs'

test('queued and manual CDK orders remain pending and provide a retrieval path', () => {
  for (const fulfillment_status of ['queued', 'fulfilling', 'manual_review']) {
    const view = cdkRedemptionView({ purpose: 'product', order_id: 10, fulfillment_status, codes: ['premature'] })
    assert.equal(view.delivered, false)
    assert.equal(view.codes, undefined)
    assert.match(view.lines.join('\n'), /CDK 兑换记录/)
  }
})
test('delivered CDK products expose card and manual delivery payloads without HTML conversion', () => {
  const view = cdkRedemptionView({ purpose: 'product', order_id: 11, fulfillment_status: 'fulfilled', codes: [{code:'READY'}], manual_delivery_items: [{payload:'<script>literal text</script>'}] })
  assert.deepEqual(view.codes, ['READY'])
  assert.ok(view.lines.includes('<script>literal text</script>'))
  assert.equal(view.label, '已交付')
})
test('refunded delivery content is withheld and wallet values use minor units', () => {
  const refunded = cdkRedemptionView({ purpose: 'product', order_id: 12, fulfillment_status: 'fulfilled', order_status: 'refunded', codes: ['OLD'] })
  assert.equal(refunded.codes, undefined)
  assert.equal(refunded.label, '已结束')
  assert.match(cdkRedemptionView({ purpose: 'balance', amount_minor: 1250 }).lines[0], /12\.50/)
})
test('wallet redemption separates available balance from debt offsets, including zero credit', () => {
  const partial = cdkRedemptionView({ purpose: 'balance', amount_minor: 10000, credited_amount: 6500, debt_offset_amount: 3500 })
  assert.match(partial.lines[0], /可用余额入账.*65\.00 积分；抵扣欠款.*35\.00 积分/)
  const allDebt = cdkRedemptionView({ purpose: 'balance', amount_minor: 10000, credited_amount: 0, debt_offset_amount: 10000 })
  assert.match(allDebt.lines[0], /可用余额入账.*0\.00 积分；抵扣欠款.*100\.00 积分/)
})
test('replayed wallet receipt never reports a new credit', () => {
  for (const purpose of ['balance', undefined]) {
    const receipt = cdkRedemptionView({ purpose, redemption_kind: 'wallet', amount_minor: 10000,
      credited_amount: 6500, debt_offset_amount: 3500, idempotent: true,
      redeemed_at: '2026-09-19T12:00:00+08:00' })
    assert.equal(receipt.message, '已兑换，本次未新增余额')
    assert.equal(receipt.credited_this_request_minor, 0)
    assert.match(receipt.lines[0], /原兑换记录.*65\.00.*35\.00/)
    assert.ok(receipt.lines.includes('本次未新增余额。'))
    assert.ok(receipt.lines.some(line => line.includes('2026-09-19 12:00:00+08:00')))
    assert.equal(receipt.label, '已入账')
  }
})
test('first redemption remains distinct from a read-only history receipt', () => {
  const first = cdkRedemptionView({ purpose: 'balance', amount_minor: 500, idempotent: false })
  assert.equal(first.message, '兑换成功')
  assert.equal(first.credited_this_request_minor, 500)
  const history = cdkRedemptionView({ ...first, idempotent: true })
  assert.equal(history.credited_this_request_minor, 0)
  assert.notEqual(history.message, first.message)
})
