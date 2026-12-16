import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import test from 'node:test'
import assert from 'node:assert/strict'
const source = readFileSync(new URL('../../app/static/js/console-entry.js', import.meta.url), 'utf8')
function destination(role, next, redirect) {
  const window = { location: { search: next === undefined ? '' : '?next=' + encodeURIComponent(next) } }
  runInNewContext(source, { window, URLSearchParams })
  return window.consoleDestination(role, redirect)
}
test('original login defaults to its own new workspace', () => {
  assert.equal(destination('admin'), '/admin-v2/')
  assert.equal(destination('agent'), '/agent-v2/')
  assert.equal(destination('admin', '/admin-v2/accounts?tab=assets&q=a'), '/admin-v2/accounts?tab=assets&q=a')
  assert.equal(destination('agent', '/agent-v2/network?tab=invites'), '/agent-v2/network?tab=invites')
  assert.equal(destination('agent', '/agent/network?tab=invites'), '/agent-v2/network?tab=invites')
})
test('retired agent links are translated into the Vue workspace', () => {
  assert.equal(destination('agent', '/agent/orders?status=paid'), '/agent-v2/orders?status=paid')
})
test('login return destinations cannot escape the workspace or loop', () => {
  for (const role of ['admin', 'agent']) {
    const base = `/${role}-v2/`
    for (const next of ['https://evil.test', '//evil.test', base + '../login', base + '%2e%2e/login', base + 'login', base + 'login/', base + '\\evil', base + '\nevil', role === 'admin' ? '/agent-v2/' : '/admin-v2/']) {
      assert.equal(destination(role, next), role === 'agent' ? '/agent-v2/' : base, next)
    }
  }
})
test('mandatory password change takes priority over requested page', () => {
  assert.equal(destination('admin', '/admin-v2/catalog', '/admin/settings#settings-password'), '/admin-v2/settings?tab=password')
})
