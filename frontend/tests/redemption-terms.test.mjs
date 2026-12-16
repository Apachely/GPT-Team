import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { verifyCardWithTerms } from '../../app/static/js/redemption-terms.mjs'

test('terms show first and only an explicit agreement submits card verification', async () => {
  const previous = { window: globalThis.window, document: globalThis.document, fetch: globalThis.fetch }
  const calls = []
  let currentCode = 'SYNTHETIC-CARD'
  let agree = false
  const terms = { version: 'redemption-terms-v4', confirmation_mode: 'button', notice: ['Synthetic terms'] }
  globalThis.document = { getElementById: () => ({ value: currentCode }) }
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options })
    return { ok: true, json: async () => terms }
  }
  globalThis.window = { customerConfirm: async (data, options) => {
    assert.equal(data, terms)
    assert.equal(options.onAcknowledged, undefined)
    return agree
  } }
  try {
    assert.equal(await verifyCardWithTerms(currentCode), null)
    assert.deepEqual(calls.map(call => call.url), ['/redeem/terms'])
    agree = true
    calls.length = 0
    await verifyCardWithTerms(currentCode, { turnstile_token: 'test-only' })
    assert.deepEqual(calls.map(call => call.url), ['/redeem/terms', '/redeem/verify'])
    assert.deepEqual(JSON.parse(calls[1].options.body), {
      code: currentCode, terms_version: terms.version, terms_accepted: true, turnstile_token: 'test-only',
    })
    calls.length = 0
    globalThis.window.customerConfirm = async () => { currentCode = 'DIFFERENT-CARD'; return true }
    assert.equal(await verifyCardWithTerms('SYNTHETIC-CARD'), null)
    assert.deepEqual(calls.map(call => call.url), ['/redeem/terms'])
  } finally {
    Object.assign(globalThis, previous)
  }
})

test('button agreement does not remove checkbox confirmation from other operations', () => {
  const source = readFileSync(new URL('../../app/static/js/customer-confirmation.js', import.meta.url), 'utf8')
  assert.ok(source.includes("const buttonOnly = data.confirmation_mode === 'button'"))
  assert.ok(source.includes('if (!buttonOnly) dialog.append(label)'))
  assert.ok(source.includes('confirm.disabled = !buttonOnly'))
  assert.ok(source.includes('acknowledgement.checked'))
  assert.ok(source.includes('finish(false)'))
  const template = readFileSync(new URL('../../app/templates/user/redeem.html', import.meta.url), 'utf8')
  assert.ok(template.includes('-redemption-terms-v4'))
})
