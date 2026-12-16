import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/core/adminReadability.ts', import.meta.url), 'utf8')
const compiled = ts.transpile(source.replace(/^import .+$/gm, '').replace(/\bexport /g, ''), { target: ts.ScriptTarget.ES2022 })
function setup({ path = '/admin-v2/', saved = null, blocked = false } = {}) {
  const classes = new Set(), listeners = new Map(), storage = new Map()
  if (saved !== null) storage.set('console:admin-readable', saved)
  const controls = runInNewContext(compiled + '\n({adminReadable,toggleAdminReadable,readableWidth})', {
    ref: value => ({ value }),
    window: { location: { pathname: path }, addEventListener: (type, listener) => listeners.set(type, listener) },
    document: { documentElement: { classList: { toggle: (name, active) => active ? classes.add(name) : classes.delete(name) } } },
    localStorage: {
      getItem: key => { if (blocked) throw new Error('blocked'); return storage.get(key) ?? null },
      setItem: (key, value) => { if (blocked) throw new Error('blocked'); storage.set(key, value) },
    },
  })
  return { ...controls, classes, storage, storageEvent: key => listeners.get('storage')({ key }) }
}
test('admin toggle persists and restores without touching the theme', () => {
  const ui = setup()
  assert.equal(ui.adminReadable.value, false)
  ui.toggleAdminReadable()
  assert.equal(ui.adminReadable.value, true)
  assert.ok(ui.classes.has('admin-readable'))
  assert.equal(ui.storage.get('console:admin-readable'), '1')
  assert.equal(ui.storage.has('console:theme'), false)
  assert.equal(setup({ path: '/admin-v2/settings', saved: '1' }).adminReadable.value, true)
  ui.toggleAdminReadable()
  assert.equal(ui.classes.has('admin-readable'), false)
  assert.equal(ui.storage.get('console:admin-readable'), '0')
})
test('member and non-admin paths cannot enable the preference', () => {
  for (const path of ['/agent-v2/', '/agent/register', '/admin-v2-other']) {
    const ui = setup({ path, saved: '1' })
    ui.toggleAdminReadable()
    ui.storageEvent('console:admin-readable')
    assert.equal(ui.adminReadable.value, false)
    assert.equal(ui.classes.has('admin-readable'), false)
    assert.equal(ui.storage.get('console:admin-readable'), '1')
  }
})
test('blocked browser storage does not prevent one-click operation', () => {
  const ui = setup({ blocked: true })
  ui.toggleAdminReadable()
  assert.ok(ui.classes.has('admin-readable'))
  ui.toggleAdminReadable()
  assert.equal(ui.adminReadable.value, false)
})
test('other admin tabs synchronize the preference and clearing resets it', () => {
  const ui = setup()
  ui.storage.set('console:admin-readable', '1')
  ui.storageEvent('unrelated')
  assert.equal(ui.adminReadable.value, false)
  ui.storageEvent('console:admin-readable')
  assert.equal(ui.adminReadable.value, true)
  ui.storage.clear()
  ui.storageEvent(null)
  assert.equal(ui.adminReadable.value, false)
})
test('table widths scale only while enabled and preserve automatic columns', () => {
  const ui = setup()
  assert.equal(ui.readableWidth(136), 136)
  ui.toggleAdminReadable()
  assert.equal(ui.readableWidth(136), 177)
  assert.equal(ui.readableWidth(undefined), undefined)
  ui.toggleAdminReadable()
  assert.equal(ui.readableWidth(136), 136)
})
test('admin-only pressed button and root-scoped dialogs share readable styles', () => {
  const layout = readFileSync(new URL('../src/layouts/KoiLayout.vue', import.meta.url), 'utf8')
  const css = readFileSync(new URL('../src/adminReadable.css', import.meta.url), 'utf8')
  const table = readFileSync(new URL('../src/components/DataTable.vue', import.meta.url), 'utf8')
  assert.match(layout, /v-if="!agentMode"[^>]*adminReadable/)
  assert.match(layout, /aria-label="老登模式" :aria-pressed="String\(adminReadable\)"/)
  assert.match(css, /html\.dark\.admin-readable/)
  assert.match(css, /--el-font-size-base: 18px/)
  assert.match(css, /\.el-message-box__message/)
  assert.match(css, /html\.admin-readable \.row-actions \{ flex-wrap: wrap/)
  assert.match(table, /readableWidth\(operationsWidth\)/)
  assert.doesNotMatch(css, /\bzoom:|font-size:\s*[^;]*vw/)
})
