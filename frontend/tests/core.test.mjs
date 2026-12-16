import { test } from 'node:test'
import assert from 'node:assert/strict'
import { codeEditValues, csrfCookie, errorText, growthValue, idempotencyForPayload, isSessionExpired, money, queryString, safeReturnPath } from '../src/core/format.mjs'
test('only an actual 401 expires the session', () => {
  assert.equal(isSessionExpired(401), true)
  for (const status of [0, 200, 400, 403, 404, 409, 422, 429, 500, 502, 503, 504]) assert.equal(isSessionExpired(status), false)
})
test('cookie parsing does not confuse session and csrf', () => {
  assert.equal(csrfCookie('session=private; csrf_token=abc%2B123; preference=light'), 'abc+123')
  assert.equal(csrfCookie('csrf_token_invalid=abc; session=secret'), '')
})
test('filters preserve zero and false while omitting empty values', () => {
  assert.equal(queryString({ page: 2, q: '', status: undefined, zero: 0, enabled: false }), 'page=2&zero=0&enabled=false')
  assert.equal(new URLSearchParams(queryString({ q: '邮箱+&x' })).get('q'), '邮箱+&x')
})
test('errors remain useful and never echo validation inputs', () => {
  assert.equal(errorText({ code: 'CONFLICT', message: '状态已变化' }), '状态已变化')
  assert.equal(errorText([{ loc: ['body','email'], msg: 'invalid', input: 'sensitive' }]), 'email: invalid')
  assert.equal(errorText({ error: 'failed' }), 'failed')
})
test('money uses minor point units', () => { assert.equal(money(1200), '12.00 积分'); assert.equal(money(-201), '-2.01 积分') })
test('growth values use a separate unit from wallet points', () => {
  assert.equal(growthValue(1200), '12.00 成长值')
  assert.equal(growthValue(-201), '-2.01 成长值')
  assert.equal(growthValue(100), '1.00 成长值')
  assert.equal(growthValue(0), '0.00 成长值')
  assert.equal(growthValue(101, false), '1.01')
  assert.equal(growthValue('invalid'), '-')
  assert.notEqual(growthValue(1200), money(1200))
})
test('return paths cannot escape the console', () => {
  assert.equal(safeReturnPath('/admin-v2/accounts?tab=jobs', '/admin-v2'), '/admin-v2/accounts?tab=jobs')
  for (const path of ['https://evil.example', '//evil.example', '/agent-v2/', '/admin-v2/\\evil', '/admin-v2/\n']) assert.equal(safeReturnPath(path, '/admin-v2'), '/admin-v2/')
})
test('editing legacy cards preserves precise duration and warranty fallback', () => {
  const old = codeEditValues({ valid_hours_after_redeem: 168, warranty_days: 2, warranty_hours: null })
  assert.equal(old.valid_hours_after_use, 168)
  assert.equal(old.warranty_hours, 48)
  assert.equal(codeEditValues({ warranty_days: 30, warranty_hours: 12 }).warranty_hours, 12)
  assert.equal(codeEditValues({ valid_hours_after_redeem: null }).valid_hours_after_use, 0)
})
test('financial retries reuse keys only for the identical payload', () => {
  const key = idempotencyForPayload()
  const initial = key({ product_id: 1, quantity: 2 })
  assert.equal(key({ quantity: 2, product_id: 1 }), initial)
  assert.notEqual(key({ quantity: 3, product_id: 1 }), initial)
  assert.equal(key({ product_id: 1, quantity: 2 }), initial)
  assert.notEqual(idempotencyForPayload()({ product_id: 1, quantity: 2 }), initial)
})
