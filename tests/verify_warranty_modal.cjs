/* Synthetic cards only: every browser request is intercepted, including APIs. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const repo = path.resolve(__dirname, '..');
const artifacts = process.env.WARRANTY_MODAL_ARTIFACTS || path.resolve(repo, '..', 'warranty-modal-artifacts');
const base = 'http://127.0.0.1:8041';
const terminal = status => ['completed', 'failed', 'cancelled'].includes(status);
const card = () => ({ redemption_policy: 'multi_account', seat_type: 'premium', warranty_state: 'active', can_redeem: true,
  max_redemptions: 5, used_redemptions: 2, reserved_redemptions: 0, max_bindings: 1, binding_count: 1,
  warranty_start_mode: 'first_success', warranty_duration_hours: 72, warranty_started_at: '2026-09-12T01:52:02+08:00',
  warranty_deadline: '2026-09-15T01:52:02+08:00', server_now: '2026-09-12T04:00:00+08:00', active_operation: null,
  bindings: [{ id: 7, email: 'old@example.com', team_name: '<img src=x onerror=alert(1)>', status: 'joined', state: 'joined', shared: false, remove_phase: 'none', created_at: '2026-09-12T01:52:02+08:00' }] });
let state = card(), op = null, subject = null, requests = [], scenario = 'normal', hideActive = false, createdOperations = 0;
const html = () => `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/static/css/multi-warranty.css"><style>body{margin:0;background:#eef4f7;font-family:Arial,"Microsoft YaHei",sans-serif;color:#263f4e}main{max-width:480px;margin:8vh auto;padding:30px;background:white;border-radius:20px}input,button{font:inherit}#code{box-sizing:border-box;width:100%;padding:13px;border:1px solid #d5e1e8;border-radius:10px;margin:12px 0 20px}#verifyBtn{padding:14px;width:100%;background:#226776;color:white;border:0;border-radius:12px;margin-top:18px}h1{font-size:24px}label{font-size:13px}@media(max-width:520px){main{margin:20px;padding:22px}}</style></head><body><main><h1>激活 GPT Team</h1>
<form id="verifyForm"><label for="code">兑换码</label><input id="code" required value="SYNTHETIC-CARD"><section id="multiWarrantyPanel" class="multi-warranty-panel" hidden></section><div id="inviteEmailGroup" hidden><label for="email">邮箱地址</label><input id="email" required disabled type="email"></div><button id="verifyBtn" type="submit">验证卡密</button></form></main>
<script>window.fixture=${JSON.stringify(state)};document.getElementById('verifyForm').addEventListener('submit',function(e){e.preventDefault();if(window.warrantyRedemption.active)window.warrantyRedemption.open();else window.warrantyRedemption.adopt({warranty:window.fixture,warranty_session_token:'fixture-session'},'SYNTHETIC-CARD')});</script>
<script type="module" src="/static/js/warranty-redemption.js"></script></body></html>`;
function snapshot() {
  const active = op && !terminal(op.status);
  return { ...state, busy: !!active, reserved_redemptions: active ? 1 : 0, can_redeem: !active && state.warranty_state === 'active', active_operation: active && !hideActive ? { ...op } : null };
}
function response() { return { ...op, success: true, warranty: snapshot() }; }

(async () => {
  fs.mkdirSync(artifacts, { recursive: true });
  const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' });
  const context = await browser.newContext({ viewport: { width: 1200, height: 900 } });
  const page = await context.newPage(), errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('dialog', async popup => { errors.push('Unexpected script dialog: ' + popup.message()); await popup.dismiss(); });
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url());
    if (['fonts.googleapis.com', 'fonts.gstatic.com'].includes(url.hostname)) return route.fulfill({ contentType: 'text/css', body: '' });
    assert.equal(url.origin, base, 'No external requests');
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: process.env.WARRANTY_MODAL_TEMPLATE ? fs.readFileSync(process.env.WARRANTY_MODAL_TEMPLATE, 'utf8') : html() });
    if (url.pathname.startsWith('/static/')) return route.fulfill({ contentType: url.pathname.endsWith('.css') ? 'text/css' : url.pathname.endsWith('.png') ? 'image/png' : 'application/javascript', body: fs.readFileSync(path.join(repo, 'app', url.pathname)) });
    if (url.pathname === '/seat-overview') return route.fulfill({ json: { success: true, available_seats: 0, standard_available_seats: 0, premium_available_seats: 0, groups: [], claim_activity: [], json_inventory: {} } });
    if (url.pathname === '/seat-overview/events') return route.fulfill({ status: 204, body: '' });
    const body = request.method() === 'POST' ? request.postDataJSON() : null;
    requests.push({ path: url.pathname, method: request.method(), body });
    if (url.pathname === '/redeem/verify') return route.fulfill({ json: { success: true, valid: true, teams: [], warranty: snapshot(), warranty_session_token: 'fixture-session' } });
    if (url.pathname === '/redeem/warranty/status') {
      const result = { success: true, warranty: snapshot() }; hideActive = false; return route.fulfill({ json: result });
    }
    if (url.pathname === '/redeem/warranty/confirmation') {
      const old = state.bindings.find(binding => binding.id === body.old_binding_id);
      subject = { action: old ? 'replace' : 'add', old_binding_id: old?.id ?? null, old_email: old?.email, email: body.email, shared_old: !!old?.shared, remote_removal: !!old && !old.shared };
      return route.fulfill({ json: { success: true, subject, warranty: snapshot(), confirmation_token: 'fixture-confirmation', notice: [
        ...(old ? [`移出账号：${old.email}，将失去本卡提供的 Team 席位。`] : []),
        `加入账号：${body.email}`,
        '本次成功消耗 1 次；待接受邀请也占绑定名额。新增和换绑不延长卡码期限。',
        '若旧绑定已解除而新邀请失败，将保留空位，本次不扣成功次数；不会自动重新邀请旧账号。',
        '卡码到期或管理员销毁后永久失效；远端结果未知时先核查，不重复发起兑换。',
        '目标 Team 由系统在相同席位类型的质保工作区中自动选择。',
      ] } });
    }
    if (url.pathname === '/redeem/warranty/confirm') {
      assert.equal(body.confirmation_token, 'fixture-confirmation'); assert.equal(body.accepted, true);
      if (scenario === 'rejected') return route.fulfill({ status: 400, json: { detail: '测试请求明确被拒绝' } });
      if (!op) {
        createdOperations += 1;
        op = { operation_id: 'fixture-operation', operation_token: 'fixture-operation-token', kind: subject.action, old_binding_id: subject.old_binding_id,
          status: 'queued', stage: 'queued', team_id: null, old_released: false, invite_phase: 'none', email: subject.email, message: '等待开始处理', can_cancel: true };
      }
      if (scenario === 'lost') { scenario = 'lost-once'; return route.abort('failed'); }
      if (['bad-json', 'empty-json', 'invalid-json-type'].includes(scenario)) {
        const responseBody = scenario === 'bad-json' ? '{"success":true,' : scenario === 'invalid-json-type' ? '"incomplete"' : '';
        scenario = 'invalid-response-once'; return route.fulfill({ status: 200, contentType: 'application/json', body: responseBody });
      }
      return route.fulfill({ json: response() });
    }
    if (url.pathname === '/redeem/warranty/operations/fixture-operation-token/cancel') {
      op = { ...op, status: 'cancelled', stage: 'cancelled', can_cancel: false, message: '已取消排队，本次未扣成功次数' }; return route.fulfill({ json: response() });
    }
    if (url.pathname === '/redeem/warranty/operations/fixture-operation-token') return route.fulfill({ json: response() });
    throw new Error('Unmocked request: ' + request.method() + ' ' + url.pathname);
  });
  const count = suffix => requests.filter(request => request.path.endsWith(suffix)).length;
  const modal = () => page.locator('#warrantyModal');
  const enter = async () => {
    await page.goto(base); await page.waitForFunction(() => !!window.warrantyRedemption); await page.locator('#code').fill('SYNTHETIC-CARD'); await page.locator('#verifyBtn').click(); await modal().waitFor({ state: 'visible' });
  };
  const details = async () => { await page.locator('#warrantyStart').click(); await page.locator('#warrantyEmail').fill('new@example.com'); };
  const confirm = async () => { await page.locator('#warrantyBinding7').check(); await page.locator('#warrantyPreview').click(); await page.locator('#warrantyAcknowledgeOld').check(); await page.locator('#warrantyAcknowledgeNew').check(); };
  const fresh = async () => { state = card(); op = subject = null; requests = []; scenario = 'normal'; hideActive = false; createdOperations = 0; await page.evaluate(() => { window.warrantyRedemption.reset(true); sessionStorage.clear(); }); };
  try {
    await enter();
    assert.equal(await page.evaluate(() => document.activeElement.id), 'warrantyModalTitle');
    assert.equal(await page.locator('#email').isDisabled(), true, 'Hidden required email does not block management launcher');
    assert.equal(await page.locator('#warrantyModal img').count(), 0, 'Untrusted Team names are text only');
    await page.screenshot({ path: path.join(artifacts, 'overview-desktop.png') });
    await details(); await page.locator('#warrantyPreview').click();
    assert.match(await page.locator('#warrantyWarning').textContent(), /选择/); assert.equal(count('/confirmation'), 0);
    await page.locator('#warrantyBinding7').check(); assert.equal(await page.locator('#warrantyEmail').inputValue(), 'new@example.com');
    await page.locator('#warrantyPreview').click();
    assert.equal(await page.locator('#warrantyConfirm').isDisabled(), true);
    await page.locator('#warrantyAcknowledgeNew').check(); assert.equal(await page.locator('#warrantyConfirm').isDisabled(), true, 'Both old and new identities need acknowledgement');
    await page.locator('#warrantyAcknowledgeOld').check();
    await page.screenshot({ path: path.join(artifacts, 'confirm-desktop.png') });
    await page.keyboard.press('Escape'); await modal().waitFor({ state: 'hidden' });
    assert.equal(count('/confirm'), 0, 'Closing confirmation does not execute');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'verifyBtn');
    await page.locator('#verifyBtn').click(); await page.locator('#warrantyConfirm').evaluate(element => { element.click(); element.click(); });
    await page.locator('#warrantyCancelQueue').waitFor(); assert.equal(count('/confirm'), 1, 'Double click submits one accepted operation');
    assert.equal(await page.locator('[data-stage="prepare"]').getAttribute('data-state'), 'current');
    await page.keyboard.press('Escape'); assert.equal(count('/cancel'), 0, 'Close is never cancel');
    await page.reload(); await page.waitForFunction(() => window.warrantyRedemption?.active);
    assert.equal(await modal().isVisible(), false, 'A collapsed operation remains collapsed after reload');
    assert.equal(count('/confirm'), 1, 'Collapsed reload preserves the original operation');
    await page.locator('#verifyBtn').click();
    op = { ...op, status: 'review', stage: 'awaiting_removal_visibility', team_id: 1, can_cancel: false, message: '等待旧账号移除结果同步，未邀请新账号' };
    state.bindings[0].remove_phase = 'confirming'; await page.locator('#warrantyRefresh').click();
    await page.waitForFunction(() => document.querySelector('#warrantyModalTitle').textContent.includes('移除结果同步'));
    assert.equal(await page.locator('[data-stage="remove"]').getAttribute('data-state'), 'waiting');
    assert.equal(await page.locator('[data-stage="invite"]').getAttribute('data-state'), 'pending');
    await page.locator('#warrantyDismiss').focus(); await page.evaluate(() => window.warrantyRedemption.render());
    assert.equal(await page.evaluate(() => document.activeElement.id), 'warrantyDismiss', 'Progress rendering retains keyboard focus');
    await page.screenshot({ path: path.join(artifacts, 'progress-desktop.png') });
    await page.reload(); await modal().waitFor({ state: 'visible' });
    assert.equal(count('/confirm'), 1, 'Reload restores operation by GET, not a new confirmation');
    assert.equal(await page.locator('[data-stage="remove"]').getAttribute('data-state'), 'waiting');
    op = { ...op, status: 'completed', stage: 'completed', old_released: true, invite_phase: 'accepted', message: '邀请已发送，待接受' };
    state.used_redemptions = 3; state.bindings = [{ ...state.bindings[0], id: 8, email: 'new@example.com', status: 'invited', remove_phase: 'none' }];
    await page.locator('#warrantyRefresh').click(); await page.locator('#warrantyManageAgain').waitFor();
    assert.equal(await page.locator('.mw-operation-step[data-state="done"]').count(), 5);
    assert.match(await page.locator('.mw-bindings').textContent(), /new@example.com/);
    assert.doesNotMatch(await modal().textContent(), /\d+%/);
    await page.screenshot({ path: path.join(artifacts, 'result-desktop.png') });

    for (const responseScenario of ['lost', 'bad-json', 'empty-json', 'invalid-json-type']) {
      await fresh(); scenario = responseScenario; await enter(); await details(); await confirm(); await page.locator('#warrantyConfirm').click();
      await page.waitForFunction(() => document.querySelector('#warrantyModalBody').textContent.includes('服务器结果尚未确认'));
      assert.equal(await page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')).confirmation_token), 'fixture-confirmation', responseScenario + ' retains its accepted token');
      assert.equal(count('/confirm'), 1); assert.equal(createdOperations, 1); hideActive = true;
      await page.reload(); await page.locator('#warrantyCancelQueue').waitFor();
      assert.equal(count('/confirm'), 2, responseScenario + ' reuses the same accepted confirmation token');
      assert.equal(new Set(requests.filter(request => request.path.endsWith('/confirm')).map(request => request.body.confirmation_token)).size, 1);
      assert.equal(createdOperations, 1, responseScenario + ' restores the only created task');
      assert.equal(count('/confirmation'), 1, responseScenario + ' never creates a new confirmation');
    }
    await page.locator('#warrantyCancelQueue').click(); await page.locator('#warrantyManageAgain').waitFor();
    assert.equal(count('/cancel'), 1, 'Cancellation requires its explicit action');
    assert.match(await modal().textContent(), /已取消/);

    await fresh(); scenario = 'rejected'; await enter(); await details(); await confirm(); await page.locator('#warrantyConfirm').click();
    await page.locator('#warrantyPreview').waitFor();
    assert.equal(await page.evaluate(() => JSON.parse(sessionStorage.getItem('multi_account_warranty_session_v1')).confirmation_token), undefined, 'An explicit 400 rejection clears the unaccepted token');
    assert.equal(createdOperations, 0, 'An explicit rejection creates no operation');

    await fresh(); state.bindings = []; state.binding_count = 0; state.used_redemptions = 0;
    state.warranty_started_at = null; state.warranty_deadline = null; state.activation_deadline = '2026-09-19T04:00:00+08:00';
    await enter(); assert.match(await modal().textContent(), /首次成功后/); await details(); await page.locator('#warrantyPreview').click();
    assert.equal(await page.locator('#warrantyAcknowledgeOld').count(), 0, 'An empty slot never asks to remove an old account');
    await page.locator('#warrantyAcknowledgeNew').check(); await page.locator('#warrantyConfirm').click(); await page.locator('#warrantyCancelQueue').waitFor();
    assert.equal(op.kind, 'add'); assert.equal(op.old_binding_id, null); assert.equal(await page.locator('.mw-operation-step').count(), 4);
    assert.equal(count('/confirm'), 1);

    await fresh(); await page.setViewportSize({ width: 390, height: 844 }); await enter(); await details(); await confirm();
    const box = await modal().boundingBox(); assert.ok(box.x >= -1 && box.width <= 391 && box.y >= 0 && box.y + box.height <= 845, 'Mobile dialog stays in viewport');
    assert.equal(await page.locator('.mw-body').evaluate(element => element.scrollWidth <= element.clientWidth + 1), true, 'No horizontal overflow');
    await page.locator('#warrantyConfirm').scrollIntoViewIfNeeded();
    const footer = await page.locator('.mw-footer').boundingBox(); assert.ok(footer.y + footer.height <= 845, 'Mobile actions stay visible');
    assert.equal(await page.locator('.mw-body').evaluate(element => element.scrollHeight > element.clientHeight), true, 'Real six-paragraph notices scroll within the mobile body');
    await page.screenshot({ path: path.join(artifacts, 'confirm-mobile.png') });
    await page.locator('#warrantyModalClose').focus();
    for (let index = 0; index < 12; index++) { await page.keyboard.press('Tab'); assert.equal(await page.evaluate(() => document.activeElement.closest('dialog')?.id), 'warrantyModal'); }
    await page.keyboard.press('Escape'); assert.equal(await page.evaluate(() => document.activeElement.id), 'verifyBtn');
    assert.equal(count('/confirm'), 0, 'Mobile keyboard navigation does not execute');
    assert.deepEqual(errors, []);
    const result = { success: true, checks: ['explicit old selection', 'two acknowledgements', 'single accepted POST', 'close/reopen', 'collapsed GET reload restore', 'same-token lost/invalid/empty-response restore', 'explicit 400 rejection', 'real stages', 'empty-slot add', 'explicit cancel', 'mobile long-notice scroll and fixed actions', 'focus/ESC', 'hidden required email disabled', 'XSS'], screenshots: fs.readdirSync(artifacts).filter(name => name.endsWith('.png')) };
    fs.writeFileSync(path.join(artifacts, 'results.json'), JSON.stringify(result, null, 2)); console.log(JSON.stringify(result));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
