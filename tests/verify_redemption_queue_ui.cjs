// Browser-level queue controller tests with a fully mocked local server and SSE.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const root = path.resolve(__dirname, '..');
const base = 'http://127.0.0.1:8040';
const token = 'a'.repeat(64);
const source = fs.readFileSync(path.join(root, 'app/static/js/redeem.js'), 'utf8');
const { mockAcceptedTerms } = require('../frontend/tests/terms-business-fixture.cjs');
const body = `<!doctype html><meta charset="utf-8"><main><div id="step1" class="step active"><form id="verifyForm"><input id="code"><input id="email"><button id="verifyBtn">提交</button></form></div>
<div id="step3" class="step"><div id="resultContent"></div></div></main><script src="/redeem.js"></script>`;
const sse = `export function watchTaskStream(url, options) { window.streams.push({url,options}); return ()=>{window.closedStreams++}; }`;
(async () => {
  const browser = await chromium.launch({ headless: true, channel: process.env.BROWSER_CHANNEL || 'msedge' });
  const page = await browser.newPage();
  await page.addInitScript(() => window.addEventListener('error', event => { window.fixtureError = [event.message,event.filename,event.lineno,event.colno]; }));
  const errors = [];
  const requests = [];
  let mode = 'queued';
  let pendingCancel;
  let cancelStatus = 'cancelled';
  let lookupStatus = 200;
  page.on('pageerror', error => errors.push(error.stack));
  await page.route('**/*', async route => {
    const request = route.request(), url = new URL(request.url());
    assert.equal(url.origin, base);
    if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body });
    if (url.pathname === '/redeem.js') return route.fulfill({ contentType: 'application/javascript', body: source });
    if (url.pathname === '/static/js/email-validation.mjs') return route.fulfill({ contentType: 'text/javascript', body: fs.readFileSync(path.join(root, 'app/static/js/email-validation.mjs'), 'utf8') });
    if (url.pathname === '/static/js/task-stream.js') return route.fulfill({ contentType: 'application/javascript', body: sse });
    requests.push({ path: url.pathname, method: request.method() });
    if (url.pathname === '/redeem/verify') return route.fulfill({ json: { success:true,valid:true,delivery_mode:'json',redownload:true,download_url:'/redeem/delivery/signed.bound.proof',product:{name:'原卡密商品'},asset_preview:{email:'original@example.test'} } });
    if (url.pathname === '/warranty/check') return route.fulfill({ status: 404, json: { detail: '兑换码不存在' } });
    if (url.pathname === '/warranty/enable-device-auth') return route.fulfill({ status: 403, json: { detail: 'forbidden' } });
    if (url.pathname === '/redeem/confirmation') return route.fulfill({ json: { confirmation_token: 'fixture-ack', subject: {}, notice: [] } });
    if (url.pathname === '/redeem/confirm') {
      if (mode === 'reject') return route.fulfill({ status: 429, json: { detail: '请稍后再试' } });
      if (mode === 'lost') return route.abort('failed');
      return route.fulfill({ status: 202, json: { task_token: token, status: 'queued', queue_number: 8, ahead_count: 1, running_count: 1 } });
    }
    if (url.pathname === '/redeem/tasks/lookup') return route.fulfill({ status: lookupStatus,
      json: lookupStatus === 200 ? { task_token: token, status: 'queued', queue_number: 8 } : { detail: '暂时无法核对' } });
    if (url.pathname.endsWith('/cancel')) {
      if (cancelStatus === 'hold') { pendingCancel = route; return; }
      return route.fulfill({ json: { success: true, status: cancelStatus, queue_number: 8 } });
    }
    return route.fulfill({ json: {} });
  });
  await mockAcceptedTerms(page);
  const reset = async () => {
    await page.goto(base);
    assert.deepEqual(errors, [], 'Fixture script startup: ' + JSON.stringify(await page.evaluate(() => window.fixtureError)));
    await page.evaluate(() => {
      forgetQueueTask();
      window.streams = []; window.closedStreams = 0;
      window.refreshSeatOverview = async () => {};
      window.currentCode = 'unused'; currentCode = 'unused'; currentEmail = 'test@example.test';
      window.customerConfirm = () => new Promise(resolve => { window.answerConfirmation = resolve; });
      window.queueAttempt = undefined;
    });
  };
  const begin = async () => {
    await page.evaluate(() => { window.queueAttempt = confirmRedeem(null); });
    await page.waitForFunction(() => typeof window.answerConfirmation === 'function');
  };
  const accept = async () => {
    await page.evaluate(() => window.answerConfirmation(true));
    await page.evaluate(() => window.queueAttempt);
  };
  try {
    await reset();
    await begin();
    assert.equal(await page.locator('#redemptionQueueCard').count(), 0, 'No progress before confirmation');
    await page.evaluate(() => window.answerConfirmation(false));
    await page.evaluate(() => window.queueAttempt);
    assert.equal(requests.filter(request => request.path === '/redeem/confirm').length, 0);
    await begin(); await accept();
    await page.waitForFunction(() => window.streams.length === 1);
    assert.match(await page.locator('#redemptionQueueTitle').textContent(), /排队/);
    await page.evaluate(() => cancelQueueTask());
    assert.match(await page.locator('#resultContent').textContent(), /已取消排队/);
    assert.equal(await page.evaluate(() => queuedRedemption.status), 'cancelled');
    assert.equal(await page.locator('#redemptionQueueCard').count(), 0);
    await page.evaluate(() => window.streams[0].options.onSnapshot({ status: 'queued' }));
    assert.match(await page.locator('#resultContent').textContent(), /已取消排队/, 'Late snapshot cannot undo cancellation');

    await reset(); await begin(); await accept();
    await page.waitForFunction(() => window.streams.length === 1);
    cancelStatus = 'hold';
    await page.evaluate(() => { window.cancelPromise = cancelQueueTask(); });
    await page.waitForTimeout(50);
    assert.ok(pendingCancel);
    await page.evaluate(() => window.streams[0].options.onSnapshot({ status: 'completed', result: { delivery_mode: 'json', download_url: '/redeem/delivery/result' } }));
    await pendingCancel.fulfill({ json: { status: 'cancelled' } }); pendingCancel = undefined;
    await page.evaluate(() => window.cancelPromise);
    assert.match(await page.locator('#resultContent').textContent(), /领取成功/);
    await page.evaluate(() => {
      window.streams[0].options.onError(new Error('late network error'));
      window.streams[0].options.onConnection('reconnecting');
      document.querySelector('[data-action="download-json"]').textContent = '已下载 JSON';
      window.streams[0].options.onSnapshot({ status: 'completed', result: { delivery_mode: 'json' } });
    });
    assert.match(await page.locator('[data-action="download-json"]').textContent(), /已下载/);

    await reset(); mode = 'reject'; await begin(); await accept();
    assert.equal(await page.evaluate(() => sessionStorage.getItem(queueStorageKey)), null);
    assert.equal(await page.locator('#redemptionQueueCard').count(), 0);

    await reset(); mode = 'lost'; lookupStatus = 404; await begin(); await accept();
    assert.equal(await page.evaluate(() => sessionStorage.getItem(queueStorageKey)), null);
    assert.match(await page.locator('#resultContent').textContent(), /返回/);
    await reset(); lookupStatus = 429; await begin(); await accept();
    assert.equal(await page.locator('#queueReturnForm').isVisible(), true);
    const submitted = requests.filter(request => request.path === '/redeem/confirm').length;
    await page.locator('#queueReturnForm').click();
    await page.evaluate(() => confirmRedeem(null));
    assert.equal(requests.filter(request => request.path === '/redeem/confirm').length, submitted, 'Ambiguous submission is looked up, never re-posted');
    assert.ok(await page.evaluate(() => sessionStorage.getItem(queueStorageKey)));

    await reset(); mode = 'queued'; lookupStatus = 200; await begin(); await accept();
    await page.waitForFunction(() => window.streams.length === 1);
    await page.evaluate(() => {
      window.dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }));
      window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
    });
    await page.waitForFunction(() => window.streams.length === 2);
    assert.equal(requests.filter(request => request.path === '/redeem/confirm').length, submitted + 1, 'BFCache resume reconnects only');

    // Unrelated warranty failures must not consume or replace a pending redemption.
    await reset();
    const unrelatedBefore = await page.evaluate(() => {
      document.body.insertAdjacentHTML('beforeend', '<input id="warrantyInput" value="fixture-code"><button id="checkWarrantyBtn">查询质保状态</button><button id="fixtureDeviceButton">开启设备授权</button>');
      switchTopTab('warranty');
      document.getElementById('resultContent').textContent = '原兑换结果仍然保留';
      queuedRedemption = { task_token: 'b'.repeat(64), status: 'queued', queue_number: 12 };
      sessionStorage.setItem(queueStorageKey, JSON.stringify({ task_token: queuedRedemption.task_token }));
      window.confirmAction = async () => true;
      return { queue: JSON.stringify(queuedRedemption), stored: sessionStorage.getItem(queueStorageKey), url: location.href, result: document.getElementById('resultContent').innerHTML };
    });
    await page.evaluate(() => checkWarranty());
    assert.match(await page.locator('.toast-message-item.error').last().textContent(), /未找到该兑换码，请检查输入是否正确/);
    assert.equal(await page.locator('#checkWarrantyBtn').isEnabled(), true);
    const readUnrelatedState = () => page.evaluate(() => ({ queue: JSON.stringify(queuedRedemption), stored: sessionStorage.getItem(queueStorageKey), url: location.href, result: document.getElementById('resultContent').innerHTML }));
    assert.deepEqual(await readUnrelatedState(), unrelatedBefore, 'Warranty 404 preserves original page and pending queue');
    assert.equal(await page.locator('#redemptionQueueCard').count(), 0);
    const warrantyChecks = requests.filter(request => request.path === '/warranty/check').length;
    await page.evaluate(() => enableUserDeviceAuth(1, 'fixture-code', 'fixture@example.test', document.getElementById('fixtureDeviceButton')));
    assert.match(await page.locator('.toast-message-item.error').last().textContent(), /登录状态已失效，请先登录管理员后重试/);
    assert.equal(await page.locator('#fixtureDeviceButton').isEnabled(), true);
    assert.equal(await page.locator('#fixtureDeviceButton').textContent(), '开启设备授权');
    assert.deepEqual(await readUnrelatedState(), unrelatedBefore, 'Device authorization 403 preserves original page and pending queue');
    assert.equal(requests.filter(request => request.path === '/warranty/check').length, warrantyChecks, 'Failed device authorization does not trigger another warranty request');
    assert.equal(await page.locator('#redemptionQueueCard').count(), 0);
    // An already redeemed JSON card recovers its bound account without another queue submission.
    await reset();
    for (const message of ['该卡密订单已到期，不能下载 JSON','该卡密已退款或撤销，不能下载 JSON','原交付账号已不可用，请联系售后','该卡密没有有效的 JSON 交付记录']) {
      assert.equal(await page.evaluate(message=>getFriendlyRedeemErrorMessage(message,409),message),message);
    }
    const submitsBeforeRedownload = requests.filter(request => request.path === '/redeem/confirm').length;
    await page.locator('#code').fill('already-redeemed-json');
    await page.locator('#verifyBtn').click();
    await page.locator('[data-action="download-json"]').waitFor();
    assert.match(await page.locator('#resultContent').textContent(), /重新下载账号 JSON/);
    assert.match(await page.locator('#resultContent').textContent(), /original@example.test/);
    assert.equal(requests.filter(request => request.path === '/redeem/confirm').length, submitsBeforeRedownload);
    assert.equal(await page.locator('#redemptionQueueCard').count(),0);
    await page.evaluate(()=>{
      window.downloadCalls=[];
      window.downloadJsonInPlace=url=>{window.downloadCalls.push(url);return new Promise(resolve=>{window.completeDownload=resolve})};
    });
    await page.locator('[data-action="download-json"]').click();
    assert.equal(await page.locator('[data-action="download-json"]').isDisabled(),true);
    await page.evaluate(()=>window.completeDownload(true));
    await page.waitForFunction(()=>!document.querySelector('[data-action="download-json"]').disabled);
    assert.equal(await page.locator('[data-action="download-json"]').textContent(),' 再次下载 JSON');
    await page.locator('[data-action="download-json"]').click();
    await page.evaluate(()=>window.completeDownload(true));
    await page.waitForFunction(()=>!document.querySelector('[data-action="download-json"]').disabled);
    assert.deepEqual(await page.evaluate(()=>window.downloadCalls),['/redeem/delivery/signed.bound.proof','/redeem/delivery/signed.bound.proof']);
    await page.evaluate(()=>{location.hash='download='+encodeURIComponent('/redeem/delivery/signed.bound.proof');showLinkedDownload()});
    assert.equal(await page.locator('[data-action="download-json"]').getAttribute('data-download-url'),'/redeem/delivery/signed.bound.proof');
    await page.evaluate(()=>{location.hash='download='+encodeURIComponent('/refresh/download/repair-once');showLinkedDownload()});
    await page.locator('[data-action="download-json"]').click();
    await page.evaluate(()=>window.completeDownload(true));
    await page.waitForFunction(()=>document.querySelector('[data-action="download-json"]').dataset.downloaded==='true');
    assert.equal(await page.locator('[data-action="download-json"]').isDisabled(),true,'Repair task download retains its original once-only behavior');
    assert.deepEqual(errors, []);
    console.log('PASS: confirmation gate, cancel merge/order, terminal dedupe, 4xx cleanup, lookup recovery/manual exit, BFCache resume, no POST replay, warranty/device 4xx isolation, bound JSON redownload without requeue, repair download unchanged');
  } finally { if (pendingCancel) await pendingCancel.abort(); await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
