import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { seatPriceDisplay, seatTypePriceDisplay, seatQuoteWarning, workspaceBillingTime } from '../src/core/teamPrice.mjs'
import { publicErrorText } from '../src/core/format.mjs'

test('seat quote handles unqueried and zero prices without inventing an exchange rate', () => {
  assert.equal(seatPriceDisplay(null).primary, '未查询')
  assert.equal(seatPriceDisplay(null).renewal, '待查询')
  assert.equal(seatPriceDisplay({ amount: '0.00', currency: 'CNY', cny_amount: '0.00' }).primary, '¥0.00')
  assert.equal(seatPriceDisplay({ amount: '12.34', currency: 'USD', cny_amount: null }).primary, 'USD 12.34')
  assert.equal(seatPriceDisplay({ amount: 'NaN', currency: 'USD' }).hasAmount, false)
})

test('bill date uses renewal_date in Beijing, never entitlement expiry', () => {
  const value = seatPriceDisplay({
    amount: '12.34', currency: 'USD', cny_amount: '87.61',
    renewal_at: '2026-10-28T01:30:00+00:00', queried_at: '2026-09-28T10:00:00',
    expires_at: '2099-01-01T00:00:00Z',
  })
  assert.equal(value.renewal, '2026-10-28 09:30:00')
  assert.equal(value.checked, '2026-09-28 10:00:00')
  assert.equal(value.primary, '¥87.61')
  assert.equal(value.original, 'USD 12.34')
})

test('failed refresh keeps previous quote visibly marked, fx-only failure keeps original', () => {
  const old = seatPriceDisplay({ amount: '12.34', currency: 'USD', cny_amount: '87.61', last_error: '查询失败' })
  assert.equal(old.primary, '¥87.61')
  assert.equal(old.warning, '查询失败')
  const fx = seatPriceDisplay({ amount: '12.34', currency: 'USD', fx_error: '汇率暂不可用' })
  assert.equal(fx.primary, 'USD 12.34')
  assert.equal(fx.warning, '汇率暂不可用')
})

test('standard and premium references use explicit upstream scope when available', () => {
  const quote = {
    amount: '12.34', currency: 'USD', cny_amount: '87.61',
    seat_prices: {
      standard: { amount: '12.34', currency: 'USD', cny_amount: '87.61', provider_seat_type_verified: true, provider_seat_type: 'default' },
      premium: { amount: '56.78', currency: 'USD', cny_amount: '403.14', provider_seat_type_verified: true, provider_seat_type: 'prolite' },
    },
  }
  assert.equal(seatTypePriceDisplay(quote, 'standard').primary, '¥87.61')
  assert.equal(seatTypePriceDisplay(quote, 'premium').primary, '¥403.14')
  assert.equal(seatTypePriceDisplay(null, 'standard').primary, '未查询')
})

test('workspace query is explicit, abortable and separate from automatic seat sync', () => {
  const source = readFileSync(new URL('../src/views/Teams.vue', import.meta.url), 'utf8')
  assert.ok(source.includes('@click="queryPrice(row)"'))
  assert.ok(source.includes('`/admin/teams/${id}/seat-price-query`'))
  assert.ok(source.includes('timeout: 110000'))
  assert.ok(source.includes('priceControllers.forEach(controller => controller.abort())'))
  const autoSync = source.slice(source.indexOf('async function autoSync()'), source.indexOf('const refreshVisible'))
  assert.ok(!autoSync.includes('queryPrice'))
  assert.ok(source.includes("label: '账单周期时间（北京）'"))
  assert.ok(source.includes("seatTypePriceDisplay(row.seat_price_quote, 'standard')"))
  assert.ok(source.includes("seatTypePriceDisplay(row.seat_price_quote, 'premium')"))
  assert.ok(source.includes('上游统一增席报价'))
  assert.ok(source.includes('查询于'))
  assert.ok(source.includes('row.seat_price_quote.seat_prices?.standard?.fx_rate'))
  assert.ok(source.includes('保留上次报价'))
})

test('unverified cached amounts cannot be displayed as typed quotes', () => {
  const quote = { seat_prices: { premium: { amount: '140.37', currency: 'THB', cny_amount: '28.17' } } }
  const result = seatTypePriceDisplay(quote, 'premium')
  assert.equal(result.hasAmount, false)
  assert.equal(result.primary, '未取得类型报价')
  quote.seat_prices.premium.provider_seat_type_verified = true
  quote.seat_prices.premium.provider_seat_type = 'default'
  assert.equal(seatTypePriceDisplay(quote, 'premium').hasAmount, false)
})

test('workspace billing column never uses entitlement grace period', () => {
  const row = { expires_at: '2026-10-04T03:14:38' }
  assert.equal(workspaceBillingTime(row), '未获取')
  row.seat_price_quote = { renewal_at: '2026-10-03T13:14:38Z', queried_at: '2026-09-28T20:00:00' }
  assert.equal(workspaceBillingTime(row), '2026-10-03 21:14:38')
  row.billing_period_ends_at = '2026-11-03T21:14:38'
  row.billing_checked_at = '2026-09-28T21:00:00'
  assert.equal(workspaceBillingTime(row), '2026-11-03 21:14:38')
  row.billing_period_ends_at = null
  assert.equal(workspaceBillingTime(row), '2026-10-03 21:14:38')
})

test('untyped previews preserve query and FX errors without claiming independent quotes', () => {
  const quote = { seat_price_mode: 'untyped', untyped_preview: {
    amount: '140.31', currency: 'THB', cny_amount: '28.16',
  }, seat_prices: { standard: { last_error: '类型未确认' } } }
  assert.equal(seatQuoteWarning(quote), '')
  quote.untyped_preview.fx_error = '人民币汇率暂不可用'
  assert.equal(seatQuoteWarning(quote), '人民币汇率暂不可用')
  quote.last_error = '查询失败'
  assert.equal(seatQuoteWarning(quote), '查询失败')
})

test('one failed type stays separate and cached quotes are explicitly marked', () => {
  const quote = { seat_price_mode: 'independent', seat_prices: {
    standard: { amount: '138.22', currency: 'THB', cny_amount: '27.74', provider_seat_type_verified: true, provider_seat_type: 'default' },
    premium: { quote_status: 'error', last_error: '上游查询失败' },
  } }
  assert.equal(seatTypePriceDisplay(quote, 'standard').primary, '¥27.74')
  assert.equal(seatTypePriceDisplay(quote, 'premium').primary, '查询失败')
  assert.equal(seatQuoteWarning(quote), '高级：上游查询失败')
  Object.assign(quote.seat_prices.premium, {
    amount: '691.11', currency: 'THB', cny_amount: '138.71',
    provider_seat_type_verified: true, provider_seat_type: 'prolite', quote_status: 'stale',
  })
  assert.equal(seatTypePriceDisplay(quote, 'premium').primary, '¥138.71')
  assert.match(seatQuoteWarning(quote), /高级.*保留上次报价/)
})

test('quote failures remain actionable without exposing provider internals', () => {
  const fallback = '服务暂时不可用，请稍后重试。'
  for (const message of ['报价查询失败，请稍后重试', '标准席位报价查询超时，请稍后重试',
    '标准席位报价查询失败：上游查询过于频繁，请稍后重试',
    '上游未确认报价所属席位类型，不能作为标准或高级席位价格']) {
    assert.equal(publicErrorText(message, fallback), message)
  }
  for (const message of ['报价查询失败 access_token=DO-NOT-LEAK',
    '报价查询失败 Traceback /app/app/services/team_seat_price.py line 310',
    '报价 <script>alert(1)</script>']) {
    assert.equal(publicErrorText(message, fallback), fallback)
  }
})
