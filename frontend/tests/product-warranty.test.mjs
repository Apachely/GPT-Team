import test from 'node:test'
import assert from 'node:assert/strict'
import { productWarrantyValues, productWarrantyPayload, productWarrantyRows, productWarrantySummary, productWarrantyFormSummary, productCardView, productFieldVisible } from '../src/core/productWarranty.mjs'

const product = { id: 13, name: 'Synthetic warranty product', status: 'disabled', standard_price: 3900, redemption_policy: 'multi_account', delivery_mode: 'invite', seat_allocation_mode: 'redeem',
  max_redemptions: 5, max_bindings: 1, warranty_start_mode: 'first_success', warranty_duration_hours: 72, activation_window_hours: 720 }

test('fixed expiry replaces duration controls and payload without changing limits', () => {
  const values = { ...productWarrantyValues(product), expiry_mode: 'fixed', fixed_expires_at: '2030-01-01T09:00:00',
    duration_value: 0, activation_window_value: 0, delivery_delay_minutes: 100 }
  const payload = productWarrantyPayload(values)
  assert.equal(payload.warranty_start_mode, 'fixed')
  assert.equal(payload.warranty_duration_hours, null)
  assert.equal(payload.activation_window_hours, null)
  assert.equal(payload.delivery_delay_minutes, 0)
  assert.equal(payload.max_redemptions, 5)
  assert.equal(payload.max_bindings, 1)
  for (const key of ['valid_hours_after_redeem', 'redeem_deadline_days', 'warranty_hours']) assert.equal(key in payload, false)
  const description = productWarrantySummary(payload, 2)
  assert.match(description, /2030.*09:00/)
  assert.doesNotMatch(description, /null 小时|— 小时/)
  assert.match(productWarrantyFormSummary(values, true), /已有卡密与历史订单保留原规则/)
  assert.throws(() => productWarrantyPayload({ ...values, fixed_expires_at: '' }))
})

test('fixed ordinary card displays deadline and switching back explicitly clears it', () => {
  const fixed = { redemption_policy: 'standard', expiry_mode: 'fixed', fixed_expires_at: '2030-01-01T01:00:00Z',
    has_warranty: true, valid_hours_after_redeem: 24, redeem_deadline_days: 30, warranty_hours: 72 }
  const loaded = productWarrantyValues(fixed)
  assert.equal(loaded.fixed_expires_at, '2030-01-01T09:00:00')
  const payload = productWarrantyPayload(loaded)
  assert.equal(payload.has_warranty, true)
  assert.equal(payload.valid_hours_after_redeem, undefined)
  assert.equal(productWarrantyPayload({ ...loaded, expiry_mode: 'duration' }).fixed_expires_at, null)
  const card = productCardView({ ...product, warranty_start_mode: 'fixed', warranty_duration_hours: null,
    fixed_expires_at: fixed.fixed_expires_at, warranty_deadline: fixed.fixed_expires_at, warranty_state: 'active',
    server_now: '2029-12-31T09:00:00+08:00', used_redemptions: 0, binding_count: 0 })
  assert.equal(card.timer_label, '统一到期')
  assert.equal(card.activation_label, '统一到期前兑换')
  assert.equal(productFieldVisible('expiry_mode', { product_type: 'manual' }), false)
})

test('manual product switch excludes Team controls and stale policy without losing a reversible Team draft', () => {
  const draft = { ...productWarrantyValues(product), product_type: 'team', seat_type: 'premium', sale_mode: 'reservation', fulfillment_mode: 'automatic', delivery_type: 'cdk', inventory_min: 3 }
  const before = structuredClone(draft)
  draft.product_type = 'manual'
  draft.manual_delivery_type = 'manual_file'
  for (const key of ['redemption_policy', 'delivery_mode', 'seat_type', 'duration_value', 'max_bindings', 'sale_mode', 'fulfillment_trigger', 'inventory_min']) assert.equal(productFieldVisible(key, draft), false)
  for (const key of ['name', 'standard_price_yuan', 'pickup_price_yuan', 'status', 'manual_delivery_type']) assert.equal(productFieldVisible(key, draft), true)
  const manual = productWarrantyPayload(draft)
  assert.equal(manual.delivery_type, 'manual_file')
  assert.equal(manual.fulfillment_mode, 'manual')
  assert.equal(manual.fulfillment_trigger, 'admin_release')
  assert.equal(manual.sale_mode, 'instant')
  assert.equal(manual.redemption_policy, 'standard')
  for (const key of ['delivery_mode', 'seat_type', 'seat_allocation_mode', 'max_redemptions', 'max_bindings', 'warranty_start_mode', 'inventory_min', 'manual_delivery_type']) assert.equal(manual[key], undefined)
  assert.deepEqual(productWarrantyRows(draft), [])
  assert.doesNotMatch(productWarrantyFormSummary(draft), /席位|邮箱邀请|成功兑换|质保/)
  assert.match(productWarrantyFormSummary(draft), /文件引用.*库存管理.*订单详情发货/)
  draft.product_type = 'team'
  assert.deepEqual(productWarrantyPayload(draft), productWarrantyPayload(before))
  assert.equal(productFieldVisible('manual_delivery_type', draft), false)
})

test('manual file edit preserves delivery content and rejects a Team CDK delivery enum', () => {
  const values = productWarrantyValues({ product_type: 'manual', delivery_type: 'manual_file', standard_price: 5500 })
  assert.equal(values.manual_delivery_type, 'manual_file')
  assert.equal(productWarrantyPayload(values).delivery_type, 'manual_file')
  assert.equal(productWarrantyPayload({ product_type: 'manual', manual_delivery_type: 'manual_text' }).delivery_type, 'manual_text')
  assert.throws(() => productWarrantyPayload({ product_type: 'manual', manual_delivery_type: 'cdk' }), /文本内容或文件引用/)
})

test('product edit round trips policy, price and disabled status without any absolute card deadline', () => {
  const values = productWarrantyValues(product)
  assert.equal(values.duration_value, 3); assert.equal(values.duration_unit, 'days')
  assert.equal(values.activation_window_value, 30); assert.equal(values.activation_window_unit, 'days')
  const result = productWarrantyPayload(values)
  for (const key of ['redemption_policy', 'max_redemptions', 'max_bindings', 'warranty_start_mode', 'warranty_duration_hours', 'activation_window_hours', 'status']) assert.equal(result[key], product[key])
  assert.equal(result.standard_price_yuan, 39)
  assert.equal(result.activation_deadline, undefined); assert.equal(result.duration_value, undefined)
  assert.match(productWarrantyFormSummary(values, true), /仅新卡生效.*历史卡密保留原规则/)
})

test('multi product preserves valid order allocation and excludes unrelated ordinary timing fields', () => {
  const result = productWarrantyPayload({ ...productWarrantyValues(product), delivery_mode: 'json', seat_allocation_mode: 'order', warranty_start_mode: 'creation', supply_mode: 'stock', has_warranty: true, warranty_hours: 9, valid_hours_after_redeem: 2, redeem_deadline_days: 1, delivery_delay_minutes: 0, inventory_min: 5 })
  assert.equal(result.delivery_mode, 'invite'); assert.equal(result.seat_allocation_mode, 'order'); assert.equal(result.supply_mode, 'instant'); assert.equal(result.delivery_delay_minutes, 0)
  for (const key of ['has_warranty', 'warranty_hours', 'valid_hours_after_redeem', 'redeem_deadline_days', 'inventory_min']) assert.equal(result[key], undefined)
  assert.match(productWarrantySummary(result), /下单即锁定具体席位资源/)
  for (const patch of [{warranty_start_mode:'first_success'}, {max_bindings:2}, {delivery_delay_minutes:1}]) assert.throws(() => productWarrantyPayload({ ...productWarrantyValues(product), seat_allocation_mode:'order', warranty_start_mode:'creation', ...patch }), /下单锁位质保卡/)
})

test('creation and unlimited product rules explicitly serialize null and do not reuse relative activation windows', () => {
  const result = productWarrantyPayload({ ...productWarrantyValues(product), warranty_start_mode: 'creation', redemption_limit_mode: 'unlimited', activation_window_value: undefined })
  assert.equal(result.activation_window_hours, null); assert.equal(result.max_redemptions, null)
  const summary = productWarrantySummary(result, 4)
  assert.match(summary, /采购 4 件，发放 4 张卡密/); assert.match(summary, /每卡不限次数/); assert.match(summary, /未兑换也计时/)
  assert.doesNotMatch(summary, /720 小时.*首次兑换/)
  assert.equal(productWarrantyValues({ ...product, max_redemptions: null }).redemption_limit_mode, 'unlimited')
})

test('product validation rejects missing or invalid duration, limits and relative activation window', () => {
  const valid = productWarrantyValues(product)
  for (const patch of [{duration_value: 0}, {duration_value: 4000}, {max_redemptions: 0}, {max_redemptions: 1.5}, {max_bindings: 0}, {max_bindings: 1001}, {activation_window_value: null}, {activation_window_value: 0}, {warranty_start_mode: 'redeem'}]) assert.throws(() => productWarrantyPayload({...valid, ...patch}))
})

test('ordinary product edits keep original warranty and allocation rules while dropping hidden multi fields', () => {
  const result = productWarrantyPayload({ redemption_policy: 'standard', delivery_mode: 'json', seat_allocation_mode: 'order', warranty_hours: 48, has_warranty: true, valid_hours_after_redeem: 72, ...Object.fromEntries(['max_redemptions','max_bindings','warranty_start_mode','warranty_duration_hours','activation_window_hours','duration_value','duration_unit'].map(key => [key, 2])) })
  assert.deepEqual(result, { redemption_policy: 'standard', delivery_mode: 'json', seat_allocation_mode: 'order', warranty_hours: 48, has_warranty: true, valid_hours_after_redeem: 72, fixed_expires_at: null })
  assert.deepEqual(productWarrantyRows(result), [])
})

test('purchase preview differentiates successful uses, simultaneous accounts and one card per unit', () => {
  const summary = productWarrantySummary(product, 2)
  for (const pattern of [/2 件，发放 2 张/, /最多 5 次/, /同时最多 1 个账号/, /72 小时/, /30 天/, /首次成功兑换起算/, /不延长到期时间/]) assert.match(summary, pattern)
})

test('order card rendering uses its own snapshot and handles inactive, quota-exhausted and destroyed cards', () => {
  const card = { ...product, code: 'TEST', warranty_state: 'inactive', used_redemptions: 0, reserved_redemptions: 0, binding_count: 0, activation_deadline: '2026-10-01T12:00:00+08:00', server_now: '2026-09-11T12:00:00+08:00' }
  const unused = productCardView(card)
  assert.match(unused.timer_label, /首次成功兑换后起算.*72 小时/); assert.match(unused.quota_label, /可用 5 次/); assert.match(unused.activation_label, /12:00.*北京时间/)
  const used = productCardView({ ...card, warranty: { ...card, max_redemptions: 2, used_redemptions: 2, binding_count: 1, warranty_state: 'active', warranty_deadline: '2026-09-12T12:00:00+08:00' } })
  assert.match(used.quota_label, /可用 0 次.*总上限 2 次/); assert.equal(used.bindings_label, '1 / 1 个账号')
  assert.equal(used.activation_label, '已完成首次兑换')
  assert.match(productCardView({ ...card, warranty_state: 'destroyed' }).quota_label, /额度已作废/)
  assert.equal(productCardView({ redemption_policy: 'standard', timer_label: '原有规则', release_at: '2026-09-20' }).timer_label, '原有规则')
})
