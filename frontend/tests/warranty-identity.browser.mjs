// Current automatic reconciliation contract; all data and routes are synthetic.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..'), origin = 'http://warranty-identity.test'
const code = 'TEST-IDENTITY-AAAA'
const card = verified => ({
  redemption_policy: 'multi_account', warranty_state: 'active', warranty_start_mode: 'first_success',
  warranty_started_at: new Date(Date.now() - 3600000).toISOString(), warranty_deadline: new Date(Date.now() + 86400000).toISOString(),
  server_now: new Date().toISOString(), warranty_duration_hours: 72, seat_type: 'premium',
  max_redemptions: 5, used_redemptions: 1, reserved_redemptions: 0, max_bindings: 1, binding_count: 1, can_redeem: true,
  bindings: [{ id: 1, email: 'old@example.test', team_id: 1, team_name: 'Synthetic Team', state: 'joined', status: 'joined',
    member_identity: verified ? { verified: true, name: 'Sofia <script>synthetic</script>', member_id_hint: '...abcdef' } : { verified: false } }],
})
const html = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/static/css/multi-warranty.css"></head>
<body><input id="code"><section id="multiWarrantyPanel" hidden></section><div id="inviteEmailGroup" hidden><input id="email" disabled></div><button id="verifyBtn">Verify</button>
<script type="module" src="/static/js/warranty-redemption.js"></script></body></html>`
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
const checks = []
async function fixture({ result, status = 200, delay = false, pending = false } = {}) {
  const context = await browser.newContext(), page = await context.newPage(), requests = [], errors = []
  let verified = false, release
  const gate = delay ? new Promise(resolve => { release = resolve }) : Promise.resolve()
  const operation = () => ({ operation_id: 'existing-review', operation_token: 'existing-operation-token', status: 'review', kind: 'replace', old_binding_id: 1, stage: 'awaiting_removal_visibility', warranty: card(verified) })
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin)
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html })
    if (url.pathname.startsWith('/static/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.css') ? 'text/css' : 'text/javascript', body: await fs.readFile(file) })
    }
    requests.push({ path: url.pathname, body: request.method() === 'POST' ? request.postDataJSON() : null })
    if (url.pathname === '/redeem/warranty/identity/reconcile') {
      await gate
      verified = status === 200 && result?.verified === true && !result.absent
      return route.fulfill({ status, json: result })
    }
    if (url.pathname === '/redeem/warranty/status') return route.fulfill({ json: { success: true, warranty: { ...card(verified), ...(pending ? { busy: true, active_operation: operation() } : {}) } } })
    if (url.pathname === '/redeem/warranty/operations/existing-operation-token') return route.fulfill({ json: operation() })
    throw new Error('No redemption, invitation, removal or legacy identity endpoints allowed: ' + url.pathname)
  })
  await page.goto(origin)
  await page.waitForFunction(() => !!window.warrantyRedemption)
  await page.evaluate(({ code, snapshot }) => {
    document.getElementById('code').value = code
    window.warrantyRedemption.adopt({ warranty_session_token: 'synthetic-session-A', warranty: snapshot }, code)
  }, { code, snapshot: { ...card(false), ...(pending ? { busy: true, active_operation: operation() } : {}) } })
  return { page, requests, release, close: async () => { assert.deepEqual(errors, []); await context.close() } }
}
async function identify(f) {
  await f.page.locator('#warrantyIdentify1').click()
  await f.page.locator('#warrantyIdentityResult, #warrantyWarning').waitFor()
  await f.page.waitForFunction(() => !document.getElementById('warrantyIdentityBack').disabled)
}
try {
  for (const state of ['unresolved', 'unavailable', 'identified', 'absent']) {
    const verified = ['identified', 'absent'].includes(state)
    const f = await fixture({ result: { success: true, verified, absent: state === 'absent', state, message: '<img src=x onerror=alert(1)> synthetic' } })
    try {
      if (state === 'unavailable') await f.page.setViewportSize({ width: 390, height: 844 })
      await identify(f)
      assert.match(await f.page.locator('#warrantyIdentityResult').innerText(), /<img src=x onerror=alert\(1\)>/)
      assert.equal(await f.page.locator('#warrantyIdentityResult img').count(), 0)
      assert.equal(await f.page.locator('#warrantyIdentityResult.mw-tone-success').count(), verified ? 1 : 0)
      assert.equal(await f.page.locator('#warrantyIdentityContinue').count(), verified ? 1 : 0)
      assert.equal(await f.page.locator('#warrantyIdentityStart, #warrantyIdentityName').count(), 0)
      assert.deepEqual(f.requests.find(r => r.path.endsWith('/identity/reconcile')).body, { warranty_session_token: 'synthetic-session-A', binding_id: 1 })
      checks.push(`${state}: automatic result, escaped text, no manual-name flow and no business operation`)
    } finally { await f.close() }
  }
  for (const status of [409, 429]) {
    const f = await fixture({ status, result: { detail: 'Synthetic unavailable' } })
    try {
      await identify(f)
      assert.equal(await f.page.locator('#warrantyIdentityResult').count(), 0)
      assert.equal(await f.page.locator('#warrantyIdentityContinue').count(), 0)
      assert.equal(await f.page.locator('#warrantyIdentityCheck:enabled').count(), 1)
      checks.push(`HTTP ${status}: no false success and retry remains available`)
    } finally { await f.close() }
  }
  {
    const f = await fixture({ delay: true, result: { success: true, verified: true, absent: false, state: 'identified' } })
    try {
      await f.page.locator('#warrantyIdentify1').click()
      await f.page.waitForFunction(() => document.getElementById('warrantyIdentityBack')?.disabled)
      await f.page.evaluate(snapshot => {
        window.warrantyRedemption.reset()
        document.getElementById('code').value = 'TEST-OTHER-BBBB'
        window.warrantyRedemption.adopt({ warranty_session_token: 'synthetic-session-B', warranty: snapshot }, 'TEST-OTHER-BBBB')
      }, card(false))
      const response = f.page.waitForResponse(r => new URL(r.url()).pathname.endsWith('/identity/reconcile'))
      f.release(); await (await response).finished()
      await f.page.evaluate(() => new Promise(requestAnimationFrame))
      const saved = await f.page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')))
      assert.equal(saved.code, 'TEST-OTHER-BBBB')
      assert.equal(saved.identity, undefined)
      checks.push('late reconciliation response cannot attach to a different card')
    } finally { f.release(); await f.close() }
  }
  {
    const f = await fixture({ pending: true, result: { success: true, verified: false, absent: false, state: 'unresolved' } })
    try {
      await identify(f)
      const saved = await f.page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')))
      assert.equal(saved.operation_token, 'existing-operation-token')
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.pending), true)
      checks.push('identity inspection preserves the original pending operation')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ result: { success: true, verified: true } })
    try {
      await identify(f)
      assert.equal(await f.page.locator('#warrantyIdentityResult, #warrantyIdentityContinue').count(), 0)
      checks.push('incomplete automatic result cannot become a verified identity')
    } finally { await f.close() }
  }
  console.log(JSON.stringify({ passed: checks.length, checks, network: 'synthetic fixture only' }))
} finally { await browser.close() }
