import test from 'node:test'
import assert from 'node:assert/strict'
import { codeGenerationValues, validateCodeGeneration } from '../src/core/codeGeneration.mjs'
import { warrantyGenerationPayload } from '../src/core/warranty.mjs'
import { productCardView } from '../src/core/productWarranty.mjs'

test('product-linked generation carries premium timing and warranty through the submitted payload', () => {
  const product = { id: 17, seat_type: 'premium', delivery_mode: 'invite', valid_hours_after_redeem: 12, first_redeem_days: 7, has_warranty: true, warranty_hours: 48, seat_allocation_mode: 'order', delivery_delay_minutes: 30 }
  const form = { redemption_policy: 'standard', product_id: product.id, ...codeGenerationValues(product) }
  validateCodeGeneration(form)
  const payload = warrantyGenerationPayload(form)
  assert.equal(payload.seat_type, 'premium'); assert.equal(payload.valid_hours_after_use, 12)
  assert.equal(payload.expires_days, 7); assert.equal(payload.warranty_hours, 48)
  assert.equal(payload.has_warranty, true); assert.equal(payload.validity_start_mode, 'generation')
  assert.equal(payload.timing_buffer_minutes, 30)
  // Switching products or returning to an independent card must not retain prior rules.
  const json = codeGenerationValues({ delivery_mode: 'json', seat_type: 'standard', valid_hours_after_redeem: 24, has_warranty: false })
  assert.equal(json.has_warranty, false); assert.equal(json.validity_start_mode, 'redeem'); assert.equal(json.timing_buffer_minutes, 0)
  const independent = codeGenerationValues(null)
  assert.equal(independent.delivery_mode, 'invite'); assert.equal(independent.seat_type, 'standard'); assert.equal(independent.valid_hours_after_use, 0)
})

test('generation rejects unsupported independent JSON and zero-duration creation timers', () => {
  assert.throws(() => validateCodeGeneration({ delivery_mode: 'json' }), /JSON 商品/)
  assert.throws(() => validateCodeGeneration({ validity_start_mode: 'generation', valid_hours_after_use: 0 }), /有效时长/)
  assert.doesNotThrow(() => validateCodeGeneration({ product_id: 2, delivery_mode: 'json', validity_start_mode: 'redeem' }))
})

test('ordinary order cards use actual usage and preserve conditional aftersales rather than inventing quotas', () => {
  const card = productCardView({ redemption_policy: 'standard', binding_summary: '2/1', redemption_summary: '首次已用 · 原邮箱售后', timer_label: '计时中' })
  assert.equal(card.bindings_label, '2/1'); assert.equal(card.quota_label, '首次已用 · 原邮箱售后'); assert.equal(card.timer_label, '计时中')
  assert.equal(productCardView({ delivery_mode: 'json', binding_summary: '不适用', redemption_summary: '可用 1 次' }).bindings_label, '不适用')
})
