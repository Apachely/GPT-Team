// Synthetic cards only. Verify that the code input, modal and accepted command stay on one card.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'
import { mockAcceptedTerms } from './terms-business-fixture.cjs'
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE ? pathToFileURL(process.env.PLAYWRIGHT_MODULE).href : 'playwright')
const root = path.resolve(import.meta.dirname, '../..'), origin = 'http://warranty-session.test'
const codes = { a: 'TEST-CARD-AAAA', b: 'TEST-CARD-BBBB' }
const snapshot = code => ({ redemption_policy: 'multi_account', warranty_state: 'active', warranty_start_mode: 'first_success',
  warranty_duration_hours: 72, warranty_started_at: new Date(Date.now() - 3600000).toISOString(), warranty_deadline: new Date(Date.now() + 86400000).toISOString(),
  seat_type: 'premium', max_redemptions: 5, used_redemptions: 1, reserved_redemptions: 0, max_bindings: 1, binding_count: 1,
  can_redeem: true, busy: false, server_now: new Date().toISOString(),
  bindings: [{ id: code === codes.a ? 1 : 2, email: code === codes.a ? 'a@example.com' : 'b@example.com', team_id: 1, team_name: 'Synthetic Team', state: 'joined', status: 'joined' }] })
const html = `<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="/static/css/multi-warranty.css">
<style>.step:not(.active),.tab-panel:not(.active){display:none}</style>
<script type="module" src="/static/js/warranty-redemption.js"></script></head><body>
<h1 id="publicActionTitle">兑换</h1><p id="publicActionSubtitle"></p>
<button id="tabRedeem" class="top-tab active" data-tab="redeem">兑换</button><button id="tabWarranty" class="top-tab" data-tab="warranty">质保查询</button>
<section id="step1" class="step active"><section id="redeemPanel" class="tab-panel active">
<form id="verifyForm"><label for="code">卡密</label><input id="code" required><section id="multiWarrantyPanel" hidden></section>
<div id="inviteEmailGroup" hidden><input id="email" type="email" disabled></div><button id="verifyBtn" type="submit">验证卡密</button></form></section>
<section id="warrantyPanel" class="tab-panel"><form id="warrantyForm"><input id="warrantyInput"><button id="checkWarrantyBtn">查询</button></form>
<div id="warrantyResultContainer" hidden><div id="warrantyContent" tabindex="-1"></div></div></section></section>
<section id="step3" class="step"><div id="resultContent" tabindex="-1"></div></section><div id="toast"></div>
<script>window.REDEEM_TURNSTILE={enabled:false};window.REDEEM_ANNOUNCEMENTS=[];</script><script src="/static/js/redeem.js"></script></body></html>`
const browser = await chromium.launch({ headless: true, ...(process.env.BROWSER_CHANNEL ? { channel: process.env.BROWSER_CHANNEL } : {}) })
const results = []
async function fixture({ pending = false, restore = false, delayRestore = false, outcome = 'review', restoreOperation = false } = {}) {
  const context = await browser.newContext(), page = await context.newPage(), requests = [], errors = []
  let releaseRestore
  const restoreGate = delayRestore ? new Promise(resolve => { releaseRestore = resolve }) : Promise.resolve()
  page.on('pageerror', error => errors.push(error.message))
  const pendingOperation = { operation_id: 'synthetic-operation', operation_token: 'synthetic-operation-token', status: outcome, kind: 'replace', stage: ['completed', 'succeeded'].includes(outcome) ? 'completed' : 'awaiting_removal_visibility', old_binding_id: 1, message: 'Synthetic operation result', warranty: snapshot(codes.a) }
  if (restore) await context.addInitScript(({ code, restoreOperation }) => sessionStorage.setItem('multi_account_warranty_session_v1', JSON.stringify({ code, warranty_session_token: 'session:' + code, modal_open: false, ...(restoreOperation ? { operation_token: 'synthetic-operation-token' } : {}) })), { code: codes.a, restoreOperation })
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url())
    assert.equal(url.origin, origin, 'No live service may be contacted')
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html })
    if (url.pathname.startsWith('/static/')) {
      const file = path.resolve(root, 'app', '.' + url.pathname)
      assert(file.startsWith(path.join(root, 'app/static') + path.sep))
      return route.fulfill({ contentType: file.endsWith('.css') ? 'text/css' : 'text/javascript', body: await fs.readFile(file) })
    }
    const body = request.method() === 'POST' ? request.postDataJSON() : null
    requests.push({ path: url.pathname, body })
    if (url.pathname === '/redeem/verify') return route.fulfill({ json: { success: true, valid: true, warranty_session_token: 'session:' + body.code,
      warranty: { ...snapshot(body.code), ...(pending && body.code === codes.a ? { active_operation: pendingOperation, busy: true } : {}) } } })
    if (url.pathname === '/redeem/warranty/status') {
      await restoreGate
      return route.fulfill({ json: { success: true, warranty: snapshot(body.warranty_session_token.slice('session:'.length)) } })
    }
    if (url.pathname.startsWith('/redeem/warranty/operations/')) return route.fulfill({ json: pendingOperation })
    if (url.pathname === '/redeem/warranty/confirmation') return route.fulfill({ json: { success: true, warranty: snapshot(codes.a), confirmation_token: 'synthetic-confirmation',
      subject: { action: 'replace', old_binding_id: 1, old_email: 'a@example.com', email: body.email, remote_removal: true, remaining_after: 3 } } })
    if (url.pathname === '/redeem/warranty/confirm') return route.fulfill({ json: pendingOperation })
    throw new Error('Unexpected request: ' + url.pathname)
  })
  await mockAcceptedTerms(page)
  await page.goto(origin)
  await page.waitForFunction(() => !!window.warrantyRedemption)
  return { page, requests, errors, releaseRestore, close: async () => { assert.deepEqual(errors, []); await context.close() } }
}
async function verify(page, code) {
  await page.locator('#code').fill(code); await page.locator('#verifyBtn').click(); await page.locator('#warrantyModal[open]').waitFor()
}
async function expectCard(page, letter) {
  assert.equal(await page.locator('#code').inputValue(), codes[letter])
  assert.match(await page.locator('#warrantyModal').innerText(), new RegExp(letter + '@example.com'))
  assert.equal(await page.locator('#warrantyModal').innerText().then(text => text.includes(codes[letter])), false, 'Modal must not expose the full card')
  assert.match(await page.locator('#warrantyModalHint').innerText(), new RegExp('\\*\\*\\*\\*-' + (letter === 'a' ? 'AAAA' : 'BBBB')))
}
async function complete(page) {
  await verify(page, codes.a)
  await page.locator('#warrantyStart').click()
  await page.locator('#warrantyEmail').fill('new@example.test')
  await page.locator('input[name="warrantyOldBinding"]').check()
  await page.locator('#warrantyPreview').click()
  await page.locator('#warrantyAcknowledgeOld').check()
  await page.locator('#warrantyAcknowledgeNew').check()
  await page.locator('#warrantyConfirm').click()
  await page.locator('#warrantyDismiss').waitFor()
}
try {
  for (const outcome of ['completed', 'succeeded']) {
    const f = await fixture({ outcome })
    try {
      await complete(f.page)
      assert.equal(await f.page.locator('#code').inputValue(), '')
      assert.equal(await f.page.evaluate(() => sessionStorage.getItem('multi_account_warranty_session_v1')), null)
      await f.page.locator('#warrantyDismiss').click()
      await f.page.locator('#verifyBtn').click()
      await f.page.locator('#warrantyModal[open]').waitFor()
      assert.equal(await f.page.locator('#code').inputValue(), '')
      assert.equal(f.requests.filter(r => r.path === '/redeem/warranty/confirm').length, 1)
      await f.page.locator('#warrantyDismiss').click()
      await f.page.locator('#warrantyNewCard').click()
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.active), false)
      assert.equal(await f.page.locator('#code').getAttribute('required'), '')
      await verify(f.page, codes.b)
      await expectCard(f.page, 'b')
      results.push(outcome + ' clears code/storage, retains one receipt, and allows another card')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ outcome: 'completed' })
    try {
      await complete(f.page)
      await f.page.locator('#warrantyManageAgain').click()
      assert.equal(await f.page.locator('#code').inputValue(), codes.a)
      assert.equal(await f.page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')).code), codes.a)
      results.push('explicit return to managing a reusable card restores its own identity')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ outcome: 'completed' })
    try {
      await complete(f.page)
      const before = f.requests.length
      await f.page.reload()
      await f.page.waitForFunction(() => !!window.warrantyRedemption)
      assert.equal(await f.page.locator('#code').inputValue(), '')
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.active), false)
      assert.equal(f.requests.slice(before).some(r => r.path.startsWith('/redeem/warranty')), false)
      results.push('reloading a completed receipt does not restore the redeemed card')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ outcome: 'completed', restore: true, restoreOperation: true })
    try {
      await f.page.waitForFunction(() => !sessionStorage.getItem('multi_account_warranty_session_v1'))
      assert.equal(await f.page.locator('#code').inputValue(), '')
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.active), false)
      results.push('legacy cached completed operation is verified and removed on restoration')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ outcome: 'failed' })
    try {
      await complete(f.page)
      assert.equal(await f.page.locator('#code').inputValue(), codes.a)
      assert.equal(await f.page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')).code), codes.a)
      results.push('failed operation keeps its card available for retry')
    } finally { await f.close() }
  }
  {
    const f = await fixture()
    try {
      await f.page.locator('#code').fill(codes.a); await f.page.locator('#code').press('Enter'); await f.page.locator('#warrantyModal[open]').waitFor(); await expectCard(f.page, 'a')
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.active), true)
      results.push('keyboard submission keeps its verified session when opening the modal blurs the input')
    } finally { await f.close() }
  }
  for (const mode of ['input', 'change', 'silent']) {
    const f = await fixture()
    try {
      await verify(f.page, codes.a); await f.page.locator('#warrantyModalClose').click()
      if (mode === 'input') await f.page.locator('#code').fill(codes.b)
      else await f.page.evaluate(({ code, mode }) => { document.getElementById('code').value = code; if (mode === 'change') document.getElementById('code').dispatchEvent(new Event('change', { bubbles: true })) }, { code: codes.b, mode })
      await f.page.locator('#verifyBtn').click(); await f.page.locator('#warrantyModal[open]').waitFor(); await expectCard(f.page, 'b')
      assert.deepEqual(f.requests.filter(r => r.path === '/redeem/verify').map(r => r.body.code), [codes.a, codes.b])
      results.push(mode + ' switches to the newly verified card')
    } finally { await f.close() }
  }
  {
    const f = await fixture()
    try {
      await verify(f.page, codes.a); await f.page.locator('#warrantyModalClose').click()
      await f.page.evaluate(code => { window.REDEEM_TURNSTILE = { enabled: true, siteKey: 'synthetic-key' }; showWarrantyResult({ can_reuse: true, records: [{ code, email: 'b@example.com', has_warranty: true, warranty_valid: true, record_status: 'active' }] }) }, codes.b)
      await f.page.getByRole('button', { name: '一键换车', exact: true }).click()
      assert.equal(await f.page.locator('#code').inputValue(), codes.b)
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.active), false)
      await f.page.evaluate(() => { window.REDEEM_TURNSTILE.enabled = false })
      await f.page.locator('#verifyBtn').click(); await f.page.locator('#warrantyModal[open]').waitFor(); await expectCard(f.page, 'b')
      results.push('legacy one-click button clears the previous card before its captcha return')
    } finally { await f.close() }
  }
  for (const stage of ['details', 'confirmation']) {
    const f = await fixture()
    try {
      await verify(f.page, codes.a); await f.page.locator('#warrantyStart').click(); await f.page.locator('#warrantyEmail').fill('new@example.com'); await f.page.locator('input[name="warrantyOldBinding"]').check()
      if (stage === 'confirmation') {
        await f.page.locator('#warrantyPreview').click()
        await f.page.locator('#warrantyConfirm').waitFor()
        await f.page.locator('#warrantyAcknowledgeOld').check(); await f.page.locator('#warrantyAcknowledgeNew').check()
      }
      await f.page.evaluate(code => { document.getElementById('code').value = code }, codes.b)
      await f.page.locator(stage === 'details' ? '#warrantyPreview' : '#warrantyConfirm').click()
      assert.equal(await f.page.evaluate(() => window.warrantyRedemption.active), false)
      assert.equal(f.requests.some(r => r.path === '/redeem/warranty/confirm'), false)
      assert.equal(f.requests.filter(r => r.path === '/redeem/warranty/confirmation').length, stage === 'details' ? 0 : 1)
      results.push(stage + ' rejects a changed input before sending the old card command')
    } finally { await f.close() }
  }
  {
    const f = await fixture()
    try {
      await verify(f.page, codes.a); await f.page.locator('#warrantyStart').click(); await f.page.locator('#warrantyEmail').fill('new@example.com'); await f.page.locator('input[name="warrantyOldBinding"]').check()
      await f.page.locator('#warrantyPreview').click(); await f.page.locator('#warrantyAcknowledgeOld').check(); await f.page.locator('#warrantyAcknowledgeNew').check(); await f.page.locator('#warrantyConfirm').click()
      await f.page.waitForFunction(() => window.warrantyRedemption.pending)
      assert.deepEqual(f.requests.filter(r => r.path === '/redeem/warranty/confirm').map(r => r.body), [{ warranty_session_token: 'session:' + codes.a, confirmation_token: 'synthetic-confirmation', accepted: true }])
      assert.match(await f.page.locator('#warrantyModalHint').innerText(), /\*\*\*\*-AAAA/)
      results.push('unchanged card sends exactly its confirmed operation and retains its masked identity')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ pending: true })
    try {
      await verify(f.page, codes.a); await f.page.locator('#warrantyModalClose').click()
      await f.page.evaluate(code => showWarrantyResult({ can_reuse: true, records: [{ code, email: 'b@example.com', has_warranty: true, warranty_valid: true, record_status: 'active' }] }), codes.b)
      await f.page.getByRole('button', { name: '一键换车', exact: true }).click(); await f.page.locator('#warrantyModal[open]').waitFor()
      assert.equal(await f.page.locator('#code').inputValue(), codes.a)
      assert.equal(await f.page.locator('#code').isDisabled(), true)
      assert.equal(await f.page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')).operation_token), 'synthetic-operation-token')
      assert.match(await f.page.locator('#warrantyModal').innerText(), /原卡仍有处理中/)
      assert.equal(f.requests.some(r => r.path === '/redeem/confirmation'), false)
      results.push('pending operation retains its original card and blocks legacy cross-card entry')
    } finally { await f.close() }
  }
  {
    const f = await fixture({ restore: true, delayRestore: true })
    try {
      await verify(f.page, codes.b)
      const restoredResponse = f.page.waitForResponse(response => new URL(response.url()).pathname === '/redeem/warranty/status')
      f.releaseRestore(); await (await restoredResponse).finished(); await f.page.evaluate(() => new Promise(requestAnimationFrame)); await expectCard(f.page, 'b')
      assert.equal(await f.page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')).code), codes.b)
      results.push('late restoration cannot replace a newly entered card')
    } finally { await f.close() }
  }
  console.log(JSON.stringify({ passed: results.length, checks: results, network: 'synthetic fixtures only' }))
} finally { await browser.close() }
