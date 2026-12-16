import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import assert from 'node:assert/strict'

const source = readFileSync(new URL('../../app/static/js/agent.js', import.meta.url), 'utf8')
const runnable = source.replace('AgentUI.boot = boot;', 'AgentUI.boot = boot; AgentUI.testPurchase = handlePurchaseForm; AgentUI.testForm = handleForm; AgentUI.testOrderDestination = openPurchasedOrder;')

function setup(fetchResult, purchaseUI = true) {
  const destinations = [], requests = [], deliveries = []
  const error = { textContent: '' }, balance = { textContent: '' }
  const button = { dataset: {}, disabled: false, innerHTML: '采购', setAttribute() {}, removeAttribute() {}, replaceChildren() {}, classList: { add() {}, remove() {} } }
  const form = { dataset: {}, action: '/agent/orders', reportValidity: () => true,
    hasAttribute: name => name === 'data-json', getAttribute: name => ({ action: '/agent/orders', method: 'POST' })[name],
    querySelector: selector => selector === '.agent-form-error' ? error : selector === 'button[type="submit"]' ? button : null }
  const document = { readyState: 'loading', addEventListener() {}, getElementById: () => null,
    querySelector: selector => selector === '.agent-balance-link .agent-amount' ? balance : null,
    querySelectorAll: () => [], createElement: () => ({ setAttribute() {} }), createTextNode: text => ({ textContent: text }) }
  let uuid = 0
  const window = { location: { href: 'https://example.test/agent/products', assign: url => destinations.push(url) },
    setTimeout: () => 1, clearTimeout() {}, crypto: { randomUUID: () => `purchase-${++uuid}` } }
  if (purchaseUI) window.AgentPurchaseUI = { confirm: async () => true, cooldown() {},
    busy: (_, value) => { button.disabled = value }, deliver: order => { deliveries.push(order); return true } }
  class FormData extends Map { constructor() { super([['product_id', '3'], ['quantity', '1']]) } }
  const fetch = async (url, options) => { requests.push({ url, options }); return fetchResult(requests.length) }
  runInNewContext(runnable, { window, document, fetch, FormData, AbortController, URL, URLSearchParams })
  const submit = purchaseUI ? () => window.AgentUI.testPurchase(form) : () => window.AgentUI.testForm({ preventDefault() {}, currentTarget: form })
  return { submit, destinations, requests, deliveries, form, button, error, balance, navigate: window.AgentUI.testOrderDestination }
}

const response = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } })

for (const purchaseUI of [true, false]) {
  for (const fulfillment of ['fulfilled', 'queued']) test(`purchase goes to its own delivery page: ${fulfillment}, confirmation UI ${purchaseUI}`, async () => {
    const ui = setup(() => response({ success: true, order_id: 42, balance_minor: 8500,
      order: { id: 42, payment_status: 'paid', fulfillment_status: fulfillment, delivery_items: [{ code: 'PRIVATE-CDK' }] } }), purchaseUI)
    await ui.submit()
    await ui.submit()
    assert.deepEqual(ui.destinations, ['/agent/orders/42#order-delivery'])
    assert.equal(ui.requests.length, 1, 'the form stays locked while the new page loads')
    assert.equal(ui.deliveries.length, 0, 'the current order page decides which delivery content may be shown')
    assert.equal(ui.button.disabled, true)
    assert.equal(ui.requests[0].options.headers['Idempotency-Key'], 'purchase-1')
  })

  test(`failed purchase stays in place and retries with the same idempotency key, confirmation UI ${purchaseUI}`, async () => {
    const ui = setup(() => response({ detail: { message: '余额不足' } }, 409), purchaseUI)
    await ui.submit()
    await ui.submit()
    assert.equal(ui.destinations.length, 0)
    assert.equal(ui.requests.length, 2)
    assert.equal(ui.requests[0].options.headers['Idempotency-Key'], ui.requests[1].options.headers['Idempotency-Key'])
    assert.match(ui.error.textContent, /余额不足/)
    assert.equal(ui.button.disabled, false)
  })
}

test('concurrent confirmation clicks send a single purchase request', async () => {
  let finish
  const ui = setup(() => new Promise(resolve => { finish = resolve }))
  const first = ui.submit()
  await Promise.resolve()
  await ui.submit()
  assert.equal(ui.requests.length, 1)
  finish(response({ success: true, order_id: 8 }))
  await first
  assert.deepEqual(ui.destinations, ['/agent/orders/8#order-delivery'])
})

test('untrusted or missing order identifiers cannot create a redirect', () => {
  const ui = setup(() => response({}))
  for (const order_id of [null, 0, -1, 0.5, 'https://example.org', '../2', '2?code=PRIVATE-CDK', Number.MAX_SAFE_INTEGER + 1]) {
    assert.equal(ui.navigate({ success: true, order_id }), false)
  }
  assert.equal(ui.navigate({ success: false, order_id: 5 }), false)
  assert.equal(ui.destinations.length, 0)
})
