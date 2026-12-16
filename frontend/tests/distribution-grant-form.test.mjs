import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'

const source = readFileSync(new URL('../src/core/commerceV3.ts', import.meta.url), 'utf8')
  .replace(/^import .+$/gm, '').replace(/^export /gm, '')

function harness(grant, overrides = {}) {
  const calls = [], confirmations = []
  const form = runInNewContext(ts.transpile(source, { target: ts.ScriptTarget.ES2022 }) + '\ndistributionForm', {
    request: async path => {
      calls.push({ method: 'GET', path })
      return path.includes('/grants/') ? { grant } : { items: [{ id: 5, name: 'Fixture product' }] }
    },
    post: async (path, body) => { calls.push({ method: 'POST', path, body }); return { success: true } },
    toggle: (key, label) => ({ key, label, type: 'switch', default: false }),
    number: (key, label, value) => ({ key, label, type: 'number', default: value }),
    ElMessageBox: { confirm: async (...args) => { confirmations.push(args) } },
    ...overrides,
  })
  return { form, calls, confirmations }
}

test('absent or incomplete grants default to disabled without writing permissions', async () => {
  for (const grant of [null, undefined, {}, { active: null }, { active: false }, { active: 'false' }]) {
    const ui = harness(grant)
    const spec = await ui.form({ id: 222, display_name: 'Fixture' })
    assert.equal(spec.values.active, false)
    assert.equal(ui.calls.length, 2)
    assert.ok(ui.calls.every(call => call.method === 'GET'))
    assert.equal(ui.confirmations.length, 0)
  }
})

test('enabled grants retain their actual restrictions and concurrency version', async () => {
  const ui = harness({ active: true, product_ids: [5], max_markup_bps: 1250,
    expires_at: '2027-01-01T00:00:00+08:00', version: 7 })
  const spec = await ui.form({ id: 222 })
  assert.equal(spec.values.active, true)
  assert.equal(spec.values.all_products, false)
  assert.deepEqual(Array.from(spec.values.product_ids), [5])
  assert.equal(spec.values.max_markup_percent, 12.5)
  await spec.submit(spec.values)
  assert.equal(ui.confirmations.length, 1)
  assert.equal(ui.calls.at(-1).body.expected_version, 7)
  assert.equal(ui.calls.at(-1).body.active, true)
})

test('saving an untouched ungranted form cannot silently authorize an account', async () => {
  const ui = harness(null)
  const spec = await ui.form({ id: 222 })
  await spec.submit(spec.values)
  assert.equal(ui.confirmations.length, 0)
  assert.equal(ui.calls.at(-1).body.active, false)
  assert.equal(ui.calls.at(-1).body.expected_version, 0)
})

test('enabling still requires explicit confirmation and cancellation sends no mutation', async () => {
  const ui = harness(null, { ElMessageBox: { confirm: async () => { throw new Error('cancel') } } })
  const spec = await ui.form({ id: 222 })
  await assert.rejects(spec.submit({ ...spec.values, active: true }), /cancel/)
  assert.ok(ui.calls.every(call => call.method === 'GET'))
})

test('grant and catalog reads start together and a failed grant read never creates a form', async () => {
  const pending = new Map()
  const ui = harness(null, { request: path => new Promise((resolve, reject) => pending.set(path, { resolve, reject })) })
  const form = ui.form({ id: 222 })
  assert.equal(pending.size, 2)
  pending.get('/admin/card-products?per_page=200').resolve({ items: [] })
  pending.get('/admin/commerce/grants/222').reject(new Error('permission read failed'))
  await assert.rejects(form, /permission read failed/)
})
