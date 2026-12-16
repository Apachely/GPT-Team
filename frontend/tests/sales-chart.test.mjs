import { test } from 'node:test'
import assert from 'node:assert/strict'
import { salesBarGeometry, salesChartScale, salesPreset } from '../src/core/salesChart.mjs'
import { money, stateLabel, stateTone } from '../src/core/format.mjs'

test('chart represents positive and negative money on opposite sides of zero', () => {
  const scale = salesChartScale([12500, -2500, 0])
  const positive = salesBarGeometry(12500, scale)
  const negative = salesBarGeometry(-2500, scale)
  assert.ok(scale.min <= -2500 && scale.max >= 12500)
  assert.equal(positive.top + positive.height, scale.zero)
  assert.equal(negative.top, scale.zero)
  assert.equal(negative.negative, true)
  assert.equal(salesBarGeometry(0, scale).height, 0)
  assert.equal(money(12500), '125.00 积分')
})

test('empty and zero-only periods have finite axes without inventing sales', () => {
  for (const values of [[], [0, 0], [undefined, NaN]]) {
    const scale = salesChartScale(values)
    assert.ok(scale.max > scale.min)
    assert.equal(scale.zero, 100)
    assert.ok(scale.ticks.every(tick => Number.isFinite(tick.position)))
    assert.equal(salesBarGeometry(0, scale).height, 0)
  }
})

test('negative-only periods start at zero and small values retain minor-unit precision', () => {
  const negativeScale = salesChartScale([-3600, -100])
  assert.equal(negativeScale.max, 0)
  assert.equal(negativeScale.zero, 0)
  assert.ok(salesBarGeometry(-3600, negativeScale).height > 0)
  const centScale = salesChartScale([1, -1])
  assert.ok(centScale.max >= 1 && centScale.min <= -1)
  assert.equal(money(centScale.ticks[0].value), '0.01 积分')
})

test('today and rolling periods use Beijing calendar dates even outside China', () => {
  assert.deepEqual(salesPreset(1, new Date('2026-09-13T16:01:00Z')), ['2026-09-14', '2026-09-14'])
  assert.deepEqual(salesPreset(7, new Date('2026-09-13T15:59:00Z')), ['2026-09-07', '2026-09-13'])
  assert.deepEqual(salesPreset(30, new Date('2026-03-01T16:01:00Z')), ['2026-02-01', '2026-03-02'])
})

test('order fulfillment states have Chinese labels and actionable tones', () => {
  for (const [state, label, tone] of [
    ['fulfilled', '已交付', 'success'], ['fulfilling', '处理中', 'warning'],
    ['manual_review', '待人工处理', 'warning'], ['cancelled', '已取消', 'info'],
  ]) {
    assert.equal(stateLabel(state), label)
    assert.equal(stateTone(state), tone)
  }
})
