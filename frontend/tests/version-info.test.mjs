import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'

const source = readFileSync(new URL('../src/components/VersionInfo.vue', import.meta.url), 'utf8')
const script = source.split('<script setup lang="ts">')[1].split('</script>')[0]
  .replace(/^import .+$/gm, '').replace(/^defineProps.+$/m, '')
const js = ts.transpile(script, { target: ts.ScriptTarget.ES2022 })
const flush = () => new Promise(setImmediate)
function setup(request, agentMode = true) {
  const mounts = [], unmounts = [], timers = new Map(), routes = [], events = []
  const document = { hidden: false, addEventListener() {}, removeEventListener() {} }
  let id = 0
  const ui = runInNewContext(js + '\n({load,show,visibilityChanged,state,open,panel,label,updateAvailable,failed})', {
    request, agentMode, router: { push: path => routes.push(path) }, document,
    window: { addEventListener() {}, removeEventListener() {} }, AbortController,
    ref: value => ({ value }), computed: getter => ({ get value() { return getter() } }),
    defineAsyncComponent: fn => fn, useRoute: () => ({ query: {} }), watch() {},
    defineEmits: () => event => events.push(event),
    onMounted: fn => mounts.push(fn), onBeforeUnmount: fn => unmounts.push(fn),
    setTimeout: (fn, delay) => { timers.set(++id, { fn, delay }); return id },
    clearTimeout: key => timers.delete(key),
  })
  return { ...ui, timers, routes, events, document, stop: () => unmounts.forEach(fn => fn()), start: () => mounts.forEach(fn => fn()) }
}
test('opening version notes closes the mobile sidebar before the dialog is displayed', async () => {
  const ui = setup(async () => ({ status: 'unchecked' }))
  ui.show()
  assert.deepEqual(ui.events, ['open'])
  assert.equal(ui.open.value, true)
  const layout = readFileSync(new URL('../src/layouts/KoiLayout.vue', import.meta.url), 'utf8')
  assert.match(layout, /<VersionInfo[^>]+@open="mobileOpen = false"/)
  await flush()
  ui.stop()
})
test('version status distinguishes new, unchecked and failed checks without guessing latest', async () => {
  let status = 'unchecked', fail = false
  const ui = setup(async path => {
    assert.equal(path, '/console-api/release-info')
    if (fail) throw new Error('offline')
    return { status, current_version: '3.8.2', available_version: '3.9.0', current_release: { channel: 'test' } }
  })
  await ui.load()
  assert.match(ui.label.value, /测试候选版/)
  assert.equal(ui.updateAvailable.value, false)
  status = 'available'; await ui.load()
  assert.equal(ui.updateAvailable.value, true)
  assert.match(ui.label.value, /3.9.0/)
  fail = true; await ui.load()
  assert.equal(ui.updateAvailable.value, false)
  assert.match(ui.label.value, /暂不可用/)
  ui.stop()
})
test('version notes stay accessible while update management requires admin mode and server capability', async () => {
  assert.match(source, /<SystemUpdate v-if="open && panel === 'update' && !agentMode && state\.can_update"/)
  assert.match(source, /<template v-else>/)
  for (const agentMode of [true, false]) for (const canUpdate of [true, false]) {
    const ui = setup(async () => ({ can_update: canUpdate }), agentMode)
    await ui.load()
    ui.show()
    assert.equal(ui.routes.length, 0)
    assert.equal(ui.open.value, true)
    assert.equal(ui.state.value.can_update, canUpdate)
    assert.equal(ui.panel.value, agentMode ? 'notes' : 'update')
    await flush()
    ui.stop()
  }
})
test('version polling is non-overlapping, stops when hidden and aborts on unmount', async () => {
  let finish, calls = 0, signal
  const ui = setup((_path, options) => {
    calls++; signal = options.signal
    return new Promise(resolve => { finish = resolve })
  })
  const loading = ui.load()
  await ui.load()
  assert.equal(calls, 1)
  finish({ status: 'unchecked' }); await loading
  assert.equal(ui.timers.size, 1)
  assert.equal([...ui.timers.values()][0].delay, 60000)
  ui.document.hidden = true; ui.visibilityChanged()
  assert.equal(ui.timers.size, 0)
  ui.document.hidden = false; ui.visibilityChanged()
  await flush()
  assert.equal(calls, 2)
  ui.stop()
  assert.equal(signal.aborted, true)
  finish({ status: 'unchecked' }); await flush()
  assert.equal(ui.timers.size, 0)
})
