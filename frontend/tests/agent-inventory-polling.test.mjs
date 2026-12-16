import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import assert from 'node:assert/strict'

const source = readFileSync(new URL('../../app/static/js/agent.js', import.meta.url), 'utf8')
const runnable = source.replace('AgentUI.boot = boot;', 'AgentUI.boot = boot; AgentUI.testInventory = startSeatInventoryUpdates;')
const flush = () => new Promise(setImmediate)

function setup(fetch, products = [], purchaseUI = false) {
  let next = 0
  const intervals = new Map(), timeouts = new Map(), notices = []
  const label = { textContent: '实时可售' }
  const root = { prepend: node => notices.push(node) }
  const document = {
    readyState: 'loading', hidden: false, addEventListener() {},
    getElementById: id => notices.find(node => node.id === id) || null,
    querySelector: selector => selector === '[data-fast-nav-root]' ? root : selector.includes('[data-seat-pool]') ? {} : null,
    querySelectorAll: selector => selector === '[data-product-seat-label]' ? [label] : selector === '[data-product-seat-type]' ? products.map(p => p.stock) : [],
    createElement: () => ({ setAttribute() {}, append() {} }),
  }
  const window = { location: { href: 'https://example.test/agent/products' },
    setInterval: callback => { intervals.set(++next, callback); return next }, clearInterval: id => intervals.delete(id),
    setTimeout: callback => { timeouts.set(++next, callback); return next }, clearTimeout: id => timeouts.delete(id) }
  if (purchaseUI) window.AgentPurchaseUI = { cooldown() {}, refresh() {} }
  runInNewContext(runnable, { window, document, fetch, AbortController, URL })
  return { start: window.AgentUI.testInventory, intervals, document, notices, label }
}

for (const status of [401, 403]) test(`inventory ${status} stops polling and explains how to recover`, async () => {
  let calls = 0
  const ui = setup(async () => { calls++; return new Response('{"detail":"denied"}', { status, headers: { 'Content-Type': 'application/json' } }) })
  ui.start()
  const callback = [...ui.intervals.values()][0]
  await flush()
  await callback()
  assert.equal(calls, 1)
  assert.equal(ui.intervals.size, 0)
  assert.equal(ui.notices.length, 1)
  assert.match(ui.notices[0].textContent, /暂停/)
  assert.equal(ui.label.textContent, '库存更新已暂停')
})

for (const purchaseUI of [false, true]) test(`zero-stock polling preserves redemption card issuance with purchase UI ${purchaseUI}`, async () => {
  function product(mode, delivery = 'invite') {
    const label = {}, quantity = { value: '9' }, submit = { dataset: {} }
    const card = { dataset: { allocationMode: mode, deliveryMode: delivery, inventoryGatesPurchase: mode === 'order' || delivery === 'json' ? 'true' : 'false', purchaseSupported: 'true' },
      querySelector: selector => ({'[data-product-seat-label]':label,'[data-product-stock-value]':stock,'[data-product-quantity]':quantity,'button[type="submit"]':submit})[selector] }
    const stock = { dataset: { productSeatType: 'normal' }, closest: () => card }
    return { stock, quantity, submit, label }
  }
  const redeem = product('redeem'), order = product('order'), json = product('redeem','json')
  const ui = setup(async () => new Response('{"summary":{"normal":{"sellable":0}}}'), [redeem, order, json], purchaseUI)
  ui.start(); await flush(); await [...ui.intervals.values()][0]()
  assert.equal(redeem.quantity.max, '1000'); assert.equal(redeem.quantity.value, '9')
  assert.match(redeem.stock.textContent, /当前可兑换席位 0/)
  if (purchaseUI) assert.equal(redeem.submit.dataset.uiStockEmpty, 'false'); else assert.equal(redeem.submit.disabled, false)
  for (const item of [order,json]) {
    assert.equal(item.quantity.max, '1')
    if (purchaseUI) assert.equal(item.submit.dataset.uiStockEmpty, 'true'); else assert.equal(item.submit.disabled, true)
  }
})

test('hidden tabs and in-flight requests do not create extra inventory polls', async () => {
  let resolve, calls = 0
  const ui = setup(() => { calls++; return new Promise(done => { resolve = done }) })
  ui.document.hidden = true
  ui.start()
  const callback = [...ui.intervals.values()][0]
  await callback()
  assert.equal(calls, 0)
  ui.document.hidden = false
  const pending = callback()
  await callback()
  assert.equal(calls, 1)
  resolve(new Response('{}', { headers: { 'Content-Type': 'application/json' } }))
  await pending
})

test('late authentication failure from the old page cannot stop new page polling', async () => {
  let finishOld, calls = 0
  const ui = setup(() => ++calls === 1 ? new Promise(done => { finishOld = done }) : Promise.resolve(new Response('{}')))
  ui.start()
  ui.start()
  await flush()
  finishOld(new Response('{}', { status: 401 }))
  await flush()
  assert.equal(ui.intervals.size, 1)
  assert.equal(ui.notices.length, 0)
})

test('temporary server failure can retry successfully', async () => {
  let calls = 0
  const ui = setup(async () => { calls++; return new Response('{}', { status: calls === 1 ? 503 : 200 }) })
  ui.start()
  await flush()
  await [...ui.intervals.values()][0]()
  assert.equal(calls, 2)
  assert.equal(ui.intervals.size, 1)
  assert.equal(ui.notices.length, 0)
})
