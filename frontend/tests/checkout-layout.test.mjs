import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { rechargeQuote } from '../src/core/rechargeQuote.mjs'
import { purchaseReviewRows, requirePurchaseReview } from '../src/core/purchaseReview.mjs'

const source = path => readFileSync(new URL(`../src/${path}`, import.meta.url), 'utf8')
test('checkout calculates credits and yuan separately with the server fee rounding', () => {
  assert.deepEqual(rechargeQuote('500', 500, 100, 100000000), {
    amountMinor: 50000, feeMinor: 2500, paymentMinor: 52500,
    amount: '500.00', fee: '25.00', payment: '525.00', feePercent: '5.00',
  })
  assert.equal(rechargeQuote('1.01', 500, 100, 100000000).fee, '0.06')
  assert.equal(rechargeQuote('1.13', 10000, 100, 100000000).fee, '1.13')
  assert.equal(rechargeQuote('5.05', 0, 100, 100000000).payment, '5.05')
})
test('invalid checkout amounts and fee settings never become quotes', () => {
  for (const amount of ['', null, undefined, NaN, Infinity, '-1', '1e2', '10x', '1.001', 0, 0.99, 1000001]) {
    assert.equal(rechargeQuote(amount, 500, 100, 100000000), null, String(amount))
  }
  for (const fee of [NaN, Infinity, -1, 10001, 0.5]) assert.equal(rechargeQuote(100, fee, 100, 100000000), null)
})
test('purchase consent is explicit and never defaults to truthy strings', () => {
  for (const value of [false, undefined, null, 'true', 1]) assert.throws(() => requirePurchaseReview({ review_accepted: value }), /勾选/)
  assert.doesNotThrow(() => requirePurchaseReview({ review_accepted: true }))
})
test('purchase review uses full existing warranty and allocation rules', () => {
  const details = purchaseReviewRows({ name: '测试商品', redemption_policy: 'multi_account',
    warranty_start_mode: 'first_success', warranty_duration_hours: 168, activation_window_hours: 720,
    max_redemptions: 5, max_bindings: 1, seat_allocation_mode: 'redeem' })
  assert.ok(details.some(([label, text]) => label === '开始计时' && text.includes('首次成功兑换')))
  assert.ok(details.some(([label, text]) => label === '成功兑换' && text.includes('5 次')))
  assert.ok(details.some(([label, text]) => label === '席位分配' && text.includes('开卡不锁位')))
  assert.ok(details.some(([label, text]) => label === '换绑规则' && text.includes('不延长')))
})
test('confirmation freezes the visible checkout values and preserves retry idempotency', () => {
  const component = source('components/CardRedemption.vue')
  assert.match(component, /checkoutDraft.value = \{ \.\.\.quote.value, paymentType: onlinePaymentType.value \}/)
  assert.match(component, /amount_points: checkoutDraft.value.amount/)
  assert.match(component, /if \(activeOrder.value\) requestKeyFor = idempotencyForPayload\(\)/)
  assert.match(component, /request_key: requestKeyFor\(values\)/)
  assert.doesNotMatch(component, /balance\s*\+=|SYNTHETIC-|FEE_RATE|BALANCE_START/)
})
test('checkout and catalog keep ordinary forms and reduced-motion styles', () => {
  const checkout = source('components/CardRedemption.vue')
  assert.match(checkout, /class="recharge-workbench" @submit.prevent="startNewOnlineOrder"/)
  assert.match(checkout, /prefers-reduced-motion: reduce/)
  assert.match(source('components/ProductCatalog.vue'), /product-sheen/)
  assert.match(source('components/ProductCatalog.vue'), /!purchaseView\(row\).allowed/)
})
test('shared purchase dialog requires new consent on each product and guards submission', () => {
  const dialog = source('components/FormDialog.vue')
  assert.match(dialog, /reviewAccepted.value = false/)
  assert.match(dialog, /if \(props.spec.review && !reviewAccepted.value\)/)
  assert.match(dialog, /:disabled="!!spec\?\.review && !reviewAccepted"/)
  const commerce = source('core/commerceV3.ts')
  assert.ok(commerce.indexOf('requirePurchaseReview(values)') < commerce.indexOf("post('/agent/commerce/quotes'"))
})
test('shared layout keeps navigation and action controls while removing duplicate page titles', () => {
  const css = source('styles.css')
  assert.match(css, /breadcrumb is the visible page title/)
  assert.match(css, /page-header:not\(:has\(button, input, \.el-select, \.el-date-editor\)\)/)
  assert.match(css, /\.layout-header \.el-breadcrumb \{ display: flex; min-width: 0; \}/)
  assert.match(css, /\.table-querybar \{ display: flex; flex-wrap: wrap;/)
})
test('short operation results use a centered dialog with bounded content and retained exports', () => {
  const result = source('components/ResultDrawer.vue')
  assert.match(result, /<el-dialog[^>]+align-center/)
  assert.doesNotMatch(result, /el-drawer|:rows="22"/)
  assert.match(result, /minRows: 3, maxRows: 12/)
  assert.match(result, /@click="copy"/)
  assert.match(result, /@click="save"/)
  assert.match(result, /result\?\.created_cards\?\.length/)
})
test('compact product cards preserve empty grid slots instead of stretching a short catalog', () => {
  const catalog = source('components/ProductCatalog.vue')
  assert.match(catalog, /repeat\(auto-fill, minmax\(min\(100%, 250px\), 1fr\)\)/)
  assert.doesNotMatch(catalog, /min-height: 430px|font-size: 34px|class="purchase-note"/)
  assert.match(catalog, /class="product-spec-grid"/)
  assert.match(catalog, /!purchaseView\(row\).allowed/)
})
test('compact catalog moves complete product descriptions into the purchase review', () => {
  const description = '完整商品说明及交付限制，不在卡片内截断'
  const rows = purchaseReviewRows({ name: '人工交付', description, product_type: 'manual' })
  assert.deepEqual(rows.find(([label]) => label === '商品说明'), ['商品说明', description])
  assert.equal(purchaseReviewRows({ name: '无说明' }).some(([label]) => label === '商品说明'), false)
})
