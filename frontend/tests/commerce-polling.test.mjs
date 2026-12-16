import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'

const source = readFileSync(new URL('../src/layouts/KoiLayout.vue', import.meta.url), 'utf8')
const block = source.slice(source.indexOf('let eventTimer:'), source.indexOf('function resize()'))
const js = ts.transpile(block, { target: ts.ScriptTarget.ES2022 })
const flush = () => new Promise(setImmediate)

function setup(request, { hidden = false, required = false, loaded = true } = {}) {
  const timers = new Map(), mounts = [], unmounts = [], watchers = []
  const document = { hidden, addEventListener() {}, removeEventListener() {} }
  const contactProfileRequired = { value: required }
  const distributionAccessLoaded = { value: loaded }
  let id = 0
  const controls = runInNewContext(js + '\n({pollCommerce,wakeCommerce})', {
    agentMode: true, contactProfileRequired, distributionAccessLoaded, request, document, Event,
    window: { dispatchEvent() {}, addEventListener() {}, removeEventListener() {} },
    loadDistributionAccess: async () => {},
    setTimeout: (callback, delay) => { timers.set(++id, { callback, delay }); return id },
    clearTimeout: key => timers.delete(key),
    onMounted: fn => mounts.push(fn), onBeforeUnmount: fn => unmounts.push(fn),
    watch: (_source, fn) => watchers.push(fn),
  })
  return { ...controls, timers, document, contactProfileRequired, distributionAccessLoaded, watchers,
    start: () => mounts.forEach(fn => fn()), stop: () => unmounts.forEach(fn => fn()) }
}

test('unchanged commerce backs off to 30 seconds and changes reset it', async () => {
  let changed = false
  const ui = setup(async () => ({ enabled: true, events: changed ? [{}] : [], cursor: 0 }))
  for (const expected of [10000, 20000, 30000, 30000]) {
    await ui.pollCommerce()
    assert.equal(ui.timers.size, 1)
    assert.equal([...ui.timers.values()][0].delay, expected)
  }
  changed = true
  await ui.pollCommerce()
  assert.equal([...ui.timers.values()][0].delay, 5000)
  ui.stop()
  assert.equal(ui.timers.size, 0)
})

test('hidden pages do not poll and visible pages resume polling', async () => {
  let calls = 0
  const ui = setup(async () => { calls++; return { enabled: false } }, { hidden: true })
  ui.start()
  await flush()
  assert.equal(calls, 0)
  ui.document.hidden = false
  ui.wakeCommerce()
  await flush()
  assert.equal(calls, 1)
  assert.equal([...ui.timers.values()][0].delay, 30000)
  ui.stop()
})

test('business polling waits for the first successful capability response', async () => {
  let calls = 0
  const ui = setup(async () => { calls++; return { enabled: false } }, { loaded: false })
  ui.start()
  await flush()
  assert.equal(calls, 0)
  ui.distributionAccessLoaded.value = true
  ui.watchers[0]([true, false])
  await flush()
  assert.equal(calls, 1)
  ui.stop()
})

test('in-flight requests never overlap or schedule after unmount', async () => {
  let finish, calls = 0
  const ui = setup(() => { calls++; return new Promise(resolve => { finish = resolve }) })
  const running = ui.pollCommerce()
  await ui.pollCommerce()
  ui.wakeCommerce()
  assert.equal(calls, 1)
  ui.stop()
  finish({ enabled: false })
  await running
  assert.equal(ui.timers.size, 0)
})

test('temporary errors back off but tab activation recovers promptly', async () => {
  let fail = true
  const ui = setup(async () => { if (fail) throw new Error('synthetic'); return { enabled: false } })
  for (let i = 0; i < 5; i++) await ui.pollCommerce()
  assert.equal([...ui.timers.values()][0].delay, 60000)
  fail = false
  ui.wakeCommerce()
  await flush()
  assert.equal([...ui.timers.values()][0].delay, 30000)
  ui.stop()
})
